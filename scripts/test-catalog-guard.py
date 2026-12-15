#!/usr/bin/env python3
"""Check the served catalog floor and configuration validation."""
import json
from pathlib import Path
import subprocess
import tempfile
import catalog_guard as guard

config = guard.load_requirements()
modules = sorted(set(config["required_modules"]) | {f"github.com/example/mod{i}" for i in range(config["min_modules"])})
guard.check_modules(modules, config)
for invalid in (modules[:config["min_modules"] - 1], [m for m in modules if m != config["required_modules"][0]]):
    try:
        guard.check_modules(invalid, config)
    except ValueError:
        pass
    else:
        raise AssertionError("incomplete catalog accepted")
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "catalog.json"
    path.write_text(json.dumps({"packages": [{"module": m, "distribution": "GitHub"} for m in modules]}))
    result = subprocess.run(["python3", str(Path(guard.__file__)), "--json", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    path.write_text(json.dumps({"packages": [{"module": "stdlib", "distribution": "Standard library"}]}))
    result = subprocess.run(["python3", str(Path(guard.__file__)), "--json", str(path)], capture_output=True, text=True)
    assert result.returncode != 0, "empty GitHub catalog accepted"
    path.write_text(json.dumps({**config, "min_modules": True}))
    try:
        guard.load_requirements(path)
    except ValueError:
        pass
    else:
        raise AssertionError("invalid catalog floor accepted")
print("Catalog JSON guard rejects missing modules, undersized catalogs, and invalid floors.")
