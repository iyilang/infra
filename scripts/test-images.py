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

# The docs image is built from a pinned packs source, but must never receive
# the packs catalog token.
import posixpath

root = Path(__file__).resolve().parent.parent
docs_dockerfile = (root / "images/docs/Dockerfile").read_text()
docs_pin = json.loads((root / "deploy/images.json").read_text())["docs"]
assert docs_pin["source"] in images.PACKS_SOURCES
assert len(docs_pin["commit"]) == 40 and all(c in "0123456789abcdef" for c in docs_pin["commit"])
assert docs_pin["context"] == "."
assert docs_pin["dockerfile"] == "infra:images/docs/Dockerfile"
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

# Run the actual Dockerfile refresh block with fake update, migration, guard,
# and sleep commands. This exercises retry decisions without Docker or GitHub.
import os
import subprocess
import tempfile

packs_dockerfile = (root / "images/packs/Dockerfile").read_text()


def run_catalog_refresh(replies, *, token="fixture-secret", guard_status=0, migrate_status=0):
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        (work / "bin").mkdir()
        (work / "fake-bin").mkdir()
        (work / "data").mkdir()
        (work / "cases").mkdir()
        for index, (status, output) in enumerate(replies, 1):
            (work / "cases" / f"{index}.status").write_text(str(status))
            (work / "cases" / f"{index}.log").write_text(output)
        programs = {
            "bin/migrate": """#!/bin/sh
if [ -e data/packs.db ] || [ -e data/packs.db-wal ] || [ -e data/packs.db-shm ]; then
  echo "previous attempt's database was not removed" >&2
  exit 66
fi
echo "$*" >> migrations
touch data/packs.db
exit "$MIGRATE_STATUS"
""",
            "bin/update": """#!/bin/sh
count=0
[ ! -f updates ] || count=$(cat updates)
count=$((count + 1))
echo "$count" > updates
touch data/packs.db-wal data/packs.db-shm
cat "cases/$count.log"
exit "$(cat "cases/$count.status")"
""",
            "fake-bin/sleep": """#!/bin/sh
echo "$1" >> sleeps
""",
        }
        for path, source in programs.items():
            program = work / path
            program.write_text(source)
            program.chmod(0o755)
        (work / "fake-guard.py").write_text(
            'import os, sys\n'
            'with open("guards", "a") as f: print(" ".join(sys.argv[1:]), file=f)\n'
            'sys.exit(int(os.environ["GUARD_STATUS"]))\n'
        )
        block = packs_dockerfile.split("<<'UPDATE'\n", 1)[1].split("\nUPDATE\n", 1)[0]
        block = block.replace("/tmp/update.log", "update.log").replace("/tmp/catalog_guard.py", "fake-guard.py")
        env = {**os.environ, "GITHUB_TOKEN": token, "GUARD_STATUS": str(guard_status),
               "MIGRATE_STATUS": str(migrate_status), "PATH": f"{work / 'fake-bin'}:{os.environ['PATH']}"}
        result = subprocess.run(["sh", "-c", block], cwd=work, env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10)

        def lines(name):
            path = work / name
            return path.read_text().splitlines() if path.exists() else []

        return result.returncode, result.stdout, lines("sleeps"), lines("migrations"), lines("guards")


def limited(seconds, status=429):
    return f"update: GitHub refused search/code?q=module ({status}): try again in {seconds}s\n"


code, output, sleeps, migrations, guards = run_catalog_refresh([
    (19, "fixture-secret\n" + "x" * 70000 + "\n" + limited(730)),
    (0, "catalog imported\n"),
])
assert code == 0 and sleeps == ["735"] and migrations == ["up", "up"] and guards == ["data/packs.db"]
assert "fixture-secret" not in output and "[redacted]" in output and "try again in 730s" in output

# Rate limits consume the wait budget, rather than the ordinary failure count.
code, _, sleeps, migrations, guards = run_catalog_refresh(
    [(19, limited(0))] * 9 + [(0, "imported\n")])
assert code == 0 and sleeps == ["5"] * 9 and len(migrations) == 10 and guards == ["data/packs.db"]

code, _, sleeps, _, guards = run_catalog_refresh([(19, limited(13, 403)), (0, "imported\n")])
assert code == 0 and sleeps == ["18"] and guards == ["data/packs.db"]

code, output, sleeps, migrations, guards = run_catalog_refresh(
    [(23, f"real failure {i}\n") for i in range(1, 9)])
assert code == 23 and "real failure 8" in output and sleeps == ["20"] * 7
assert len(migrations) == 8 and guards == []

code, output, sleeps, _, guards = run_catalog_refresh([(13, limited(896))])
assert code == 13 and "try again in 896s" in output and sleeps == [] and guards == []
code, output, sleeps, _, guards = run_catalog_refresh([(13, limited(600)), (17, limited(295))])
assert code == 17 and "try again in 295s" in output and sleeps == ["605"] and guards == []

code, _, sleeps, migrations, guards = run_catalog_refresh([], token="")
assert code == 0 and sleeps == [] and migrations == [] and guards == ["--seed data/packs.db"]
code, _, sleeps, migrations, guards = run_catalog_refresh([(0, "imported\n")], guard_status=37)
assert code == 37 and sleeps == [] and migrations == ["up"] and guards == ["data/packs.db"]
code, _, sleeps, migrations, guards = run_catalog_refresh([], migrate_status=43)
assert code == 43 and sleeps == [] and migrations == ["up"] and guards == []

print("Pinned tags are deterministic, and the catalog token reaches only a push to main.")
