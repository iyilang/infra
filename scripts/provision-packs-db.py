#!/usr/bin/env python3
"""Provision packs database users without storing credentials in Terraform state."""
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


def enabled_secret(secret):
    versions = gcloud("secrets", "versions", "list", secret, "--format=value(name)").strip()
    if not versions:
        return False
    if gcloud("secrets", "versions", "describe", "latest", "--secret=" + secret,
              "--format=value(state)").strip() != b"ENABLED":
        raise RuntimeError("Latest secret version is not enabled")
    return True


def create_user(name, roles, secret, pool):
    password = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40))
    body = {"name": name, "password": password}
    if roles:
        body["databaseRoles"] = roles
    operation = api("POST", f"/instances/{INSTANCE}/users", body)
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        result = api("GET", "/operations/" + quote(operation["name"], safe=""))
        if result.get("status") == "DONE":
            if result.get("error"):
                raise RuntimeError("Cloud SQL user operation failed")
            break
        time.sleep(3)
    else:
        raise RuntimeError("Cloud SQL user operation timed out")
    url = f"postgres://{name}:{password}@/packs?host=/cloudsql/{PROJECT}:us-central1:{INSTANCE}&max_pool_size={pool}"
    gcloud("secrets", "versions", "add", secret, "--data-file=-", input_bytes=url.encode())


def successful_execution(execution):
    if not isinstance(execution, dict):
        return False
    spec, status = execution.get("spec"), execution.get("status")
    if not isinstance(spec, dict) or not isinstance(status, dict):
        return False
    tasks = spec.get("taskCount")
    succeeded = status.get("succeededCount")
    failed = status.get("failedCount", 0)
    return (type(tasks) is int and tasks > 0 and type(succeeded) is int and
            succeeded >= tasks and type(failed) is int and failed == 0 and
            isinstance(status.get("completionTime"), str) and bool(status["completionTime"].strip()))


def provision():
    with open("deploy/packs.json", encoding="utf-8") as source:
        config = json.load(source)
    if not isinstance(config, dict) or set(config) != {"database_provision", "database_ready", "catalog_paused"} or any(type(v) is not bool for v in config.values()):
        raise ValueError("invalid packs rollout flags")
    if config["database_ready"] and not config["database_provision"]:
        raise ValueError("packs ready without provisioning")
    if not config["database_provision"]:
        print("Packs database provisioning is disabled.")
        return
    if config["catalog_paused"]:
        print("Packs catalog is paused; credential provisioning skipped.")
        return
    with open("deploy/newsletter.json", encoding="utf-8") as source:
        newsletter = json.load(source)
    if newsletter.get("database_provision") is not True:
        raise ValueError("shared instance is not provisioned")
    if api("GET", f"/instances/{INSTANCE}").get("state") != "RUNNABLE":
        raise RuntimeError("Shared Cloud SQL instance is not runnable")
    if not enabled_secret("iyi-packs-github-token"):
        raise RuntimeError("GitHub token secret is missing")
    users = api("GET", f"/instances/{INSTANCE}/users").get("items", [])
    for name, role, secret, pool, required in (
        ("packs_writer", [], "iyi-packs-writer-database-url", 2, True),
        ("packs_reader", ["packs_read"], "iyi-packs-reader-database-url", 3, config["database_ready"]),
    ):
        if not required:
            continue
        matches = [u for u in users if u.get("name") == name]
        if len(matches) > 1 or (matches and matches[0].get("type", "BUILT_IN") != "BUILT_IN"):
            raise RuntimeError("Unexpected Cloud SQL user identity")
        exists = bool(matches)
        version = enabled_secret(secret)
        if exists != version:
            raise RuntimeError("Partial credential state; manual recovery required")
        if exists:
            continue
        if name == "packs_reader":
            executions = json.loads(gcloud("run", "jobs", "executions", "list", "--job", "iyi-packs-catalog",
                                           "--region", "us-central1", "--format=json"))
            if not isinstance(executions, list) or not any(successful_execution(e) for e in executions):
                raise RuntimeError("A successful catalog execution is required")
        create_user(name, role, secret, pool)
    print("Packs credentials are present.")


if __name__ == "__main__":
    try:
        provision()
    except Exception:
        print("Packs credential provisioning failed; inspect instance, execution and credential state before retrying.", file=sys.stderr)
        sys.exit(1)
