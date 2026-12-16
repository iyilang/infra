#!/usr/bin/env python3
"""Mirror a Docs generation using a downscoped read-only GCS access token."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

BUCKET = "iyi-iyi-lang-docs-objects"
POINTER = re.compile(rb"(index/([A-Za-z0-9_.+-]+)\.json) ([0-9a-f]{64})\n\Z")
GENERATION = re.compile(r"[A-Za-z0-9_.+-]+\Z")
SAFE_PATH = re.compile(r"(?:[A-Za-z0-9_.@+-]+/)*[A-Za-z0-9_.@+-]+\Z")
MAX_BYTES = 64 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = build_opener(NoRedirect())


def object_path(name):
    if (not isinstance(name, str) or not SAFE_PATH.fullmatch(name) or
            any(part in (".", "..") for part in name.split("/")) or
            not (name.startswith("builds/") or re.fullmatch(r"exports/sha256/[0-9a-f]{64}\.json", name))):
        raise ValueError("unsafe manifest path")
    return name


def mirror(get, out, generation=""):
    out = Path(out)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError("mirror destination is not empty")
    if generation:
        if not GENERATION.fullmatch(generation) or generation in (".", ".."):
            raise ValueError("invalid generation pin")
        index_path = f"index/{generation}.json"
        raw = get(index_path)
        pointer = f"{index_path} {hashlib.sha256(raw).hexdigest()}\n".encode()
    else:
        pointer = get("current")
        match = POINTER.fullmatch(pointer)
        if not match or match.group(2) in (b".", b".."):
            raise ValueError("invalid current pointer")
        index_path, generation, expected = (v.decode() for v in match.groups())
        raw = get(index_path)
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError("index digest mismatch")
    if len(raw) > MAX_BYTES:
        raise ValueError("oversized index")
    index = json.loads(raw)
    if index.get("generation") != generation or not isinstance(index.get("objects"), list):
        raise ValueError("invalid index manifest")
    out.mkdir(parents=True, exist_ok=True)
    seen = {}
    for entry in index["objects"]:
        name = object_path(entry["path"])
        digest, size = entry["sha256"], entry["bytes"]
        if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) or
                type(size) is not int or not 0 <= size <= MAX_BYTES):
            raise ValueError("invalid manifest digest or size")
        if name in seen:
            if seen[name] != (digest, size):
                raise ValueError("conflicting manifest entries")
            continue
        seen[name] = (digest, size)
        content = get(name)
        if len(content) != size or hashlib.sha256(content).hexdigest() != digest:
            raise ValueError("object digest mismatch: " + name)
        target = out / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    target = out / index_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    (out / "current").write_bytes(pointer)
    return generation


class Reader:
    def __init__(self):
        self.token = ""
        self.expires = 0.0

    def read_token(self):
        if time.monotonic() < self.expires:
            return self.token
        source = subprocess.check_output(["gcloud", "auth", "print-access-token"], text=True).strip()
        if not source or "\n" in source:
            raise ValueError("access token unavailable")
        boundary = {"accessBoundary": {"accessBoundaryRules": [{
            "availableResource": "//storage.googleapis.com/projects/_/buckets/" + BUCKET,
            "availablePermissions": ["inRole:roles/storage.objectViewer"]}]}}
        data = urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                          "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
                          "subject_token": source,
                          "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
                          "options": json.dumps(boundary, separators=(",", ":"))}).encode()
        req = Request("https://sts.googleapis.com/v1/token", data=data,
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
        with OPENER.open(req, timeout=30) as response:
            reply = json.load(response)
        token, expires = reply.get("access_token"), reply.get("expires_in")
        if not isinstance(token, str) or not token or type(expires) is not int or expires <= 60:
            raise ValueError("invalid downscoped token response")
        self.token, self.expires = token, time.monotonic() + min(expires - 60, 3000)
        return token

    def get(self, name):
        url = "https://storage.googleapis.com/storage/v1/b/" + BUCKET + "/o/" + quote(name, safe="") + "?alt=media"
        req = Request(url, headers={"Authorization": "Bearer " + self.read_token()})
        with OPENER.open(req, timeout=60) as response:
            body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise ValueError("oversized storage object")
        return body


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--generation", default="")
    args = parser.parse_args()
    print(mirror(Reader().get, args.out, args.generation))


if __name__ == "__main__":
    main()
