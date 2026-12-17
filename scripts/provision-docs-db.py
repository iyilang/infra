#!/usr/bin/env python3
"""Provision Docs login roles after the current catalog migration succeeds."""
import importlib.util
import json
import os
from pathlib import Path
import sys

spec = importlib.util.spec_from_file_location("packs_credentials", Path(__file__).with_name("provision-packs-db.py"))
packs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(packs)


def current_catalog_succeeded(job, executions):
    """Require the latest execution, not an older success, to run the current image."""
    try:
        images = [container["image"] for container in job["spec"]["template"]["spec"]["template"]["spec"]["containers"]]
        if len(images) != 1 or not isinstance(images[0], str) or not images[0]:
            return False
        if not isinstance(executions, list) or not executions:
            return False
        if any(not isinstance(e.get("metadata", {}).get("creationTimestamp"), str)
               or not e["metadata"]["creationTimestamp"] for e in executions):
            return False
        latest = max(executions, key=lambda e: e["metadata"]["creationTimestamp"])
        actual = [container["image"] for container in latest["spec"]["template"]["spec"]["containers"]]
        return actual == images and packs.successful_execution(latest)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def provision():
    with open("deploy/docs.json", encoding="utf-8") as source:
        config = json.load(source)
    if isinstance(config, dict) and set(config) == {"public"}:
        config = {"pipeline": "off", "on_demand": False, **config}
    if (not isinstance(config, dict) or set(config) != {"public", "pipeline", "on_demand"}
            or type(config["public"]) is not bool or type(config["on_demand"]) is not bool
            or config["pipeline"] not in ("off", "dark", "on")
            or (config["pipeline"] == "on" and not config["public"])
            or (config["on_demand"] and config["pipeline"] != "on")):
        raise ValueError("invalid Docs rollout flags")
    if config["pipeline"] == "off":
        print("Docs pipeline provisioning is disabled.")
        return
    if os.environ.get("TF_VAR_docs_pipeline_ready") != "true":
        raise ValueError("Docs pipeline bootstrap is not ready")
    if packs.api("GET", f"/instances/{packs.INSTANCE}").get("state") != "RUNNABLE":
        raise RuntimeError("Shared Cloud SQL instance is not runnable")
    job = json.loads(packs.gcloud("run", "jobs", "describe", "iyi-packs-catalog", "--region", "us-central1", "--format=json"))
    executions = json.loads(packs.gcloud("run", "jobs", "executions", "list", "--job", "iyi-packs-catalog", "--region", "us-central1", "--format=json"))
    if not current_catalog_succeeded(job, executions):
        raise RuntimeError("Latest catalog execution did not succeed with the current image")
    users = packs.api("GET", f"/instances/{packs.INSTANCE}/users").get("items", [])
    if not isinstance(users, list):
        raise RuntimeError("Unexpected Cloud SQL user list")
    provision_login(users, "docs_worker_login", "docs_worker", "iyi-docs-worker-database-url")
    if config["on_demand"]:
        provision_login(users, "docs_web_login", "docs_web", "iyi-docs-database-url")


def provision_login(users, name, role, secret):
    matches = [u for u in users if u.get("name") == name]
    if (len(matches) > 1 or (matches and
            (matches[0].get("type", "BUILT_IN") != "BUILT_IN"
             or matches[0].get("databaseRoles") != [role]))):
        raise RuntimeError("Unexpected Cloud SQL user identity or role membership")
    exists = bool(matches)
    version = packs.enabled_secret(secret)
    if exists != version:
        raise RuntimeError("Partial credential state; manual recovery required")
    if not exists:
        # libpq ignores max_pool_size; psql requires a URL without that parameter.
        import secrets
        import string
        import time
        from urllib.parse import quote
        password = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40))
        operation = packs.api("POST", f"/instances/{packs.INSTANCE}/users", {
            "name": name, "password": password, "databaseRoles": [role]})
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            result = packs.api("GET", "/operations/" + quote(operation["name"], safe=""))
            if result.get("status") == "DONE":
                if result.get("error"):
                    raise RuntimeError("Cloud SQL user operation failed")
                break
            time.sleep(3)
        else:
            raise RuntimeError("Cloud SQL user operation timed out")
        url = f"postgres://{name}:{password}@/packs?host=/cloudsql/{packs.PROJECT}:us-central1:{packs.INSTANCE}"
        packs.gcloud("secrets", "versions", "add", secret, "--data-file=-", input_bytes=url.encode())
    print(f"Docs {role} credential is present.")


if __name__ == "__main__":
    try:
        provision()
    except Exception:
        print("Docs credential provisioning failed; inspect catalog execution and credential state before retrying.", file=sys.stderr)
        sys.exit(1)
