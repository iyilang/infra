#!/usr/bin/env python3
"""Check a saved Terraform plan without printing its contents."""
import json
import sys
from collections import Counter
from pathlib import Path

ALLOWED = {
    "google_cloud_run_v2_job",
    "google_cloud_run_v2_service",
    "google_firebase_hosting_custom_domain",
    "google_firebase_hosting_site",
    "google_logging_project_exclusion",
    "google_project_service",
    "google_sql_database",
    "google_sql_database_instance",
}
SERVICES = {
    "run.googleapis.com",
    "sqladmin.googleapis.com",
}


def _has_managed_resources(module):
    if not isinstance(module, dict):
        raise ValueError("invalid prior state")
    resources = module.get("resources", [])
    children = module.get("child_modules", [])
    if not isinstance(resources, list) or not isinstance(children, list):
        raise ValueError("invalid prior state")
    for resource in resources:
        if not isinstance(resource, dict) or resource.get("mode") not in {"managed", "data"}:
            raise ValueError("invalid prior state")
        if resource["mode"] == "managed":
            return True
    return any(_has_managed_resources(child) for child in children)


def first_plan(plan):
    """An empty managed state gets the creation-only policy."""
    if not isinstance(plan, dict):
        raise ValueError("invalid plan")
    prior = plan.get("prior_state")
    if prior is None:
        prior = {}
    if not isinstance(prior, dict):
        raise ValueError("invalid prior state")
    values = prior.get("values")
    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise ValueError("invalid prior state")
    root = values.get("root_module")
    return root is None or not _has_managed_resources(root)


