#!/usr/bin/env python3
"""Compare the catalog to a published index or the public packages page."""
import argparse
from html.parser import HTMLParser
import json
import re
import sys
from urllib.request import urlopen

VERSION = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?\Z")
MODULE = re.compile(r"github\.com/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)/([a-z0-9][a-z0-9._-]{0,99})(?:/(v(?:[2-9]|[1-9][0-9]+)))?\Z")


def catalog_entries(catalog):
    entries = catalog["packages"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("catalog has no packages")
    result = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("invalid catalog entry")
        if entry.get("kind") == "application" or entry.get("hidden") is True:
            continue
        module = entry.get("module")
        match = MODULE.fullmatch(module) if isinstance(module, str) else None
        if (not match or ".." in match.group(2) or
                (match.group(3) and int(match.group(3)[1:]) > 2147483647) or module in result):
            raise ValueError("invalid or duplicate catalog module")
        version = entry.get("version", "")
        if not isinstance(version, str):
            raise ValueError("invalid catalog version")
        parsed = VERSION.fullmatch(version)
        valid = bool(parsed and all(int(parsed.group(i)) <= 2147483647 for i in (1, 2, 3)) and
                     not any(len(part) > 1 and part.startswith("0") for part in
                             (parsed.group(4) or "").split(".") if part.isdigit()))
        result[module] = valid
    if not result:
        raise ValueError("catalog has no eligible modules")
    return result


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = set()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href", "")
            if href.startswith("/github.com/"):
                self.paths.add(href.split("?", 1)[0].split("#", 1)[0].rstrip("/"))


def check_index(catalog, index):
    modules = index["modules"]
    if not isinstance(modules, list):
        raise ValueError("invalid published modules")
    indexed = {}
    for item in modules:
        module = item["module"]
        if module in indexed or not isinstance(item.get("versions"), list):
            raise ValueError("invalid published module")
        indexed[module] = item
    missing = [name for name, tagged in catalog.items() if tagged and
               (name not in indexed or indexed[name].get("listed") is False)]
    if missing:
        raise ValueError("tagged catalog modules missing from the index: " + ", ".join(sorted(missing)))
    # Docs are built on the first visit, so a listed module can have a tag and no
    # build yet: a package's first release must not block every deploy.
    waiting = sorted(name for name, tagged in catalog.items() if tagged and not indexed[name]["versions"])
    if waiting:
        print("Awaiting a first build: " + ", ".join(waiting))


def check_page(catalog, page):
    links = Links()
    links.feed(page)
    missing = sorted(name for name in catalog if "/" + name not in links.paths)
    if missing:
        raise ValueError("catalog modules missing from packages page: " + ", ".join(missing))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--index", help="validated index emitted by docs_read_current")
    args = parser.parse_args()
    with urlopen("https://packs.iyi.dev/packages.json", timeout=30) as response:
        catalog = catalog_entries(json.load(response))
    if args.index:
        with open(args.index, encoding="utf-8") as source:
            check_index(catalog, json.loads(source.readline()))
    else:
        with urlopen("https://docs.iyi.dev/packages", timeout=30) as response:
            check_page(catalog, response.read().decode("utf-8"))
    print(f"Catalog coverage verified for {len(catalog)} modules.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, UnicodeError) as error:
        print(f"Catalog coverage failed: {error}", file=sys.stderr)
        sys.exit(1)
