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
assert first.endswith("-" + first.rsplit("-", 1)[1])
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
print("Pinned tags are deterministic, and the catalog token reaches only a push to main.")
