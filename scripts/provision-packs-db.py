#!/usr/bin/env python3
"""Provision packs database users without storing credentials in Terraform state."""
import datetime
import hashlib
import json
import os
import re
import secrets
import string
import subprocess
import sys
import time
import urllib.request
from urllib.error import HTTPError, URLError
from urllib.parse import quote

PROJECT = "iyi-lang"
INSTANCE = "iyi-newsletter"
BASE = f"https://sqladmin.googleapis.com/sql/v1beta4/projects/{PROJECT}"


def gcloud(*args, input_bytes=None):
    env = dict(os.environ, CLOUDSDK_CORE_DISABLE_FILE_LOGGING="true", CLOUDSDK_CORE_LOG_HTTP="false")
    return subprocess.run(["gcloud", *args, "--project=" + PROJECT, "--quiet"], input=input_bytes,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, env=env).stdout


def api(method, path, body=None):
    token = gcloud("auth", "print-access-token").decode().strip()
    request = urllib.request.Request(BASE + path, method=method,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        data=None if body is None else json.dumps(body).encode())
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


# Cloud Run resolves an image index to a platform manifest in its executions.
# Never trust an unverified registry response or send this token to a redirect.
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ImageCheckError(RuntimeError):
    pass


def _get_json(url, accept, max_bytes=1_048_576):
    token = gcloud("auth", "print-access-token").decode("ascii").strip()
    if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,8192}", token):
        raise ImageCheckError("invalid access token response")
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token, "Accept": accept})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=30) as response:
            data = response.read(max_bytes + 1)
    except HTTPError as error:
        raise ImageCheckError("HTTP " + str(error.code)) from None
    except (URLError, TimeoutError, OSError):
        raise ImageCheckError("request failed") from None
    if len(data) > max_bytes:
        raise ImageCheckError("response exceeds size limit")
    try:
        parsed = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise ImageCheckError("invalid JSON response") from None
    return data, parsed


def cloud_run_job_v2(name):
    if name != "iyi-packs-catalog":
        raise ImageCheckError("unexpected job")
    url = f"https://run.googleapis.com/v2/projects/{PROJECT}/locations/us-central1/jobs/{name}"
    _, job = _get_json(url, "application/json")
    return job


def timestamp_ns(value):
    if not isinstance(value, str):
        raise ImageCheckError("missing timestamp")
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)", value)
    if not match:
        raise ImageCheckError("invalid timestamp")
    try:
        instant = datetime.datetime.fromisoformat(match.group(1) + match.group(3).replace("Z", "+00:00"))
        seconds = int(instant.timestamp())
    except ValueError:
        raise ImageCheckError("invalid timestamp") from None
    return seconds * 1_000_000_000 + int((match.group(2) or "").ljust(9, "0"))


def catalog_index_contains(job_image, execution_image):
    pattern = r"(us-central1-docker\.pkg\.dev/" + re.escape(PROJECT) + r"/iyi/packs-catalog)@sha256:([0-9a-f]{64})"
    job = re.fullmatch(pattern, job_image) if isinstance(job_image, str) else None
    execution = re.fullmatch(pattern, execution_image) if isinstance(execution_image, str) else None
    if not job or not execution or job.group(1) != execution.group(1):
        raise ImageCheckError("images must be immutable digests of the catalog Artifact Registry image")
    digest = "sha256:" + job.group(2)
    url = "https://us-central1-docker.pkg.dev/v2/" + job.group(1).split("/", 1)[1] + "/manifests/" + digest
    oci = "application/vnd.oci.image.index.v1+json"
    docker = "application/vnd.docker.distribution.manifest.list.v2+json"
    media = (oci, docker, "application/vnd.oci.image.manifest.v1+json",
             "application/vnd.docker.distribution.manifest.v2+json")
    data, index = _get_json(url, ", ".join(media))
    if hashlib.sha256(data).hexdigest() != job.group(2):
        raise ImageCheckError("manifest digest does not match job image")
    if not isinstance(index, dict) or index.get("schemaVersion") != 2 or index.get("mediaType") not in (oci, docker):
        raise ImageCheckError("job manifest is not an image index")
    children = index.get("manifests")
    if not isinstance(children, list) or not children or len(children) > 128:
        raise ImageCheckError("image index has an invalid number of manifests")
    matched = False
    for child in children:
        if not isinstance(child, dict):
            raise ImageCheckError("malformed image index child")
        platform = child.get("platform")
        platform = platform if isinstance(platform, dict) else {}
        os_name, architecture = platform.get("os"), platform.get("architecture")
        child_digest = child.get("digest")
        short = child_digest[:19] if isinstance(child_digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", child_digest) else "invalid"
        os_label = os_name if isinstance(os_name, str) and re.fullmatch(r"[a-z0-9_-]{1,24}", os_name) else "unknown"
        arch_label = architecture if isinstance(architecture, str) and re.fullmatch(r"[a-z0-9_-]{1,24}", architecture) else "unknown"
        print(f"Catalog index child: digest={short} platform={os_label}/{arch_label}")
        annotations = child.get("annotations", {})
        if (os_name == "linux" and architecture == "amd64" and child_digest == "sha256:" + execution.group(2)
                and child.get("mediaType") in media[2:] and isinstance(annotations, dict)
                and annotations.get("vnd.docker.reference.type") != "attestation-manifest"):
            matched = True
    if not matched:
        raise ImageCheckError("execution digest is not a linux/amd64 image index child")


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
