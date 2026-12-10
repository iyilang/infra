#!/usr/bin/env python3
"""Exercise deterministic image tags, input validation and the catalog token rule without Docker."""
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

# The token reaches only a push to main, for packs, from an allowlisted source.
good = {"source": "https://github.com/iyilang/packs.git", "commit": "b" * 40, "context": ".", "dockerfile": "infra:images/packs/Dockerfile"}
fork = {**good, "source": "https://github.com/jwaldrip/packs.git"}
allowed = images.allow_packs_secret
assert allowed("packs", good, "push", "refs/heads/main", "token")
assert allowed("packs", fork, "push", "refs/heads/main", "token")
# Pull requests never receive it, even with the same pin as the base branch.
assert not allowed("packs", good, "pull_request", "refs/pull/12/merge", "token")
assert not allowed("packs", good, "pull_request", "refs/heads/main", "token")
# Other refs and events never receive it.
assert not allowed("packs", good, "push", "refs/heads/deploy/packs-catalog", "token")
assert not allowed("packs", good, "workflow_dispatch", "refs/heads/main", "token")
assert not allowed("packs", good, "schedule", "refs/heads/main", "token")
# Other images and unlisted sources never receive it.
assert not allowed("probe", good, "push", "refs/heads/main", "token")
assert not allowed("packs", {**good, "source": "https://github.com/attacker/packs.git"}, "push", "refs/heads/main", "token")
# No token, no secret.
assert not allowed("packs", good, "push", "refs/heads/main", "")
assert not allowed("packs", good, "push", "refs/heads/main", None)

without_token = images.docker_build_command("t", "f", ".", False, True)
with_token = images.docker_build_command("t", "f", ".", True, True)
assert "--secret" not in without_token
assert with_token == without_token[:-1] + ["--secret", "id=github_token,env=IMAGE_BUILD_GITHUB_TOKEN", "."]
assert "--build-context" in with_token
assert not any(arg.startswith("--build-arg") for arg in with_token + without_token)

# The docs image is built from the explicitly pinned packs fork, but must never
# receive the packs catalog token.
import posixpath

root = Path(__file__).resolve().parent.parent
docs_dockerfile = (root / "images/docs/Dockerfile").read_text()
docs_pin = json.loads((root / "deploy/images.json").read_text())["docs"]
assert docs_pin == {
    "source": "https://github.com/jwaldrip/packs.git",
    "commit": "932a66545901703cecec8a03d4dac73b5f8e99c0",
    "context": ".",
    "dockerfile": "infra:images/docs/Dockerfile",
}
assert json.loads((root / "deploy/services.json").read_text())["iyi-docs"] == "docs"
assert not allowed("docs", docs_pin, "push", "refs/heads/main", "token")
assert "--secret" not in images.docker_build_command("t", "f", ".", False)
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


validate_docs_image(docs_dockerfile)
rejects_docs_image(docs_dockerfile.replace("/app/docs-store", "/app/public/docs-store"))
rejects_docs_image(docs_dockerfile.replace(
    "COPY --from=build /app/docs-store /app/docs-store",
    "COPY --from=build /app/docs-store /app/public/docs-store"))
for network_run in ("RUN curl https://example.invalid/\n", "RUN --network=host true\n"):
    rejects_docs_image(docs_dockerfile.replace("ENTRYPOINT ", network_run + "ENTRYPOINT "))
validate_docs_image(docs_dockerfile.replace("ENTRYPOINT ", "RUN --network=none true\nENTRYPOINT "))
print("Pinned tags are deterministic, and the catalog token reaches only a push to main.")
