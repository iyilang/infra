#!/usr/bin/env python3
"""Classify an on-demand transition from the checked Terraform plan."""
import json
import sys

ADDRESS = 'google_cloud_run_v2_service.services["iyi-docs"]'


def activation(plan):
    matches = [row for row in plan["resource_changes"] if row.get("address") == ADDRESS and row.get("mode") == "managed"]
    if len(matches) != 1:
        raise ValueError("missing or duplicate docs service in plan")
    change = matches[0]["change"]
    before = change.get("before")
    if before is None:
        if change.get("actions") != ["create"]:
            raise ValueError("unknown previous docs service")
        return True
    containers = before["template"][0]["containers"]
    if len(containers) != 1:
        raise ValueError("invalid previous docs container")
    env = containers[0].get("env") or []
    if not isinstance(env, list) or any(not isinstance(e, dict) for e in env):
        raise ValueError("invalid previous docs environment")
    secrets = [e for e in env if e.get("name") == "DATABASE_URL"]
    if len(secrets) > 1:
        raise ValueError("duplicate previous docs credential")
    if not secrets:
        return True
    refs = secrets[0]["value_source"][0]["secret_key_ref"]
    if len(refs) != 1 or refs[0].get("secret") != "iyi-docs-database-url" or refs[0].get("version") != "latest":
        raise ValueError("unknown previous docs credential")
    return False


if __name__ == "__main__":
    try:
        with open(sys.argv[1], encoding="utf-8") as source:
            print("activation=" + str(activation(json.load(source))).lower())
    except (IndexError, KeyError, TypeError, ValueError, OSError) as error:
        print("Cannot classify docs activation: " + str(error), file=sys.stderr)
        sys.exit(1)
