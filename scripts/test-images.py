#!/usr/bin/env python3
"""Exercise deterministic image tags and input validation without Docker."""
import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location("images", Path(__file__).with_name("images.py"))
images = importlib.util.module_from_spec(spec)
spec.loader.exec_module(images)
pin = {"source": "https://github.com/iyilang/packs.git", "commit": "a" * 40,
       "context": "app", "dockerfile": "infra:images/packs/Dockerfile"}
files = {"deploy/images.json": json.dumps({"packs": pin}).encode(),
         "images/packs/Dockerfile": b"FROM scratch\n",
         "scripts/catalog_guard.py": b"guard"}
images.git_file = lambda _revision, path: files.get(path)
first = images.resolve("HEAD")["packs"][1]
assert first == images.resolve("HEAD")["packs"][1]
assert first.split(":")[1].startswith("a" * 12 + "-")
pin["commit"] = "b" * 40
files["deploy/images.json"] = json.dumps({"packs": pin}).encode()
second = images.resolve("HEAD")["packs"][1]
assert second != first and second.split(":")[1].startswith("b" * 12 + "-")
pin["commit"] = "a" * 40
files["deploy/images.json"] = json.dumps({"packs": pin}).encode()
files["images/packs/Dockerfile"] += b"LABEL changed=yes\n"
assert first != images.resolve("HEAD")["packs"][1]
pin["context"] = "."
files["deploy/images.json"] = json.dumps({"packs": pin}).encode()
assert images.resolve("HEAD")["packs"]
pin["context"] = "../escape"
files["deploy/images.json"] = json.dumps({"packs": pin}).encode()
try:
    images.resolve("HEAD")
except ValueError:
    pass
else:
    raise AssertionError("unsafe path accepted")

# A build diffs against the last applied revision when the workflow names it, so a commit
# whose own run never pushed its images is not lost; "none" builds everything.
assert images.previous_revision("abc", "") == "abc^"
assert images.previous_revision("abc", "none") is None
assert images.previous_revision("abc", "f" * 40) == "f" * 40
for bad in ("HEAD", "main", "f" * 39, "F" * 40, "$(id)"):
    try:
        images.previous_revision("abc", bad)
    except ValueError:
        pass
    else:
        raise AssertionError("unsafe base revision accepted")
assert images.resolve(None) == {}

# Image builds use only the pinned source and Dockerfile.
assert images.docker_build_command("t", "f", ".") == ["docker", "build", "--tag", "t", "--file", "f", "."]
import posixpath
import re
import sys

root = Path(__file__).resolve().parent.parent
docs_dockerfile = (root / "images/docs/Dockerfile").read_text()
docs_pin = json.loads((root / "deploy/images.json").read_text())["docs"]
assert docs_pin["source"] in {"https://github.com/iyilang/packs.git", "https://github.com/jwaldrip/packs.git"}
assert len(docs_pin["commit"]) == 40 and all(c in "0123456789abcdef" for c in docs_pin["commit"])
assert docs_pin["context"] == "."
assert docs_pin["dockerfile"] == "infra:images/docs/Dockerfile"
assert json.loads((root / "deploy/services.json").read_text())["iyi-docs"] == "docs"
assert "--secret" not in images.docker_build_command("t", "f", ".")
files["images/docs/Dockerfile"] = docs_dockerfile.encode()
for source in ("https://github.com/iyilang/packs.git", "https://github.com/jwaldrip/packs.git"):
    candidate = {**docs_pin, "source": source}
    files["deploy/images.json"] = json.dumps({"docs": candidate}).encode()
    assert images.resolve("HEAD")["docs"][0] == candidate
docs_tag = images.resolve("HEAD")["docs"][1]
files["images/docs/Dockerfile"] += b"\n# image changed\n"
assert docs_tag != images.resolve("HEAD")["docs"][1]


