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


def provision():
    users = api("GET", f"/instances/{INSTANCE}/users").get("items", [])
    exists = any(u.get("name") == "newsletter" and u.get("type", "BUILT_IN") == "BUILT_IN" for u in users)
    enabled = gcloud("secrets", "versions", "list", SECRET, "--filter=state:ENABLED", "--format=value(name)").strip()
    with open("deploy/newsletter.json", encoding="utf-8") as config:
        ready = json.load(config)["database_ready"]
    if type(ready) is not bool:
        raise ValueError("database_ready must be a boolean")
    if ready:
        if enabled:
            enabled = gcloud("secrets", "versions", "describe", "latest", "--secret=" + SECRET,
                             "--format=value(state)").strip() == b"ENABLED"
        if not exists or not enabled:
            raise RuntimeError("Newsletter credential is missing")
        print("Newsletter user and enabled secret version exist.")
        return
    password = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40))
    url = f"postgres://newsletter:{password}@/newsletter?host=/cloudsql/{PROJECT}:us-central1:{INSTANCE}"
    path = f"/instances/{INSTANCE}/users"
    if exists:
        operation = api("PUT", path + "?name=" + quote("newsletter"), {"name": "newsletter", "password": password})
    else:
        operation = api("POST", path, {"name": "newsletter", "password": password})
    operation_name = operation["name"]
    while True:
        operation = api("GET", "/operations/" + quote(operation_name, safe=""))
        if operation.get("status") == "DONE":
            if operation.get("error"):
                raise RuntimeError("Cloud SQL user operation failed")
            break
        time.sleep(3)
    gcloud("secrets", "versions", "add", SECRET, "--data-file=-", input_bytes=url.encode())
    print("Newsletter credential provisioned.")


if __name__ == "__main__":
    try:
        provision()
    except Exception:
        print("Newsletter credential provisioning failed; inspect user and secret version state before retrying.", file=sys.stderr)
        sys.exit(1)
