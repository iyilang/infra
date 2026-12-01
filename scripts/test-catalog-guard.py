#!/usr/bin/env python3
"""Check the catalog guard against the renderer's line model, then against imported catalogs."""
import sqlite3
import tempfile
from pathlib import Path
import catalog_guard as guard

# The renderer splits on LF only, so these are one 20-level quote to it. A splitlines()
# scan would see twenty shallow lines, and each of them would pass.
DEEP_CR = "".join("> \r" for _ in range(20)) + "end"
DEEP_U2028 = "".join("> \u2028" for _ in range(20)) + "end"
DEEP_U2029 = "".join("> \u2029" for _ in range(20)) + "end"
assert not guard.safe_readme(DEEP_CR), "lone CR hides a 20-level quote"
assert not guard.safe_readme(DEEP_U2028), "U+2028 hides a 20-level quote"
assert not guard.safe_readme(DEEP_U2029), "U+2029 hides a 20-level quote"
assert not guard.safe_readme("> " * 17 + "x"), "17 levels on one LF line"
assert guard.safe_readme("> " * 16 + "x"), "16 levels is the bound and must pass"
# Lone CR and U+2028 that do not nest are not quote levels, so they must not reject text.
assert guard.safe_readme("first\rsecond\u2028third\u2029fourth"), "plain separators are text"
assert guard.safe_readme("> quoted\r> quoted\n" * 10), "shallow quotes pass"
# A separator counts as a boundary for the renderer's CRLF rule only.
assert guard.normalize_lines("a\r\nb\rc\u2028d") == ["a", "b\rc\u2028d"]
assert not guard.safe_readme("x" * (guard.MAX_README_BYTES + 1)), "over the byte bound"
assert not guard.safe_readme("[" * (guard.MAX_MARKERS_TOTAL + 1)), "over the total marker bound"
assert not guard.safe_readme("[" * (guard.MAX_MARKERS_PER_LINE + 1)), "over the per-line marker bound"

modules = sorted(guard.REQUIRED_MODULES) + [f"github.com/example/mod{i}" for i in range(10)]
guard.check_modules(modules)
for invalid in (modules[:-1], [m for m in modules if m != "github.com/iyilang/db"]):
    try:
        guard.check_modules(invalid)
    except ValueError:
        pass
    else:
        raise AssertionError("incomplete catalog accepted")
def catalog(folder, name, rows):
    path = str(Path(folder) / name)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE packages (module TEXT, distribution TEXT, readme TEXT)")
        db.executemany("INSERT INTO packages VALUES (?, ?, ?)", rows)
    return path




with tempfile.TemporaryDirectory() as tmp:
    full = catalog(tmp, "full.db", [(m, "GitHub", "normal") for m in modules])
    with sqlite3.connect(full) as db:
        db.execute("UPDATE packages SET readme = ? WHERE module = ?", ("> " * 17 + "bad", modules[-1]))
    guard.guard(full)
    with sqlite3.connect(full) as db:
        assert db.execute("SELECT readme FROM packages WHERE module = ?", (modules[-1],)).fetchone()[0] == ""

    # A token-free seed has no GitHub rows: it passes the seed check and fails the complete one.
    seed = catalog(tmp, "seed.db", [("github.com/iyilang/stdlib", "Standard library", "")])
    guard.guard(seed, complete=False)
    try:
        guard.guard(seed)
    except ValueError:
        pass
    else:
        raise AssertionError("seed catalog passed the module floor")

    corrupt = str(Path(tmp) / "corrupt.db")
    Path(corrupt).write_bytes(b"not a sqlite database" * 100)
    try:
        guard.guard(corrupt, complete=False)
    except sqlite3.DatabaseError:
        pass
    else:
        raise AssertionError("corrupt catalog accepted")

print("Separator-aware README depth, catalog floor, must-have modules and seed mode behave as specified.")
