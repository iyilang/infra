#!/usr/bin/env python3
"""Resolve pinned image inputs and build changed images without cloud credentials."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = "us-central1-docker.pkg.dev/iyi-lang/iyi"


def git_file(revision, path):
    result = subprocess.run(["git", "show", f"{revision}:{path}"], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return result.stdout if result.returncode == 0 else None


def resolve(revision):
    raw = git_file(revision, "deploy/images.json")
    if raw is None:
        return {}
    pins = json.loads(raw)
    result = {}
    for name, pin in pins.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name) or set(pin) != {"source", "commit", "context", "dockerfile"}:
            raise ValueError("invalid image pin")
        if not re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?", pin["source"]) or not re.fullmatch(r"[0-9a-f]{40}", pin["commit"]):
            raise ValueError("invalid source or commit")
        for path, allow_root in ((pin["context"], True), (pin["dockerfile"].removeprefix("infra:"), False)):
            if path == "." and allow_root:
                continue
            if not path or path.startswith("/") or any(part in ("", ".", "..") for part in path.split("/")):
                raise ValueError("invalid build path")
        inputs = json.dumps(pin, sort_keys=True, separators=(",", ":")).encode()
        if pin["dockerfile"].startswith("infra:"):
            data = git_file(revision, pin["dockerfile"][6:])
            if data is None:
                raise ValueError("infra Dockerfile missing")
            inputs += b"\0" + data
        tag = f"{REGISTRY}/{name}:{pin['commit'][:12]}-{hashlib.sha256(inputs).hexdigest()[:12]}"
        result[name] = (pin, tag)
    return result


def docker_build_command(tag, dockerfile, context, has_github_token):
    command = ["docker", "build", "--tag", tag, "--file", str(dockerfile)]
    if has_github_token:
        command += ["--secret", "id=github_token,env=IMAGE_BUILD_GITHUB_TOKEN"]
    return command + [str(context)]


def main():
    revision = os.environ.get("GITHUB_SHA", "HEAD")
    images = resolve(revision)
    mapping = json.loads((ROOT / "deploy/services.json").read_text())
    if not isinstance(mapping, dict) or any(not isinstance(k, str) or v not in images for k, v in mapping.items()):
        raise ValueError("invalid service mapping")
    if sys.argv[1] == "plan":
        print(json.dumps({service: images[name][1] for service, name in mapping.items()}, separators=(",", ":")))
        return
    if sys.argv[1] != "build":
        raise ValueError("expected plan or build")
    previous = resolve(f"{revision}^")
    output = Path(sys.argv[2])
    output.mkdir(parents=True, exist_ok=True)
    tags = []
    for name, (pin, tag) in images.items():
        if name in previous and previous[name][1] == tag:
            continue
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source"
            subprocess.run(["git", "clone", "--no-checkout", "--filter=blob:none", pin["source"], str(source)], check=True)
            subprocess.run(["git", "-C", str(source), "checkout", "--detach", pin["commit"]], check=True)
            dockerfile = ROOT / pin["dockerfile"][6:] if pin["dockerfile"].startswith("infra:") else source / pin["dockerfile"]
            subprocess.run(docker_build_command(tag, dockerfile, source / pin["context"],
                                                bool(os.environ.get("IMAGE_BUILD_GITHUB_TOKEN"))), check=True)
        tags.append(tag)
    (output / "tags.json").write_text(json.dumps(tags))
    if tags:
        subprocess.run(["docker", "save", "-o", str(output / "images.tar"), *tags], check=True)


if __name__ == "__main__":
    main()
