#!/usr/bin/env python3
"""Check one published docs page against its exports JSON.

The apply job has python3 and curl but no iyi, so this reads what the site
serves. For module M of a package at version V it requires:

- every non-private `rendered` signature of M in the exports JSON occurs in the
  page's text (tags dropped, entities decoded, whitespace collapsed);
- the page carries a title, a meta description, a canonical link, og:title and
  a valid JSON-LD script.

Usage: check-docs.py BASE PACKAGE VERSION MODULE
  e.g. check-docs.py https://iyi-packs.web.app github.com/iyilang/db v0.5.0 db
"""
from html.parser import HTMLParser
import json
import sys
import urllib.request

# The GPTBot crawler's own user agent, so the check sees what the crawler sees.
USER_AGENT = "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; GPTBot/1.2; +https://openai.com/gptbot)"


class PageReader(HTMLParser):
    """Collects the page text without script or style content, and its metadata."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text = []
        self.title = ""
        self.meta = {}
        self.canonical = ""
        self.ld_json_valid = False
        self._skip = 0
        self._in_title = False
        self._in_ld_json = False
        self._ld_data = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag in ("script", "style"):
            self._skip += 1
            if tag == "script" and values.get("type") == "application/ld+json":
                self._in_ld_json = True
                self._ld_data = []
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = values.get("name") or values.get("property")
            if key:
                self.meta[key] = values.get("content") or ""
        elif tag == "link" and (values.get("rel") or "").lower() == "canonical":
            self.canonical = values.get("href") or ""

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
        if tag == "script" and self._in_ld_json:
            self._in_ld_json = False
            try:
                json.loads("".join(self._ld_data))
                self.ld_json_valid = True
            except ValueError:
                pass
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_ld_json:
            self._ld_data.append(data)
        if self._in_title:
            self.title += data
        if not self._skip:
            self.text.append(data)

    def page_text(self):
        return normalize("".join(self.text))


def normalize(text):
    return " ".join(text.split())


def signatures(node):
    """Every `rendered` signature under *node* whose own visibility is not private."""
    found = []
    if isinstance(node, dict):
        if "rendered" in node and node.get("visibility") != "private":
            found.append(node["rendered"])
        for child in node.values():
            found.extend(signatures(child))
    elif isinstance(node, list):
        for child in node:
            found.extend(signatures(child))
    return found


def problems(exports, page_html, package, module):
    """Return the reasons this page fails the check; an empty list passes."""
    reasons = []
    if exports.get("package") != package:
        reasons.append(f"exports JSON names package {exports.get('package')!r}, not {package!r}")
    matches = [entry for entry in exports.get("modules", []) if entry.get("module") == module]
    if len(matches) != 1:
        reasons.append(f"exports JSON has {len(matches)} entries for module {module!r}, not 1")
        return reasons
    expected = [normalize(sig) for sig in signatures(matches[0].get("api", {}))]
    if not expected:
        reasons.append(f"module {module!r} has no non-private signatures to check")
    reader = PageReader()
    reader.feed(page_html)
    reader.close()
    text = reader.page_text()
    for signature in expected:
        if signature not in text:
            reasons.append(f"signature missing from page text: {signature}")
    if not normalize(reader.title):
        reasons.append("page has no title")
    if not normalize(reader.meta.get("description", "")):
        reasons.append("page has no meta description")
    if not reader.canonical:
        reasons.append("page has no canonical link")
    if not normalize(reader.meta.get("og:title", "")):
        reasons.append("page has no og:title")
    if not reader.ld_json_valid:
        reasons.append("page has no valid JSON-LD script")
    return reasons


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8")


def main(argv):
    if len(argv) != 4:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    base, package, version, module = argv
    base = base.rstrip("/")
    exports = json.loads(fetch(f"{base}/{package}@{version}/-/exports.json"))
    page = fetch(f"{base}/{package}@{version}/{module}")
    reasons = problems(exports, page, package, module)
    if reasons:
        for reason in reasons:
            print(f"docs check failed: {reason}", file=sys.stderr)
        return 1
    print(f"docs check passed: {package}@{version} module {module}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
