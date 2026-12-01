#!/usr/bin/env python3
"""Reject incomplete imports and remove READMEs unsafe for the current renderer."""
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


def safe_readme(text):
    if len(text.encode("utf-8")) > MAX_README_BYTES:
        return False
    if sum(text.count(c) for c in "[]*_") > MAX_MARKERS_TOTAL:
        return False
    for line in text.splitlines():
        stripped = line.lstrip()
        depth = 0
        while stripped.startswith(">"):
            depth += 1
            stripped = stripped[1:].lstrip()
        if depth > MAX_QUOTE_DEPTH or sum(line.count(c) for c in "[]*_") > MAX_MARKERS_PER_LINE:
            return False
    return True


def check_modules(modules):
    missing = REQUIRED_MODULES - set(modules)
    if len(modules) < MIN_MODULES or missing:
        raise ValueError(f"incomplete catalog: {len(modules)} modules; missing {sorted(missing)}")


def guard(path):
    with sqlite3.connect(path) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("catalog integrity check failed")
        rows = db.execute("SELECT module, readme FROM packages WHERE distribution = 'GitHub'").fetchall()
        check_modules([module for module, _ in rows])
        for module, readme in rows:
            if readme and not safe_readme(readme):
                db.execute("UPDATE packages SET readme = '' WHERE module = ?", (module,))
                print(f"omitted unsafe README: {module}")
        row = db.execute("SELECT readme FROM packages WHERE module = ?", ("github.com/iyilang/db",)).fetchone()
        if not row or not row[0]:
            raise ValueError("required db README is missing or unsafe")
        print(f"catalog guard passed: {len(rows)} GitHub modules")


if __name__ == "__main__":
    if sys.argv[1] == "--json":
        with open(sys.argv[2], encoding="utf-8") as source:
            payload = json.load(source)
        check_modules([p["module"] for p in payload["packages"] if p["distribution"] == "GitHub"])
    else:
        guard(sys.argv[1])
