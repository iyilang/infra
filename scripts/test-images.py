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
         "images/packs/Dockerfile": b"FROM scratch\n"}
files["scripts/catalog_guard.py"] = b"guard"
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
without_token = images.docker_build_command("image", "Dockerfile", ".", False)
with_token = images.docker_build_command("image", "Dockerfile", ".", True)
assert "--secret" not in without_token
assert with_token == without_token[:-1] + ["--secret", "id=github_token,env=IMAGE_BUILD_GITHUB_TOKEN", "."]
assert not any(arg.startswith("--build-arg") for arg in with_token)
assert not any(arg.startswith("--build-arg") for arg in without_token)
allowed = images.allow_packs_secret
good = {"source": "https://github.com/iyilang/packs.git", "commit": "b" * 40, "context": ".", "dockerfile": "infra:images/packs/Dockerfile"}
assert allowed("packs", good, good.copy(), "pull_request", "token")
assert allowed("packs", good, None, "push", "token")
assert not allowed("other", good, good, "pull_request", "token")
assert not allowed("packs", {**good, "source": "https://github.com/attacker/packs.git"}, good, "push", "token")
assert not allowed("packs", {**good, "commit": "c" * 40}, good, "pull_request", "token")
assert not allowed("packs", good, None, "pull_request", "token")
assert not allowed("packs", good, good, "pull_request", "")
assert not allowed("packs", good, good, "workflow_dispatch", "token")
assert "--build-context" in images.docker_build_command("t", "f", ".", True, True)
print("Pinned tags are deterministic, change with inputs, and reject unsafe paths.")
