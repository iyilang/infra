#!/usr/bin/env python3
"""Exercise activation classification against malformed and previous states."""
import copy
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("activation", Path(__file__).with_name("docs-activation.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
row = {"mode": "managed", "address": m.ADDRESS, "change": {"actions": ["update"], "before": {"template": [{"containers": [{"env": []}]}]}}}
plan = {"resource_changes": [row]}
assert m.activation(plan)
secret = {"name": "DATABASE_URL", "value_source": [{"secret_key_ref": [{"secret": "iyi-docs-database-url", "version": "latest"}]}]}
current = copy.deepcopy(plan)
current["resource_changes"][0]["change"]["before"]["template"][0]["containers"][0]["env"].append(secret)
assert not m.activation(current)
created = copy.deepcopy(plan)
created["resource_changes"][0]["change"] = {"actions": ["create"], "before": None}
assert m.activation(created)
invalid = copy.deepcopy(current)
invalid["resource_changes"][0]["change"]["before"]["template"][0]["containers"][0]["env"][0]["value_source"][0]["secret_key_ref"][0]["secret"] = "wrong"
for bad in ({"resource_changes": []}, invalid, {"resource_changes": [row, row]}, {"resource_changes": [{**row, "change": {"before": None, "actions": ["update"]}}]}):
    try:
        m.activation(bad)
    except (ValueError, KeyError, IndexError, TypeError):
        pass
    else:
        raise AssertionError("invalid previous state accepted")
