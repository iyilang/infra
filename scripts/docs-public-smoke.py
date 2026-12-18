#!/usr/bin/env python3
"""Check public documentation routes after enabling the store."""
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, build_opener

BASE = "https://docs.iyi.dev"
CSP = "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Title(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_title = False
        self.titles = []

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
            self.titles.append("")

    def handle_data(self, data):
        if self.in_title:
            self.titles[-1] += data

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False


OPENER = build_opener(NoRedirect())


def request(path):
    try:
        with OPENER.open(BASE + path, timeout=10) as response:
            return response.status, response.headers, response.read()
    except HTTPError as error:
        return error.code, error.headers, error.read()


def main():
    for path, title in (("/health", None), ("/std", "Standard library | iyi docs"),
                        ("/packages", "Packages | iyi docs"), ("/browse", "Browse documentation | iyi docs")):
        status, headers, body = request(path)
        if status != 200 or not body or headers.get("Content-Security-Policy") != CSP:
            raise RuntimeError(f"unexpected docs response for {path}: {status}")
        if title is None:
            if body.strip() != b"ok":
                raise RuntimeError("unexpected docs health body")
        else:
            parser = Title()
            try:
                parser.feed(body.decode("utf-8"))
            except UnicodeError:
                raise RuntimeError(f"invalid docs page encoding for {path}") from None
            if parser.titles != [title]:
                raise RuntimeError(f"unexpected docs page title for {path}")
    for path in ("/current", "/index/x.json", "/exports/sha256/x.json", "/builds/x", "/attest/x"):
        status, _, _ = request(path)
        if status != 404:
            raise RuntimeError(f"store path exposed: {path}: {status}")
    print("Public docs health, pages, headers and store-path isolation passed.")


if __name__ == "__main__":
    main()
