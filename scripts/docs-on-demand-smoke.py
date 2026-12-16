#!/usr/bin/env python3
"""Exercise the three approved public on-demand requests after rollout."""
import json
import os
import re
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BASE = "https://docs.iyi.dev"
PROBE = "/github.com/jwaldrip/iyi-docs-probe@v0.1.0"


def get(url, headers=None):
    try:
        with urlopen(Request(url, headers=headers or {}), timeout=30) as response:
            return response.status, response.read().decode("utf-8")
    except HTTPError as error:
        return error.code, error.read().decode("utf-8")


def await_result(path, status, text, timeout, require_pending=False):
    deadline = time.monotonic() + timeout
    pending = False
    while True:
        code, body = get(BASE + path)
        if code == 202:
            if not re.search(r'<meta\s+http-equiv=["\']refresh["\']', body, re.I):
                raise RuntimeError(f"missing refresh on {path}")
            pending = True
        elif code == status and text.lower() in body.lower():
            if require_pending and not pending:
                raise RuntimeError(f"no initial 202 observed for {path}")
            return
        else:
            raise RuntimeError(f"unexpected response {code} for {path}")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"timed out waiting for {path}")
        time.sleep(5)


def main():
    run_id = os.environ["IYI_DOCS_RUN_ID"]
    if not re.fullmatch(r"[0-9]+", run_id):
        raise RuntimeError("invalid run identifier")
    activation = os.environ["IYI_DOCS_ACTIVATION"]
    if activation not in ("true", "false"):
        raise RuntimeError("invalid activation verdict")
    missing = "/github.com/iyilang/no-such-repo-" + run_id
    if activation == "true":
        # Fail closed if the tagged public repo is unavailable.
        code, _ = get("https://api.github.com/repos/jwaldrip/iyi-docs-probe/git/ref/tags/v0.1.0",
                      {"Accept": "application/vnd.github+json", "User-Agent": "iyi-docs-rollout"})
        if code != 200:
            raise RuntimeError("probe repository or tag unavailable")
        await_result("/github.com/kemalcr/kemal", 404, "Not an iyi module", 180, True)
        await_result(missing, 404, "Repository not found", 180)
        await_result(PROBE, 200, "DocsProbe", 900, True)
        for path in ("/packages", "/browse"):
            status, body = get(BASE + path)
            if status != 200 or "github.com/jwaldrip/iyi-docs-probe" in body:
                raise RuntimeError(f"probe is listed at {path}")
    else:
        status, _ = get(BASE + "/health")
        if status != 200:
            raise RuntimeError("docs health unavailable")
        for path, allowed in ((PROBE, (200, 202)), (missing, (404, 202))):
            status, body = get(BASE + path)
            if status not in allowed or (status == 202 and not re.search(
                    r'<meta\s+http-equiv=["\']refresh["\']', body, re.I)):
                raise RuntimeError(f"unexpected response {status} for {path}")
    url = os.environ["IYI_DOCS_WORKER_URL"]
    if not re.fullmatch(r"https://[a-z0-9.-]+\.run\.app", url):
        raise RuntimeError("invalid worker URL")
    status, body = get(url + "/status", {"Authorization": "Bearer " + os.environ["IYI_DOCS_WORKER_TOKEN"]})
    if status != 200 or json.loads(body).get("builder", {}).get("attested") is not True:
        raise RuntimeError("builder not attested")
    print("On-demand request states, probe, listing and attestation passed.")


if __name__ == "__main__":
    main()
