#!/usr/bin/env python3
"""Check the new public Cloud Run origin anonymously before restoring its Hosting rewrite."""
import os
import re
from urllib.request import HTTPRedirectHandler, Request, build_opener

CSP = "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check(origin):
    if not re.fullmatch(r"https://[a-z0-9][a-z0-9-]*(?:\.[a-z0-9][a-z0-9-]*)*\.run\.app", origin):
        raise ValueError("invalid docs origin")
    # The public Docs origin is anonymous by design (the public proof reads it
    # without a token), so the pre-Hosting check must not need one either.
    request = Request(origin + "/health")
    with build_opener(NoRedirect()).open(request, timeout=30) as response:
        if response.status != 200 or response.headers.get("Content-Security-Policy") != CSP or not response.read(4096):
            raise ValueError("unhealthy docs origin")
    print("Docs origin is healthy.")


if __name__ == "__main__":
    check(os.environ["IYI_DOCS_ORIGIN"])
