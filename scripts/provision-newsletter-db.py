#!/usr/bin/env python3
"""Provision the newsletter credential outside Terraform state on trusted main applies."""
import json
import os
import secrets
import string
import subprocess
import sys
import time
import urllib.request
from urllib.parse import quote

PROJECT = "iyi-lang"
INSTANCE = "iyi-newsletter"
SECRET = "iyi-newsletter-database-url"
BASE = f"https://sqladmin.googleapis.com/sql/v1beta4/projects/{PROJECT}"


def gcloud(*args, input_bytes=None):
    env = dict(os.environ, CLOUDSDK_CORE_DISABLE_FILE_LOGGING="true", CLOUDSDK_CORE_LOG_HTTP="false")
    return subprocess.run(["gcloud", *args, "--project=" + PROJECT, "--quiet"], input=input_bytes,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, env=env).stdout


def api(method, path, body=None):
    token = gcloud("auth", "print-access-token").decode().strip()
    request = urllib.request.Request(BASE + path, method=method,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        data=None if body is None else json.dumps(body).encode())
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def provision(preflight=False):
    with open("deploy/newsletter.json", encoding="utf-8") as source:
        config = json.load(source)
    if set(config) != {"database_provision", "database_ready"} or any(type(v) is not bool for v in config.values()):
        raise ValueError("invalid newsletter deployment flags")
    if preflight and not config["database_ready"]:
        return
    if not config["database_provision"]:
        if config["database_ready"]:
            raise ValueError("database cannot be ready without provisioning")
        print("Newsletter database provisioning is disabled.")
        return
    users = api("GET", f"/instances/{INSTANCE}/users").get("items", [])
    matches = [u for u in users if u.get("name") == "newsletter"]
    if len(matches) > 1 or (matches and matches[0].get("type", "BUILT_IN") != "BUILT_IN"):
        raise RuntimeError("Newsletter user has unexpected identity")
    exists = bool(matches)
    versions = gcloud("secrets", "versions", "list", SECRET, "--format=value(name)").strip()
    if exists and versions:
        latest = gcloud("secrets", "versions", "describe", "latest", "--secret=" + SECRET,
                        "--format=value(state)").strip()
        if latest != b"ENABLED":
            raise RuntimeError("Latest newsletter secret is not enabled")
        print("Newsletter user and latest enabled secret version exist; no changes made.")
        return
    if exists or versions or config["database_ready"]:
        raise RuntimeError("Partial credential state; manual recovery required")
    password = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40))
    url = f"postgres://newsletter:{password}@/newsletter?host=/cloudsql/{PROJECT}:us-central1:{INSTANCE}"
    path = f"/instances/{INSTANCE}/users"
    operation = api("POST", path, {"name": "newsletter", "password": password})
    operation_name = operation["name"]
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        operation = api("GET", "/operations/" + quote(operation_name, safe=""))
        if operation.get("status") == "DONE":
            if operation.get("error"):
                raise RuntimeError("Cloud SQL user operation failed")
            break
        time.sleep(3)
    else:
        raise RuntimeError("Cloud SQL user operation timed out; manual recovery required")
    gcloud("secrets", "versions", "add", SECRET, "--data-file=-", input_bytes=url.encode())
    print("Newsletter credential provisioned.")


if __name__ == "__main__":
    try:
        if sys.argv[1:] not in ([], ["--preflight"]):
            raise ValueError("unsupported arguments")
        provision(preflight=bool(sys.argv[1:]))
    except Exception:
        print("Newsletter credential provisioning failed; inspect user and secret version state before retrying.", file=sys.stderr)
        sys.exit(1)
