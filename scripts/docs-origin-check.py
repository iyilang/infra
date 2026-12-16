#!/usr/bin/env python3
"""Check the new Cloud Run origin before restoring its public Hosting rewrite."""
import os
import re
import subprocess
from urllib.request import HTTPRedirectHandler, Request, build_opener

CSP = "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check(origin):
    if not re.fullmatch(r"https://[a-z0-9][a-z0-9-]*(?:\.[a-z0-9][a-z0-9-]*)*\.run\.app", origin):
        raise ValueError("invalid docs origin")
    token = subprocess.check_output(["gcloud", "auth", "print-identity-token", "--include-email", "--audiences=" + origin], text=True).strip()
    if not token or "\n" in token:
        raise ValueError("invalid origin token")
    request = Request(origin + "/health", headers={"Authorization": "Bearer " + token})
    with build_opener(NoRedirect()).open(request, timeout=30) as response:
        if response.status != 200 or response.headers.get("Content-Security-Policy") != CSP or not response.read(4096):
            raise ValueError("unhealthy docs origin")
    print("Authenticated Docs origin is healthy.")


if __name__ == "__main__":
    check(os.environ["IYI_DOCS_ORIGIN"])
