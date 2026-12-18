#!/usr/bin/env python3
"""Check Docs health and report on-demand probe states without gating on admission."""
import json
import os
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

import docs_auth

BASE = "https://docs.iyi.dev"
PROBE = "/github.com/jwaldrip/iyi-docs-probe@v0.1.0"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def get(url, headers=None):
    try:
        with build_opener(NoRedirect()).open(Request(url, headers=headers or {}), timeout=30) as response:
            return response.status, response.read().decode("utf-8")
    except HTTPError as error:
        return error.code, error.read().decode("utf-8")


def probe_outcome(code, body):
    if code in (200, 404):
        return "terminal"
    if code == 202:
        return "pending"
    return "unavailable"


def status_ok(status, payload):
    return (status == 200 and isinstance(payload, dict) and
            payload.get("builder", {}).get("attested") is True and
            payload.get("fuse", {}).get("ok") is True)


def await_result(path, status, text, timeout):
    deadline = time.monotonic() + timeout
    while True:
        try:
            code, body = get(BASE + path)
        except (OSError, URLError, UnicodeError):
            return "unavailable"
        result = probe_outcome(code, body)
        if result == "terminal":
            return "terminal" if code == status and text.lower() in body.lower() else "unavailable"
        if result == "unavailable" or time.monotonic() >= deadline:
            return result
        time.sleep(min(5, max(0, deadline - time.monotonic())))


def worker_status(url):
    # CI mints this audience-bound token immediately before this call group.
    token = os.environ["IYI_DOCS_WORKER_TOKEN"]
    if not re.fullmatch(r"[A-Za-z0-9._-]+", token):
        raise RuntimeError("worker token unavailable")
    code, body = get(url + "/status", {"Authorization": "Bearer " + token})
    if code == 403:
        docs_auth.diagnose(token, url, "iyi-docs-worker-b", os.environ["IYI_DEPLOYER_SERVICE_ACCOUNT"])
        deadline = time.monotonic() + 600
        while code == 403:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("worker invocation remained 403 through the IAM propagation window")
            print("Cloud Run initial /status returned 403; retrying within the bounded IAM propagation window.")
            time.sleep(min(10, remaining))
            if time.monotonic() >= deadline:
                raise RuntimeError("worker invocation remained 403 through the IAM propagation window")
            code, body = get(url + "/status", {"Authorization": "Bearer " + token})
    if code != 200:
        return False
    return status_ok(code, json.loads(body))


def main():
    activation = os.environ["IYI_DOCS_ACTIVATION"]
    if activation not in ("true", "false"):
        raise RuntimeError("invalid activation verdict")
    url = os.environ["IYI_DOCS_WORKER_URL"]
    if not re.fullmatch(r"https://[a-z0-9.-]+\.run\.app", url):
        raise RuntimeError("invalid worker URL")
    health, _ = get(BASE + "/health")
    if health != 200 or not worker_status(url):
        raise RuntimeError("docs health, worker FUSE, or builder attestation unavailable")
    if activation == "true":
        run_id = os.environ["IYI_DOCS_RUN_ID"]
        if not re.fullmatch(r"[0-9]+", run_id):
            raise RuntimeError("invalid run identifier")
        for path, code, text in (("/github.com/kemalcr/kemal", 404, "Not an iyi module"),
                                 ("/github.com/iyilang/no-such-repo-" + run_id, 404, "Repository not found"),
                                 (PROBE, 200, "DocsProbe")):
            result = await_result(path, code, text, 5)
            print(f"On-demand probe {path}: {result} (advisory)")
    print("Docs health, worker FUSE and builder attestation passed.")


if __name__ == "__main__":
    main()
