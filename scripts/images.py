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
PACKS_SOURCES = {"https://github.com/iyilang/packs.git", "https://github.com/jwaldrip/packs.git"}
PACKS_GUARD = "scripts/catalog_guard.py"
TOKEN_ENV = "IMAGE_BUILD_GITHUB_TOKEN"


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
        if name == "packs":
            guard = git_file(revision, PACKS_GUARD)
            if guard is not None:
                inputs += b"\0" + guard
        tag = f"{REGISTRY}/{name}:{pin['commit'][:12]}-{hashlib.sha256(inputs).hexdigest()[:12]}"
        result[name] = (pin, tag)
    return result


def allow_packs_secret(name, pin, base_pin, event, token):
    if not token or name != "packs" or pin["source"] not in PACKS_SOURCES:
        return False
    if event == "pull_request":
        return base_pin is not None and pin == base_pin
    return event == "push"


def docker_build_command(tag, dockerfile, context, has_github_token, packs=False):
    command = ["docker", "build", "--tag", tag, "--file", str(dockerfile)]
    if packs:
        command += ["--build-context", f"infra={ROOT}"]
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
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    base_images = {}
    if event == "pull_request":
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as event_file:
            base_sha = json.load(event_file)["pull_request"]["base"]["sha"]
        if not re.fullmatch(r"[0-9a-f]{40}", base_sha):
            raise ValueError("invalid pull request base")
        base_raw = git_file(base_sha, "deploy/images.json")
        base_images = json.loads(base_raw) if base_raw is not None else {}
    previous = resolve(f"{revision}^")
    output = Path(sys.argv[2])
    output.mkdir(parents=True, exist_ok=True)
    tags = []
    for name, (pin, tag) in images.items():
        if name in previous and previous[name][1] == tag:
            continue
        base_pin = base_images.get(name)
        allowed = allow_packs_secret(name, pin, base_pin, event, os.environ.get(TOKEN_ENV))
        build_env = os.environ.copy()
        if not allowed:
            build_env.pop(TOKEN_ENV, None)
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source"
            subprocess.run(["git", "clone", "--no-checkout", "--filter=blob:none", pin["source"], str(source)], check=True, env={k: v for k, v in build_env.items() if k != TOKEN_ENV})
            subprocess.run(["git", "-C", str(source), "checkout", "--detach", pin["commit"]], check=True, env={k: v for k, v in build_env.items() if k != TOKEN_ENV})
            dockerfile = ROOT / pin["dockerfile"][6:] if pin["dockerfile"].startswith("infra:") else source / pin["dockerfile"]
            subprocess.run(docker_build_command(tag, dockerfile, source / pin["context"], allowed, name == "packs"),
                           check=True, env=build_env)
        tags.append(tag)
    (output / "tags.json").write_text(json.dumps(tags))
    if tags:
        subprocess.run(["docker", "save", "-o", str(output / "images.tar"), *tags], check=True)


if __name__ == "__main__":
    main()