def check(plan, *, database_provision=None, database_ready=False):
    if database_provision is None:
        with (Path(__file__).resolve().parent.parent / "deploy/newsletter.json").open(encoding="utf-8") as source:
            rollout = json.load(source)
        if set(rollout) != {"database_provision", "database_ready"} or any(type(v) is not bool for v in rollout.values()):
            return ["invalid newsletter rollout flags"]
        database_ready = rollout["database_ready"]
        database_provision = rollout["database_provision"]
        if rollout["database_ready"] and not database_provision:
            return ["newsletter ready without provisioning"]
    if not isinstance(plan, dict):
        return ["invalid plan"]
    try:
        creation_only = first_plan(plan)
    except ValueError:
        return ["invalid prior state"]
    errors = []
    if plan.get("errored") is True or plan.get("complete") is False:
        errors.append("plan is incomplete or errored")
    changes = plan.get("resource_changes")
    if not isinstance(changes, list):
        return errors + ["missing resource changes"]
    for resource in changes:
        if not isinstance(resource, dict) or resource.get("mode") not in {"managed", "data"}:
            errors.append("invalid resource change")
            continue
        if resource["mode"] == "data":
            continue
        kind = resource.get("type")
        if kind in {"google_sql_database", "google_sql_database_instance"} and not database_provision:
            errors.append("newsletter database provisioning disabled")
        change = resource.get("change")
        if not isinstance(change, dict):
            errors.append("invalid resource change")
            continue
        actions = change.get("actions")
        if change.get("importing") is not None:
            errors.append("import is forbidden")
        if actions not in (["create"], ["no-op"], ["update"]):
            errors.append("deletion, replacement or unsupported action")
        elif creation_only and actions == ["update"]:
            errors.append("initial plan contains an update")
        if kind not in ALLOWED:
            errors.append("unexpected resource type")
        after = change.get("after")
        if after is None:
            after = {}
        if not isinstance(after, dict):
            errors.append("invalid resource values")
            continue
        if kind in {"google_cloud_run_v2_service", "google_cloud_run_v2_job"}:
            if not isinstance(after.get("name"), str) or not after["name"].startswith("iyi-"):
                errors.append("Cloud Run resource outside the iyi namespace")
        if kind == "google_cloud_run_v2_service" and after.get("name") == "iyi-newsletter":
            try:
                for container in after["template"][0]["containers"]:
                    for env in container.get("env", []):
                        if env.get("name") in {"DATABASE_URL", "RESEND_API_KEY"}:
                            if not database_ready:
                                errors.append("newsletter secret wiring disabled")
                            expected = {"DATABASE_URL": "iyi-newsletter-database-url",
                                        "RESEND_API_KEY": "iyi-newsletter-resend-api-key"}[env["name"]]
                            ref = env["value_source"][0]["secret_key_ref"][0]
                            if ref.get("secret") != expected or ref.get("version") != "latest":
                                errors.append("unexpected newsletter secret reference")
            except (KeyError, IndexError, TypeError):
                errors.append("invalid newsletter service template")
        if kind == "google_firebase_hosting_site":
            if after.get("site_id") not in {"iyi-proxy", "iyi-sum", "iyi-probe", "iyi-packs", "iyi-newsletter"}:
                errors.append("unexpected Hosting site")
        if kind == "google_project_service":
            if after.get("project") != "iyi-lang" or after.get("service") not in SERVICES:
                errors.append("API or project outside the intended scope")
        if kind == "google_sql_database_instance":
            try:
                settings = after["settings"][0]
                network = settings["ip_configuration"][0]
                backups = settings["backup_configuration"][0]
                unknown = change.get("after_unknown", {})
                unknown_settings = unknown.get("settings", [{}])
                unknown_network = (unknown_settings[0].get("ip_configuration", [{}]) if isinstance(unknown_settings, list) else [True])[0]
                valid = (resource.get("address") == "google_sql_database_instance.newsletter[0]"
                         and after.get("name") == "iyi-newsletter" and after.get("project") == "iyi-lang"
                         and after.get("database_version") == "POSTGRES_16" and after.get("deletion_protection") is True
                         and settings.get("deletion_protection_enabled") is True
                         and settings.get("tier") == "db-f1-micro" and settings.get("edition") == "ENTERPRISE"
                         and settings.get("availability_type") == "ZONAL" and settings.get("disk_size") == 10
                         and settings.get("disk_autoresize_limit") == 10
                         and backups.get("enabled") is True and network.get("ipv4_enabled") is True
                         and network.get("ssl_mode") == "ENCRYPTED_ONLY" and network.get("authorized_networks") == []
                         and isinstance(unknown_network, dict) and not unknown_network.get("authorized_networks"))
            except (KeyError, IndexError, TypeError, AttributeError):
                valid = False
            if not valid:
                errors.append("unexpected Cloud SQL instance")
        if kind == "google_sql_database":
            if (resource.get("address") != "google_sql_database.newsletter[0]" or after.get("project") != "iyi-lang"
                    or after.get("instance") != "iyi-newsletter" or after.get("name") != "newsletter"
                    or after.get("deletion_policy") != "PREVENT"):
                errors.append("unexpected Cloud SQL database")
    return errors


def summary(plan, errors):
    mode = "initial creation-only" if first_plan(plan) else "subsequent non-destructive"
    counts = Counter()
    changes = plan.get("resource_changes", [])
    if isinstance(changes, list):
        for resource in changes:
            if isinstance(resource, dict) and resource.get("mode") == "managed":
                change = resource.get("change")
                actions = change.get("actions") if isinstance(change, dict) else None
                if actions == ["create"]:
                    counts["create"] += 1
                elif actions == ["update"]:
                    counts["update"] += 1
                elif actions == ["no-op"]:
                    counts["no-op"] += 1
                else:
                    counts["other"] += 1
    verdict = "rejected" if errors else "accepted"
    return (
        f"Terraform plan {verdict} ({mode}): {counts['create']} create, "
        f"{counts['update']} update, {counts['no-op']} no-op, {counts['other']} other."
    )


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: check-plan.py PLAN_JSON")
    try:
        with open(sys.argv[1], encoding="utf-8") as source:
            plan = json.load(source)
        errors = check(plan)
        print(summary(plan, errors))
    except (OSError, ValueError, TypeError):
        print("Terraform plan rejected: invalid or unavailable plan data.")
        raise SystemExit(1)
    if errors:
        print("Plan policy: " + "; ".join(sorted(set(errors))), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
