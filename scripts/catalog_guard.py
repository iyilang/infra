#!/usr/bin/env python3
"""Check a served catalog against the committed module floor."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent


def load_requirements(path=ROOT / "deploy/packs-catalog.json"):
    with open(path, encoding="utf-8") as source:
        config = json.load(source)
    if (not isinstance(config, dict) or set(config) != {"min_modules", "required_modules", "required_readmes"} or
            type(config["min_modules"]) is not int or config["min_modules"] < 1 or
            any(not isinstance(config[key], list) or not config[key] or
                any(not isinstance(item, str) or not item for item in config[key]) or
                sorted(set(config[key])) != config[key]
                for key in ("required_modules", "required_readmes"))):
        raise ValueError("invalid catalog requirements")
    return config


def check_modules(modules, config):
    missing = set(config["required_modules"]) - set(modules)
    if len(modules) < config["min_modules"] or missing:
        raise ValueError(f"incomplete catalog: {len(modules)} modules; missing {sorted(missing)}")


def main(args):
    if len(args) != 2 or args[0] != "--json":
        raise ValueError("usage: catalog_guard.py --json FILE")
    with open(args[1], encoding="utf-8") as source:
        payload = json.load(source)
    modules = [p["module"] for p in payload["packages"] if p["distribution"] == "GitHub"]
    check_modules(modules, load_requirements())
    print(f"catalog guard passed: {len(modules)} GitHub modules")


if __name__ == "__main__":
    main(sys.argv[1:])
