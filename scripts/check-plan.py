#!/usr/bin/env python3
"""Check a saved Terraform plan without printing its contents."""
import copy
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

ALLOWED = {
    "google_cloud_run_v2_job",
    "google_cloud_run_v2_service",
    "google_cloud_run_v2_service_iam_member",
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

CUSTOM_DOMAINS = {
    "iyi-guides": "guides.iyi.dev",
    "iyi-proxy": "proxy.iyi.dev",
    "iyi-sum": "sum.iyi.dev",
    "iyi-try": "try.iyi.dev",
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

def is_tainted_runner_replacement(resource):
    """Allow only the never-ready, IAM-protected runner's tainted replacement."""
    if not isinstance(resource, dict) or resource.get("mode") != "managed":
        return False
    if (resource.get("type") != "google_cloud_run_v2_service" or
            resource.get("address") != 'google_cloud_run_v2_service.try_runner["iyi-try-runner"]' or
            resource.get("action_reason") != "replace_because_tainted" or
            resource.get("deposed") is not None or resource.get("previous_address") is not None):
        return False
    change = resource.get("change")
    if not isinstance(change, dict) or change.get("actions") != ["delete", "create"]:
        return False
    before = change.get("before")
    after = change.get("after")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    return (
        before.get("id") == "projects/iyi-lang/locations/us-central1/services/iyi-try-runner" and
        before.get("name") == "iyi-try-runner" and before.get("project") == "iyi-lang" and
        before.get("location") == "us-central1" and before.get("deletion_protection") is False and
        before.get("invoker_iam_disabled") is False and "latest_ready_revision" in before and
        before["latest_ready_revision"] in (None, "") and "uri" in before and before["uri"] in (None, "") and
        after.get("name") == "iyi-try-runner" and after.get("project") == "iyi-lang" and
        after.get("location") == "us-central1"
    )



def recovery_image_changed(resource, allow_unresolved_tag=False):
    """Require a new resolved runner digest on apply; PR plans only have tags."""
    try:
        change = resource["change"]
        before = change["before"]["template"][0]["containers"][0]["image"]
        after = change["after"]["template"][0]["containers"][0]["image"]
    except (KeyError, IndexError, TypeError):
        return False
    image = r"us-central1-docker\.pkg\.dev/iyi-lang/iyi/try-runner"
    digest = image + r"@sha256:[0-9a-f]{64}"
    tag = image + r":[0-9a-f]{12}-[0-9a-f]{12}"
    if not isinstance(before, str) or not re.fullmatch(digest, before) or not isinstance(after, str):
        return False
    if re.fullmatch(digest, after):
        return after != before
    return allow_unresolved_tag and re.fullmatch(tag, after) is not None


def check_docs_service(resource, after, change, public):
    """Reject changes that expose the baked store or weaken its runtime boundary."""
    errors = []
    unknown = change.get("after_unknown", {})
    address = 'google_cloud_run_v2_service.services["iyi-docs"]'
    if (resource.get("address") != address or after.get("name") != "iyi-docs" or
            after.get("project") != "iyi-lang" or after.get("location") != "us-central1" or
            after.get("ingress") != "INGRESS_TRAFFIC_ALL"):
        errors.append("unexpected docs service identity")
    if (not isinstance(unknown, dict) or
            any(unknown.get(field, False) is not False for field in
                ("name", "project", "location", "ingress", "invoker_iam_disabled")) or
            after.get("invoker_iam_disabled") is not public):
        errors.append("docs invoker setting must match the committed public gate")
    try:
        scaling = after["scaling"]
        template = after["template"]
        if (not isinstance(scaling, list) or len(scaling) != 1 or
                scaling[0].get("min_instance_count") != 0 or scaling[0].get("max_instance_count") != 2):
            errors.append("docs must scale from zero to two instances")
        if not isinstance(template, list) or len(template) != 1:
            raise ValueError("invalid template")
        template = template[0]
        if template.get("service_account") != "iyi-docs@iyi-lang.iam.gserviceaccount.com":
            errors.append("docs must use the iyi-docs runtime account")
        if template.get("volumes") not in (None, []):
            errors.append("docs must not mount volumes")
        if template.get("max_instance_request_concurrency") != 20:
            errors.append("docs concurrency must be 20")
        containers = template["containers"]
        if not isinstance(containers, list) or len(containers) != 1:
            raise ValueError("invalid containers")
        container = containers[0]
        if container.get("volume_mounts") not in (None, []):
            errors.append("docs must not mount volumes")
        if container["resources"][0]["limits"].get("memory") != "512Mi":
            errors.append("docs memory must be 512Mi")
        env = container.get("env", [])
        for key, value in (("IYI_WEB_ENV", "production"), ("DOCS_DIR", "/app/docs-store")):
            matches = [item for item in env if item.get("name") == key]
            if len(matches) != 1 or matches[0].get("value") != value or matches[0].get("value_source") not in (None, []):
                errors.append("docs environment must select production and the private store")
        unknown_template = unknown.get("template", [])
        if unknown_template:
            if not isinstance(unknown_template, list) or len(unknown_template) != 1:
                raise ValueError("unknown template")
            unknown_template = unknown_template[0]
            if (unknown_template.get("service_account", False) is not False or
                    unknown_template.get("max_instance_request_concurrency", False) is not False or
                    unknown_template.get("volumes") not in (None, False, [])):
                raise ValueError("unknown template safety field")
            unknown_containers = unknown_template.get("containers", [])
            if unknown_containers:
                if not isinstance(unknown_containers, list) or len(unknown_containers) != 1:
                    raise ValueError("unknown containers")
                unknown_container = unknown_containers[0]
                if unknown_container.get("volume_mounts") not in (None, False, []):
                    raise ValueError("unknown volume mounts")
                unknown_resources = unknown_container.get("resources", [])
                if unknown_resources:
                    if not isinstance(unknown_resources, list) or len(unknown_resources) != 1:
                        raise ValueError("unknown resources")
                    unknown_limits = unknown_resources[0].get("limits", {})
                    if not isinstance(unknown_limits, dict) or unknown_limits.get("memory", False) is not False:
                        raise ValueError("unknown memory limit")
                unknown_env = unknown_container.get("env", [])
                if unknown_env:
                    if not isinstance(unknown_env, list) or any(
                            entry.get("name", False) is not False or entry.get("value", False) is not False
                            for entry in unknown_env):
                        raise ValueError("unknown environment")
        unknown_scaling = unknown.get("scaling", [])
        if unknown_scaling:
            if not isinstance(unknown_scaling, list) or len(unknown_scaling) != 1 or any(
                    unknown_scaling[0].get(field, False) is not False
                    for field in ("min_instance_count", "max_instance_count")):
                raise ValueError("unknown scaling")
    except (KeyError, IndexError, TypeError, AttributeError, ValueError):
        errors.append("invalid or unknown docs service template")
    return errors


def check(plan, *, database_provision=None, database_ready=False, recovery_allow_tag=False, docs_public=None):
    if database_provision is None:
        with (Path(__file__).resolve().parent.parent / "deploy/newsletter.json").open(encoding="utf-8") as source:
            rollout = json.load(source)
        if set(rollout) != {"database_provision", "database_ready"} or any(type(v) is not bool for v in rollout.values()):
            return ["invalid newsletter rollout flags"]
        database_ready = rollout["database_ready"]
        database_provision = rollout["database_provision"]
        if rollout["database_ready"] and not database_provision:
            return ["newsletter ready without provisioning"]
    if docs_public is None:
        try:
            with (Path(__file__).resolve().parent.parent / "deploy/docs.json").open(encoding="utf-8") as source:
                rollout = json.load(source)
            if not isinstance(rollout, dict) or set(rollout) != {"public"} or type(rollout["public"]) is not bool:
                return ["invalid docs rollout flags"]
            docs_public = rollout["public"]
        except (OSError, ValueError):
            return ["invalid docs rollout flags"]
    if type(docs_public) is not bool:
        return ["invalid docs rollout flags"]
    if not isinstance(plan, dict):
        return ["invalid plan"]
    try:
        creation_only = first_plan(plan)
    except ValueError:
        return ["invalid prior state"]
    errors = []
    if docs_public:
        variables = plan.get("variables")
        readiness = variables.get("docs_accounts_ready") if isinstance(variables, dict) else None
        if not isinstance(readiness, dict) or readiness.get("value") is not True:
            errors.append("public docs require bootstrapped accounts")
    if plan.get("errored") is True or plan.get("complete") is False:
        errors.append("plan is incomplete or errored")
    changes = plan.get("resource_changes")
    if not isinstance(changes, list):
        return errors + ["missing resource changes"]
    recoveries = sum(is_tainted_runner_replacement(resource) for resource in changes)
    if recoveries > 1:
        errors.append("multiple runner recoveries are forbidden")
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
        if is_tainted_runner_replacement(resource) and not recovery_image_changed(resource, recovery_allow_tag):
            errors.append("runner recovery requires a different resolved image digest")
        if change.get("importing") is not None:
            errors.append("import is forbidden")
        if actions not in (["create"], ["no-op"], ["update"]) and not is_tainted_runner_replacement(resource):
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
            address = resource.get("address")
            expected_private = (
                "iyi-try" if address == 'google_cloud_run_v2_service.services["iyi-try"]' else
                "iyi-guides" if address == 'google_cloud_run_v2_service.services["iyi-guides"]' else None
            )
            if kind == "google_cloud_run_v2_service" and (
                    expected_private is not None or after.get("name") in ("iyi-try", "iyi-guides")):
                unknown = change.get("after_unknown", {})
                if ((expected_private is not None and after.get("name") != expected_private) or
                        after.get("invoker_iam_disabled") is not False or
                        not isinstance(unknown, dict) or unknown.get("invoker_iam_disabled", False) is not False):
                    errors.append("Try and Guides must require invoker IAM")
            if kind == "google_cloud_run_v2_service" and (
                    address == 'google_cloud_run_v2_service.services["iyi-docs"]' or after.get("name") == "iyi-docs"):
                errors.extend(check_docs_service(resource, after, change, docs_public))
            if kind == "google_cloud_run_v2_service" and after.get("name") == "iyi-try-runner":
                scaling = after.get("scaling")
                template = after.get("template")
                if after.get("invoker_iam_disabled") is not False:
                    errors.append("runner must require invoker IAM")
                if (not isinstance(scaling, list) or len(scaling) != 1 or
                        not isinstance(scaling[0], dict) or scaling[0].get("max_instance_count") != 1):
                    errors.append("runner must have at most one instance")
                if (not isinstance(template, list) or len(template) != 1 or
                        not isinstance(template[0], dict) or template[0].get("max_instance_request_concurrency") != 1):
                    errors.append("runner must have concurrency one")
        if kind == "google_cloud_run_v2_service_iam_member":
            if recoveries and actions == ["update"]:
                errors.append("IAM updates are forbidden during runner recovery")
            name = after.get("name")
            if isinstance(name, str):
                name = name.removeprefix("projects/iyi-lang/locations/us-central1/services/")
            allowed_invoker = (
                (name == "iyi-try-runner" and
                 after.get("member") == "serviceAccount:iyi-try@iyi-lang.iam.gserviceaccount.com") or
                (name in ("iyi-try", "iyi-guides", "iyi-docs") and
                 after.get("member") == "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com")
            )
            unknown = change.get("after_unknown", {})
            if (after.get("project") != "iyi-lang" or after.get("location") != "us-central1" or
                    not isinstance(unknown, dict) or unknown.get("location", False) is not False or
                    after.get("role") != "roles/run.invoker" or not allowed_invoker):
                errors.append("unexpected Cloud Run invoker grant")
            docs_grant_address = 'google_cloud_run_v2_service_iam_member.docs_proof_invoker["iyi-docs"]'
            if resource.get("address") == docs_grant_address or name == "iyi-docs":
                if (resource.get("address") != docs_grant_address or name != "iyi-docs" or
                        not isinstance(unknown, dict) or any(
                            unknown.get(field, False) is not False
                            for field in ("name", "project", "location", "role", "member")
                        )):
                    errors.append("unexpected docs proof invoker grant")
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
            if after.get("site_id") not in {"iyi-proxy", "iyi-sum", "iyi-probe", "iyi-packs", "iyi-newsletter", "iyi-try", "iyi-guides", "iyi-docs"}:
                errors.append("unexpected Hosting site")
            docs_site_address = 'google_firebase_hosting_site.sites["iyi-docs"]'
            if resource.get("address") == docs_site_address or after.get("site_id") == "iyi-docs":
                unknown = change.get("after_unknown", {})
                if (resource.get("address") != docs_site_address or after.get("site_id") != "iyi-docs" or
                        after.get("project") != "iyi-lang" or after.get("deletion_policy") != "PREVENT" or
                        not isinstance(unknown, dict) or any(
                            unknown.get(field, False) is not False
                            for field in ("site_id", "project", "deletion_policy")
                        )):
                    errors.append("unexpected docs Hosting site")
        if kind == "google_firebase_hosting_custom_domain":
            site = after.get("site_id")
            unknown = change.get("after_unknown", {})
            redirect = after.get("redirect_target")
            before = change.get("before")
            persisted_empty = (
                actions in (["no-op"], ["update"]) and isinstance(before, dict) and
                before.get("redirect_target") == "" and redirect == ""
            )
            if (not isinstance(site, str) or site not in CUSTOM_DOMAINS or
                    after.get("custom_domain") != CUSTOM_DOMAINS.get(site) or
                    resource.get("address") != f'google_firebase_hosting_custom_domain.sites["{site}"]' or
                    after.get("project") != "iyi-lang" or after.get("deletion_policy") != "PREVENT" or
                    after.get("wait_dns_verification") is not False or (redirect is not None and not persisted_empty) or
                    not isinstance(unknown, dict) or any(
                        unknown.get(field, False) is not False for field in
                        ("site_id", "custom_domain", "project", "deletion_policy", "wait_dns_verification", "redirect_target")
                    )):
                errors.append("unexpected Hosting custom domain")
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
                         and after.get("region") == "us-central1"
                         and after.get("database_version") == "POSTGRES_16" and after.get("deletion_protection") is True
                         and settings.get("deletion_protection_enabled") is True
                         and settings.get("tier") == "db-f1-micro" and settings.get("edition") == "ENTERPRISE"
                         and settings.get("availability_type") == "ZONAL" and settings.get("disk_size") == 10
                         and settings.get("disk_autoresize_limit") == 10
                         and backups.get("enabled") is True and network.get("ipv4_enabled") is True
                         and backups.get("point_in_time_recovery_enabled") is False
                         and backups.get("backup_retention_settings") == [{"retained_backups": 7, "retention_unit": "COUNT"}]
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


def image_change_kind(kind, change):
    """Classify image-only updates without logging image references or state."""
    if kind not in {"google_cloud_run_v2_service", "google_cloud_run_v2_job"}:
        return None
    before = change.get("before")
    after = change.get("after")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return "unclassified"
    before_root = copy.deepcopy(before)
    after_root = copy.deepcopy(after)
    before = before_root
    after = after_root
    path = ("template", "template", "containers") if kind == "google_cloud_run_v2_job" else ("template", "containers")
    for field in path:
        if not isinstance(before, dict) or not isinstance(after, dict):
            return "unclassified"
        before = before.get(field)
        after = after.get(field)
        if not isinstance(before, list) or not isinstance(after, list) or len(before) != 1 or len(after) != 1:
            return "unclassified"
        before, after = before[0], after[0]
    if not isinstance(before, dict) or not isinstance(after, dict):
        return "unclassified"
    if before.pop("image", None) == after.pop("image", None):
        return "non-image fields"
    return "image reference" if before_root == after_root else "image reference and non-image fields"


def summary(plan, errors):
    counts = Counter()
    targets = {"create": [], "update": [], "recovery": []}
    changes = plan.get("resource_changes", [])
    if isinstance(changes, list):
        for resource in changes:
            if isinstance(resource, dict) and resource.get("mode") == "managed":
                change = resource.get("change")
                actions = change.get("actions") if isinstance(change, dict) else None
                if actions == ["create"]:
                    counts["create"] += 1
                    targets["create"].append(resource)
                elif actions == ["update"]:
                    counts["update"] += 1
                    targets["update"].append(resource)
                elif actions == ["no-op"]:
                    counts["no-op"] += 1
                elif is_tainted_runner_replacement(resource):
                    counts["recovery"] += 1
                    targets["recovery"].append(resource)
                else:
                    counts["other"] += 1
    verdict = "rejected" if errors else "accepted"
    mode = ("initial creation-only" if first_plan(plan) else
            "subsequent with runner recovery" if counts["recovery"] else "subsequent non-destructive")
    message = (
        f"Terraform plan {verdict} ({mode}): {counts['create']} create, "
        f"{counts['update']} update, {counts['no-op']} no-op, "
        f"{counts['recovery']} runner recovery replacement, {counts['other']} other."
    )
    # Emit only known resource types and validated resource names, never plan
    # values. This makes advisory updates reviewable without exposing state.
    for action in ("create", "update", "recovery"):
        labels = []
        for resource in targets[action]:
            kind = resource.get("type")
            if kind not in ALLOWED:
                labels.append("unexpected-resource")
                continue
            after = resource["change"].get("after")
            after = after if isinstance(after, dict) else {}
            name = after.get("site_id" if kind in {"google_firebase_hosting_site", "google_firebase_hosting_custom_domain"} else "name")
            if isinstance(name, str) and re.fullmatch(r"iyi-[a-z0-9-]{1,58}", name):
                detail = image_change_kind(kind, resource["change"]) if action == "update" else None
                labels.append(f"{kind}:{name}" + (f" ({detail})" if detail else ""))
            else:
                labels.append(kind)
        if labels:
            message += f" {action.title()} targets: {', '.join(sorted(labels))}."
    return message


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: check-plan.py PLAN_JSON")
    try:
        with open(sys.argv[1], encoding="utf-8") as source:
            plan = json.load(source)
        errors = check(plan, recovery_allow_tag=os.environ.get("GITHUB_EVENT_NAME") == "pull_request")
        print(summary(plan, errors))
    except (OSError, ValueError, TypeError):
        print("Terraform plan rejected: invalid or unavailable plan data.")
        raise SystemExit(1)
    if errors:
        print("Plan policy: " + "; ".join(sorted(set(errors))), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
