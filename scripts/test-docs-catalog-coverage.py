#!/usr/bin/env python3
"""Exercise catalog coverage refusal cases."""
import copy
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("coverage", Path(__file__).with_name("docs-catalog-coverage.py"))
coverage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(coverage)
raw = {"packages": [{"module": "github.com/iyi/a", "version": "v1.2.3"},
                    {"module": "github.com/iyi/b", "version": ""},
                    {"module": "github.com/iyi/app", "kind": "application", "version": "v1.0.0"},
                    {"module": "github.com/iyi/hide", "hidden": True}]}
catalog = coverage.catalog_entries(raw)
assert catalog == {"github.com/iyi/a": True, "github.com/iyi/b": False}
index = {"modules": [{"module": "github.com/iyi/a", "versions": [{"tag": "v1.2.3"}]}]}
coverage.check_index(catalog, index)
coverage.check_page(catalog, '<a href="/github.com/iyi/a">A</a><a href="/github.com/iyi/b">B</a>')
coverage.check_index(catalog, {"modules": [{"module": "github.com/iyi/a", "versions": []}]})
for candidate in ({"modules": []},
                  {"modules": [{"module": "github.com/iyi/a", "versions": [1], "listed": False}]}):
    try:
        coverage.check_index(catalog, candidate)
    except ValueError:
        pass
    else:
        raise AssertionError("missing tagged module accepted")
try:
    coverage.check_page(catalog, '<a href="/github.com/iyi/a">A</a>')
except ValueError:
    pass
else:
    raise AssertionError("missing package link accepted")
for bad in ({"packages": []}, {"packages": [raw["packages"][0], copy.deepcopy(raw["packages"][0])]}):
    try:
        coverage.catalog_entries(bad)
    except ValueError:
        pass
    else:
        raise AssertionError("invalid catalog accepted")
