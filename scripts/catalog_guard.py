#!/usr/bin/env python3
"""Check the packs catalog before it is published, and bound READMEs before the renderer sees them.

Usage:
  catalog_guard.py DB           an imported catalog: integrity, README bounds, module floor, must-have modules
  catalog_guard.py --seed DB    the migration-seeded catalog (no token): integrity and README bounds only
  catalog_guard.py --json FILE  a served packages.json: module floor and must-have modules
"""
import json
import sqlite3
import sys

MIN_MODULES = 19
REQUIRED_MODULES = frozenset({
    "github.com/iyilang/db", "github.com/iyilang/pg", "github.com/iyilang/sqlite",
    "github.com/iyilang/mysql", "github.com/iyilang/miyrate", "github.com/iyilang/redis",
    "github.com/iyilang/jwt", "github.com/sdogruyol/iyi-web", "github.com/jwaldrip/markd",
})
MAX_README_BYTES = 128 * 1024
MAX_MARKERS_PER_LINE = 32
MAX_MARKERS_TOTAL = 256
MAX_QUOTE_DEPTH = 16


def normalize_lines(text):
    # The renderer (packs src/markdown.iyi) turns CRLF into LF and splits on LF only.
    # Splitting on any other separator would read the same README differently.
    return text.replace("\r\n", "\n").split("\n")


def quote_depth_exceeds(line):
    # The renderer strips whitespace, then removes one '>' per nesting level, so
    # separators between the '>' characters still nest. Python's isspace() is a
    # superset of iyi's whitespace, so this count is never lower than the renderer's.
    i, depth, n = 0, 0, len(line)
    while True:
        while i < n and line[i].isspace():
            i += 1
        if i >= n or line[i] != ">":
            return False
        depth += 1
        if depth > MAX_QUOTE_DEPTH:
            return True
        i += 1


def safe_readme(text):
    if len(text.encode("utf-8")) > MAX_README_BYTES:
        return False
    if sum(text.count(c) for c in "[]*_") > MAX_MARKERS_TOTAL:
        return False
    for line in normalize_lines(text):
        if sum(line.count(c) for c in "[]*_") > MAX_MARKERS_PER_LINE or quote_depth_exceeds(line):
            return False
    return True


def check_modules(modules):
    missing = REQUIRED_MODULES - set(modules)
    if len(modules) < MIN_MODULES or missing:
        raise ValueError(f"incomplete catalog: {len(modules)} modules; missing {sorted(missing)}")


def guard(path, complete=True):
    with sqlite3.connect(path) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("catalog integrity check failed")
        rows = db.execute("SELECT module, readme FROM packages WHERE distribution = 'GitHub'").fetchall()
        for module, readme in rows:
            if readme and not safe_readme(readme):
                db.execute("UPDATE packages SET readme = '' WHERE module = ?", (module,))
                print(f"omitted unsafe README: {module}")
        if complete:
            check_modules([module for module, _ in rows])
            row = db.execute("SELECT readme FROM packages WHERE module = ?", ("github.com/iyilang/db",)).fetchone()
            if not row or not row[0]:
                raise ValueError("required db README is missing or unsafe")
        print(f"catalog guard passed: {len(rows)} GitHub modules, complete={complete}")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["--json"]:
        with open(args[1], encoding="utf-8") as source:
            payload = json.load(source)
        check_modules([p["module"] for p in payload["packages"] if p["distribution"] == "GitHub"])
    elif args[:1] == ["--seed"]:
        guard(args[1], complete=False)
    else:
        guard(args[0])
