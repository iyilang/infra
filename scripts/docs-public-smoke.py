#!/usr/bin/env python3
"""Check public documentation routes after enabling the store."""
from time import monotonic
from urllib.error import HTTPError
from urllib.request import urlopen

BASE = "https://docs.iyi.dev"
CSP = "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"


def request(path):
    try:
        with urlopen(BASE + path, timeout=10) as response:
            return response.status, response.headers, response.read()
    except HTTPError as error:
        return error.code, error.headers, error.read()


def main():
    for path in ("/std", "/github.com/iyilang/pg"):
        status, headers, body = request(path)
        if status != 200 or not body or headers.get("Content-Security-Policy") != CSP:
            raise RuntimeError(f"unexpected docs response for {path}: {status}")
    for path in ("/current", "/index/x.json", "/exports/sha256/x.json", "/builds/x", "/attest/x"):
        status, _, _ = request(path)
        if status != 404:
            raise RuntimeError(f"store path exposed: {path}: {status}")
    for _ in range(10):
        start = monotonic()
        status, _, _ = request("/github.com/iyilang/pg")
        elapsed = monotonic() - start
        if status != 200 or elapsed >= 3:
            raise RuntimeError(f"module request failed latency check: {status}, {elapsed:.3f}s")
    print("Public docs routes and latency passed.")


if __name__ == "__main__":
    main()
