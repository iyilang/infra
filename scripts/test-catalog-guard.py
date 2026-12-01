#!/usr/bin/env python3
import sqlite3
import tempfile
from pathlib import Path
import catalog_guard as guard

assert guard.safe_readme('# A normal README\n> quoted\n')
assert not guard.safe_readme('x' * (guard.MAX_README_BYTES + 1))
assert not guard.safe_readme('> ' * (guard.MAX_QUOTE_DEPTH + 1) + 'nested')
assert not guard.safe_readme('[' * (guard.MAX_MARKERS_PER_LINE + 1))
modules = sorted(guard.REQUIRED_MODULES) + [f'github.com/example/mod{i}' for i in range(10)]
guard.check_modules(modules)
for invalid in (modules[:-1], [m for m in modules if m != 'github.com/iyilang/db']):
    try:
        guard.check_modules(invalid)
    except ValueError:
        pass
    else:
        raise AssertionError('incomplete catalog accepted')
with tempfile.TemporaryDirectory() as tmp:
    path = str(Path(tmp) / 'catalog.db')
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE packages (module TEXT, distribution TEXT, readme TEXT)')
        db.executemany('INSERT INTO packages VALUES (?, ?, ?)', [(m, 'GitHub', 'normal') for m in modules])
        db.execute('UPDATE packages SET readme = ? WHERE module = ?', ('> ' * 17 + 'bad', modules[-1]))
    guard.guard(path)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT readme FROM packages WHERE module = ?', (modules[-1],)).fetchone()[0] == ''
print('Catalog floor, must-have modules and README bounds reject invalid input.')
