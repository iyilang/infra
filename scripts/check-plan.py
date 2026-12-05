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


TRY_SERVICES = {
    "iyi-try": ('google_cloud_run_v2_service.services["iyi-try"]', 1),
    "iyi-guides": ('google_cloud_run_v2_service.services["iyi-guides"]', 2),
    "iyi-try-runner": ('google_cloud_run_v2_service.try_runner["iyi-try-runner"]', 1),
    "iyi-try-proof": ('google_cloud_run_v2_service.try_proof["iyi-try-proof"]', 1),
}


def unknown_at(mask, *path):
    """Whether a plan mask marks any part of a selected field unknown."""
    if mask is True:
        return True
    if mask is False or mask is None:
        return False
    if isinstance(mask, list):
        if path and isinstance(path[0], int):
            index = path[0]
            return index < len(mask) and unknown_at(mask[index], *path[1:])
        return any(unknown_at(item, *path) for item in mask)
    if isinstance(mask, dict):
        if path:
            if not isinstance(path[0], str):
                return True
            return unknown_at(mask.get(path[0], False), *path[1:])
        return any(unknown_at(item) for item in mask.values())
    return True


def single_block(value):
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
        return value[0]
    return {}


def try_service_errors(resource, change, after):
    """Keep revision routing and the private proof boundary safe at plan time."""
    before = change.get("before")
    address = resource.get("address")
    name = next((name for name, (target, _) in TRY_SERVICES.items() if address == target), None)
    if name is None:
        for candidate in (after, before):
            if isinstance(candidate, dict) and isinstance(candidate.get("name"), str) and candidate["name"] in TRY_SERVICES:
                name = candidate["name"]
                break
    if name is None:
        return []

    errors = []
    unknown = change.get("after_unknown", {})
    if not isinstance(unknown, dict):
        return ["invalid Try service unknown values"]
    expected_address, max_instances = TRY_SERVICES[name]
    account = "iyi-try" if name == "iyi-try-proof" else name
    if (address != expected_address or after.get("name") != name or
            after.get("project") != "iyi-lang" or after.get("location") != "us-central1" or
            any(unknown_at(unknown, field) for field in ("name", "project", "location"))):
        errors.append("unexpected Try service identity")
    if (after.get("ingress") != "INGRESS_TRAFFIC_ALL" or after.get("invoker_iam_disabled") is not False or
            any(unknown_at(unknown, field) for field in ("ingress", "invoker_iam_disabled"))):
        errors.append("Try services must enforce invoker IAM")

    scaling = single_block(after.get("scaling"))
    template = single_block(after.get("template"))
    template_scaling = single_block(template.get("scaling"))
    limits = (
        (scaling.get("min_instance_count"), 0),
        (scaling.get("max_instance_count"), max_instances),
        (template_scaling.get("max_instance_count"), max_instances),
    )
    if (any(type(value) is not int or value != expected for value, expected in limits) or
            unknown_at(unknown, "scaling", "min_instance_count") or
            unknown_at(unknown, "scaling", "max_instance_count") or
            unknown_at(unknown, "template", "scaling", "max_instance_count")):
        errors.append("unexpected Try service or revision instance cap")
    if (template.get("service_account") != f"{account}@iyi-lang.iam.gserviceaccount.com" or
            unknown_at(unknown, "template", "service_account")):
        errors.append("unexpected Try runtime identity")

    if name == "iyi-try-runner":
        if (after.get("custom_audiences") not in (None, []) or
                unknown_at(unknown, "custom_audiences")):
            errors.append("runner custom audiences must be empty before planning")
        concurrency = template.get("max_instance_request_concurrency")
        if (type(concurrency) is not int or concurrency != 1 or
                unknown_at(unknown, "template", "max_instance_request_concurrency")):
            errors.append("runner must have concurrency one")
    if name == "iyi-try-proof" and change.get("actions") == ["create"]:
        container = single_block(template.get("containers"))
        env = container.get("env")
        matches = [i for i, item in enumerate(env) if isinstance(item, dict) and item.get("name") == "RUNNER_URL"] if isinstance(env, list) else []
        if (len(matches) != 1 or env[matches[0]].get("value") != "" or
                unknown_at(unknown, "template", "containers", "env", "name") or
                (matches and unknown_at(unknown, "template", "containers", "env", matches[0], "value"))):
            errors.append("initial proof service must have an empty RUNNER_URL")

    actions = change.get("actions")
    if actions in (["update"], ["no-op"]):
        traffic = before.get("traffic") if isinstance(before, dict) else None
        pinned = (isinstance(traffic, list) and bool(traffic) and all(
            isinstance(target, dict) and target.get("type") == "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION" and
            isinstance(target.get("revision"), str) and bool(target["revision"].strip())
            for target in traffic
        ))
        never_ready_runner = (
            name == "iyi-try-runner" and isinstance(before, dict) and
            "latest_ready_revision" in before and before["latest_ready_revision"] in (None, "") and
            "uri" in before and before["uri"] in (None, "")
        )
        if (not isinstance(traffic, list) or not isinstance(after.get("traffic"), list) or
                json.dumps(traffic, sort_keys=True) != json.dumps(after["traffic"], sort_keys=True) or
                unknown_at(unknown, "traffic") or
                (actions == ["update"] and name != "iyi-try-proof" and not pinned and not never_ready_runner)):
            errors.append("Terraform must not change Try traffic")
    return errors