def validate_docs_image(text):
    """Check the store and offline-build contract of this two-stage image."""
    instructions = []
    continued = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            continued += line[:-1] + " "
            continue
        op, argument = (continued + line).split(None, 1)
        instructions.append((op.upper(), argument))
        continued = ""
    assert not continued

    stages = []
    for instruction in instructions:
        if instruction[0] == "FROM":
            stages.append([])
        assert stages, "instruction before first stage"
        stages[-1].append(instruction)
    assert len(stages) == 2, "expected build and runtime stages"

    def environment(stage):
        values = {}
        for op, argument in stage:
            if op == "ENV":
                for item in argument.split():
                    key, value = item.split("=", 1)
                    values[key] = value
        return values

    def is_public(path):
        path = posixpath.normpath(path)
        return path == "/app/public" or path.startswith("/app/public/")

    build, runtime = stages
    build_env = environment(build)
    runtime_env = environment(runtime)
    store = build_env["DOCS_DIR"]
    assert store.startswith("/") and store == posixpath.normpath(store)
    assert store != "/" and not is_public(store), "build store is publicly served"
    assert runtime_env["DOCS_DIR"] == store, "runtime reads a different store"
    assert runtime_env["IYI_WEB_ENV"] == "production"
    assert ("WORKDIR", "/app") in runtime, "static assets require the app working directory"
    assert ("COPY", f"--from=build {store} {store}") in runtime, "runtime must copy the baked store outside public"
    assert ("COPY", "--from=build /app/public/docs-assets /app/public/docs-assets") in runtime
    assert ("COPY", "--from=build /app/bin/docs /app/bin/docs") in runtime
    assert ("USER", "10001:10001") in runtime
    assert ("ENTRYPOINT", '["/app/bin/docs"]') in runtime
    assert any(op == "RUN" and "make build-docs" in arg for op, arg in build), "dependency warmup missing"
    assert "a6e5710e276b2b63b93591e1a6c6012d6df2a091898fc34ff3fdb99bb13d2038" in text
    assert "iyi-0.22.0-linux-x86_64.tar.gz" in text and "sha256sum -c -" in text

    bakes = [i for i, (op, arg) in enumerate(instructions)
             if op == "RUN" and "scripts/docs_std_store.sh" in arg]
    assert len(bakes) == 1, "expected one std-only bake"
    bake = bakes[0]
    assert instructions[bake][1].startswith("--network=none "), "std bake must be offline"
    assert f"chmod -R a=rX {store}" in instructions[bake][1], "store must be readable without runtime writes"
    for op, argument in instructions[bake + 1:]:
        if op == "RUN":
            assert argument.startswith("--network=none "), "networked RUN after the bake"


def rejects_docs_image(text):
    try:
        validate_docs_image(text)
    except (AssertionError, KeyError, ValueError):
        return
    raise AssertionError("unsafe docs image was accepted")


def validate_pipeline_image(text):
    base = re.search(r"(?m)^FROM\s+(ubuntu:24\.04@sha256:[0-9a-f]{64})", docs_dockerfile)
    assert base, "Docs image lacks a pinned Ubuntu base"
    stages = re.findall(r"(?m)^FROM\s+(\S+)", text)
    assert len(stages) == 2 and all(stage == base.group(1) for stage in stages), "pipeline base differs from Docs"
    checksum = re.compile(r"echo\s+'([0-9a-f]{64})  /tmp/iyi\.tar\.gz'\s*\|\s*sha256sum\s+-c\s+-")
    docs_checksum, pipeline_checksum = checksum.search(docs_dockerfile), checksum.search(text)
    assert docs_checksum and pipeline_checksum and docs_checksum.group(1) == pipeline_checksum.group(1), "pipeline compiler checksum differs from Docs"
    assert "iyi-0.22.0-linux-x86_64.tar.gz" in text, "pipeline compiler version differs from Docs"


pipeline_fixture = (
    "FROM ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391 AS build\n"
    "RUN curl iyi-0.22.0-linux-x86_64.tar.gz && echo 'a6e5710e276b2b63b93591e1a6c6012d6df2a091898fc34ff3fdb99bb13d2038  /tmp/iyi.tar.gz' | sha256sum -c -\n"
    "FROM ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391\n"
)
validate_pipeline_image(pipeline_fixture)
for mutant in (pipeline_fixture.replace("168a88", "268a88", 1),
               pipeline_fixture.replace("a6e571", "b6e571")):
    try:
        validate_pipeline_image(mutant)
    except AssertionError:
        pass
    else:
        raise AssertionError("mismatched pipeline image accepted")
if len(sys.argv) == 3 and sys.argv[1] == "--pipeline-dockerfile":
    validate_pipeline_image(Path(sys.argv[2]).read_text())
elif len(sys.argv) != 1:
    raise ValueError("expected --pipeline-dockerfile PATH")


validate_docs_image(docs_dockerfile)
rejects_docs_image(docs_dockerfile.replace("/app/docs-store", "/app/public/docs-store"))
rejects_docs_image(docs_dockerfile.replace(
    "COPY --from=build /app/docs-store /app/docs-store",
    "COPY --from=build /app/docs-store /app/public/docs-store"))
for network_run in ("RUN curl https://example.invalid/\n", "RUN --network=host true\n"):
    rejects_docs_image(docs_dockerfile.replace("ENTRYPOINT ", network_run + "ENTRYPOINT "))
validate_docs_image(docs_dockerfile.replace("ENTRYPOINT ", "RUN --network=none true\nENTRYPOINT "))

packs_dockerfile = (root / "images/packs/Dockerfile").read_text()
assert "COPY --from=build /src/bin/migrate /usr/local/bin/migrate" in packs_dockerfile
assert "COPY --from=build /src/db/migrations/ ./db/migrations/" in packs_dockerfile
assert "data/packs.db" not in packs_dockerfile and "libsqlite3" not in packs_dockerfile
assert "--mount=type=secret" not in packs_dockerfile and "./bin/migrate up" not in packs_dockerfile
print("Pinned image tags and Postgres runtime contents are configured.")