def try_relationship_errors(changes):
    """Ensure first creation cannot strand a front or prove a different image."""
    errors = []

    def service_change(name):
        address = TRY_SERVICES[name][0]
        matches = [r.get("change") for r in changes if isinstance(r, dict) and
                   r.get("mode") == "managed" and r.get("type") == "google_cloud_run_v2_service" and
                   r.get("address") == address]
        return matches[0] if len(matches) == 1 and isinstance(matches[0], dict) else None

    def image(change):
        after = change.get("after") if isinstance(change, dict) else None
        template = single_block(after.get("template")) if isinstance(after, dict) else {}
        return single_block(template.get("containers")).get("image")

    front = service_change("iyi-try")
    runner = service_change("iyi-try-runner")
    proof = service_change("iyi-try-proof")
    if front is not None:
        after = front.get("after")
        unknown = front.get("after_unknown", {})
        template = single_block(after.get("template")) if isinstance(after, dict) else {}
        env = single_block(template.get("containers")).get("env")
        matches = [i for i, item in enumerate(env) if isinstance(item, dict) and item.get("name") == "RUNNER_URL"] if isinstance(env, list) else []
        runner_url_known = len(matches) == 1 and not unknown_at(
            unknown, "template", "containers", "env", matches[0], "value"
        )
        runner_image = image(runner)
        runner_available = (
            runner is not None and runner.get("actions") in (["create"], ["update"], ["no-op"], ["delete", "create"]) and
            isinstance(runner_image, str) and bool(runner_image.strip()) and
            not unknown_at(runner.get("after_unknown", {}), "template", "containers", "image")
        )
        if (not isinstance(unknown, dict) or len(matches) != 1 or
                unknown_at(unknown, "template", "containers", "env", "name") or
                (runner_url_known and (not isinstance(env[matches[0]].get("value"), str) or
                                       not env[matches[0]]["value"].strip())) or
                (not runner_url_known and not runner_available)):
            errors.append("Try front requires a configured runner")
    if proof is not None:
        proof_address = 'google_cloud_run_v2_service_iam_member.try_proof_service_invoker["iyi-try-proof"]'
        grants = [r for r in changes if isinstance(r, dict) and r.get("mode") == "managed" and
                  r.get("type") == "google_cloud_run_v2_service_iam_member" and r.get("address") == proof_address]
        if len(grants) != 1:
            errors.append("proof service requires the deployer invoker grant")
    if proof is not None and proof.get("actions") == ["create"]:
        proof_image = image(proof)
        front_image = image(front)
        if (not isinstance(proof_image, str) or not proof_image.strip() or proof_image != front_image or
                unknown_at(proof.get("after_unknown", {}), "template", "containers", "image") or
                unknown_at(front.get("after_unknown", {}) if front else True, "template", "containers", "image")):
            errors.append("initial proof image must match the Try image")
    return errors


def check(plan, *, database_provision=None, database_ready=False, recovery_allow_tag=False):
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
            if kind == "google_cloud_run_v2_service":
                errors.extend(try_service_errors(resource, change, after))
        if kind == "google_cloud_run_v2_service_iam_member":
            if recoveries and actions == ["update"]:
                errors.append("IAM updates are forbidden during runner recovery")
            name = after.get("name")
            if isinstance(name, str):
                name = name.removeprefix("projects/iyi-lang/locations/us-central1/services/")
            allowed_invoker = (
                (name == "iyi-try-runner" and
                 after.get("member") == "serviceAccount:iyi-try@iyi-lang.iam.gserviceaccount.com") or
                (name in ("iyi-try", "iyi-guides", "iyi-try-proof") and
                 after.get("member") == "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com")
            )
            proof_address = 'google_cloud_run_v2_service_iam_member.try_proof_service_invoker["iyi-try-proof"]'
            unknown = change.get("after_unknown", {})
            if (after.get("project") != "iyi-lang" or after.get("location") != "us-central1" or
                    not isinstance(unknown, dict) or
                    any(unknown_at(unknown, field) for field in ("name", "project", "location", "role", "member", "condition")) or
                    after.get("role") != "roles/run.invoker" or after.get("condition") not in (None, []) or
                    not allowed_invoker or
                    ((name == "iyi-try-proof") != (resource.get("address") == proof_address))):
                errors.append("unexpected Cloud Run invoker grant")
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
            if after.get("site_id") not in {"iyi-proxy", "iyi-sum", "iyi-probe", "iyi-packs", "iyi-newsletter", "iyi-try", "iyi-guides"}:
                errors.append("unexpected Hosting site")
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
    errors.extend(try_relationship_errors(changes))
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
