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
    "google_cloud_scheduler_job",
    "google_cloud_run_v2_service",
    "google_cloud_run_v2_service_iam_member",
    "google_firebase_hosting_custom_domain",
    "google_firebase_hosting_site",
    "google_logging_project_exclusion",
    "google_monitoring_alert_policy",
    "google_monitoring_notification_channel",
    "google_monitoring_uptime_check_config",
    "google_project_service",
    "google_sql_database",
    "google_sql_database_instance",
}
SERVICES = {
    "run.googleapis.com",
    "sqladmin.googleapis.com",
    "cloudscheduler.googleapis.com",
}

CUSTOM_DOMAINS = {
    "iyi-docs": "docs.iyi.dev",
    "iyi-guides": "guides.iyi.dev",
    "iyi-newsletter": "newsletter.iyi.dev",
    "iyi-packs": "packs.iyi.dev",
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

# Incident recovery only: remove after the failed Docs builder is forgotten
# and the service has been re-imported for a healthy pipeline rollout.
def is_failed_docs_builder_forget(resource, plan, rollout):
    old_builders = {
        "google_cloud_run_v2_service.docs_builder[0]": "iyi-docs-builder",
        "google_cloud_run_v2_service.docs_builder_staged[0]": "iyi-docs-builder-b",
        "google_cloud_run_v2_service.docs_worker[0]": "iyi-docs-worker",
    }
    if (not isinstance(resource, dict) or resource.get("mode") != "managed" or
            resource.get("type") != "google_cloud_run_v2_service" or
            resource.get("address") not in old_builders or
            resource.get("action_reason") != "delete_because_no_resource_config" or
            resource.get("deposed") is not None or resource.get("previous_address") is not None or
            not isinstance(rollout, dict) or set(rollout) != {"public", "pipeline", "on_demand"} or
            rollout.get("public") is not True or
            rollout.get("on_demand") is not False):
        return False
    name = old_builders[resource["address"]]
    pipeline_readiness = plan.get("variables", {}).get("docs_pipeline_ready") if isinstance(plan, dict) and isinstance(plan.get("variables"), dict) else None
    if not isinstance(pipeline_readiness, dict) or set(pipeline_readiness) != {"value"}:
        return False
    ready = pipeline_readiness["value"]
    off = rollout.get("pipeline") == "off" and (ready is False or ready == "false")
    dark = (resource["address"] in ("google_cloud_run_v2_service.docs_builder_staged[0]",
                                    "google_cloud_run_v2_service.docs_worker[0]") and
            rollout.get("pipeline") == "dark" and (ready is True or ready == "true"))
    if not (off or dark):
        return False
    change = resource.get("change")
    if (not isinstance(change, dict) or change.get("actions") != ["forget"] or
            change.get("after", object()) is not None or change.get("importing") is not None):
        return False
    before = change.get("before")
    if not isinstance(before, dict):
        return False
    return (
        before.get("id") == "projects/iyi-lang/locations/us-central1/services/" + name and
        before.get("name") == name and before.get("project") == "iyi-lang" and
        before.get("location") == "us-central1" and before.get("deletion_protection") is False and
        before.get("invoker_iam_disabled") is False and
        "latest_ready_revision" in before and before["latest_ready_revision"] in (None, "") and
        "uri" in before and before["uri"] in (None, "") and
        single_block(before.get("template")).get("service_account") ==
        ("iyi-docs-worker@iyi-lang.iam.gserviceaccount.com" if name == "iyi-docs-worker"
         else "iyi-docs-builder@iyi-lang.iam.gserviceaccount.com")
    )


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
PROOF_INVOKER = 'google_cloud_run_v2_service_iam_member.try_proof_service_invoker["iyi-try-proof"]'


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


def valid_traffic(traffic):
    if not isinstance(traffic, list):
        return False
    for target in traffic:
        if not isinstance(target, dict) or target.get("type") not in (
                "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION"):
            return False
        percent = target.get("percent")
        if percent is not None and (type(percent) is not int or not 0 <= percent <= 100):
            return False
        revision = target.get("revision")
        if revision is not None and not isinstance(revision, str):
            return False
        if target["type"] == "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION" and (
                not isinstance(revision, str) or not revision.strip()):
            return False
        if target.get("tag") is not None and not isinstance(target["tag"], str):
            return False
    return True


def known_traffic_mask(mask, traffic):
    if mask is False or mask is None:
        return True
    if not isinstance(mask, list) or (mask and len(mask) != len(traffic)):
        return False
    fields = {"type", "percent", "revision", "tag"}
    for target in mask:
        if target is False or target is None:
            continue
        if (not isinstance(target, dict) or
                any(field not in fields or value is not False for field, value in target.items())):
            return False
    return True


def latest_docs_traffic(traffic):
    """Only the untagged latest revision may serve Docs."""
    if not isinstance(traffic, list) or len(traffic) != 1 or not isinstance(traffic[0], dict):
        return False
    target = traffic[0]
    return (target.get("type") == "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST" and
            type(target.get("percent")) is int and target["percent"] == 100 and
            target.get("revision") in (None, "") and target.get("tag") in (None, ""))


def public_probe_epoch_errors(resource, change, after, allow_image_reference=False):
    address = 'google_cloud_run_v2_service.services["iyi-probe-public"]'
    if resource.get("address") != address and after.get("name") != "iyi-probe-public":
        return []
    if change.get("actions") not in (["update"], ["no-op"]):
        return []
    if resource.get("address") != address or after.get("name") != "iyi-probe-public":
        return ["invalid public probe identity"]
    before = change.get("before")
    if not isinstance(before, dict):
        return ["public probe update lacks prior state"]

    def normalized_template(value):
        template = copy.deepcopy(value.get("template"))
        block = single_block(template)
        containers = block.get("containers")
        container = single_block(containers)
        env = container.get("env", [])
        if not block or not container or not isinstance(env, list):
            return None, None, None
        indices = [i for i, item in enumerate(env) if isinstance(item, dict) and item.get("name") == "IYI_PROBE_EPOCH"]
        if len(indices) > 1:
            return None, None, None
        epoch = env[indices[0]].get("value") if indices else None
        if indices and (not isinstance(epoch, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", epoch, re.ASCII) or
                        env[indices[0]].get("value_source") not in (None, [])):
            return None, None, None
        container["env"] = [item for item in env if not isinstance(item, dict) or item.get("name") != "IYI_PROBE_EPOCH"]
        if allow_image_reference:
            container.pop("image", None)
        return epoch, template, indices[0] if indices else None

    old_epoch, old_template, _ = normalized_template(before)
    new_epoch, new_template, index = normalized_template(after)
    if old_template is None or new_template is None:
        return ["invalid public probe template"]
    unknown = change.get("after_unknown", {})
    if not isinstance(unknown, dict) or unknown_at(unknown, "template", 0, "containers", 0, "env"):
        return ["invalid or unknown public probe environment"]
    if old_epoch == new_epoch:
        return []
    errors = []
    traffic, after_traffic = before.get("traffic"), after.get("traffic")
    if (not valid_traffic(traffic) or not valid_traffic(after_traffic) or len(traffic) != 1 or
            traffic[0].get("percent") != 100 or traffic[0].get("tag") or traffic != after_traffic or
            not known_traffic_mask(unknown.get("traffic", False), after_traffic)):
        errors.append("public probe epoch change must preserve known untagged traffic at 100 percent")
    computed = {"conditions", "create_time", "creator", "delete_time", "effective_annotations",
                "effective_labels", "etag", "expire_time", "generation", "last_modifier",
                "latest_created_revision", "latest_ready_revision", "observed_generation",
                "reconciling", "terminal_condition", "terraform_labels", "traffic_statuses",
                "uid", "update_time", "uri", "urls"}
    config_fields = (set(before) | set(after) | set(unknown)) - computed - {"template", "traffic", "scaling"}
    if (any(before.get(field) != after.get(field) or unknown_at(unknown, field) for field in config_fields) or
            before.get("scaling") != after.get("scaling") or
            any(unknown_at(unknown, "scaling", 0, field) for field in
                ("min_instance_count", "max_instance_count", "scaling_mode"))):
        errors.append("public probe epoch change must not alter other service configuration")
    if (not new_epoch or index is None or
            unknown_at(unknown, "template", 0, "containers", 0, "env") or
            old_template != new_template):
        errors.append("public probe template change must only update its epoch")
    return errors


def try_service_errors(resource, change, after, traffic_mode):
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
    actions = change.get("actions")
    if actions == ["create"] and before is not None:
        errors.append("Try service create must not have a prior resource")
    if name == "iyi-try-proof" and actions == ["create"]:
        container = single_block(template.get("containers"))
        env = container.get("env")
        matches = [i for i, item in enumerate(env) if isinstance(item, dict) and item.get("name") == "RUNNER_URL"] if isinstance(env, list) else []
        if (len(matches) != 1 or env[matches[0]].get("value") != "" or
                env[matches[0]].get("value_source") not in (None, []) or
                unknown_at(unknown, "template", "containers", "env", "name") or
                (matches and any(unknown_at(unknown, "template", "containers", "env", matches[0], field)
                                 for field in ("value", "value_source")))):
            errors.append("initial proof service must have a literal empty RUNNER_URL")

    if name != "iyi-try-proof" and actions in (["update"], ["no-op"]):
        traffic = before.get("traffic") if isinstance(before, dict) else None
        after_traffic = after.get("traffic")
        if (not valid_traffic(traffic) or not valid_traffic(after_traffic) or
                not known_traffic_mask(unknown.get("traffic", False), after_traffic) or
                json.dumps(traffic, sort_keys=True) != json.dumps(after_traffic, sort_keys=True)):
            errors.append("Terraform must not change Try traffic")
        if traffic_mode == "pinned":
            target = traffic[0] if isinstance(traffic, list) and len(traffic) == 1 else None
            if (not isinstance(target, dict) or
                    target.get("type") != "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION" or
                    not isinstance(target.get("revision"), str) or not target["revision"].strip() or
                    type(target.get("percent")) is not int or target["percent"] != 100 or
                    target.get("tag") not in (None, "")):
                errors.append("Try traffic must be pinned to one untagged revision at 100 percent")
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
        grants = [r for r in changes if isinstance(r, dict) and r.get("mode") == "managed" and
                  r.get("type") == "google_cloud_run_v2_service_iam_member" and r.get("address") == PROOF_INVOKER]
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


def check_docs_service(resource, after, change, public, approved_image, pipeline="off", on_demand=False):
    """Reject unsafe Docs runtime and store settings."""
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
    before = change.get("before")
    traffic = after.get("traffic")
    if (not latest_docs_traffic(traffic) or
            not isinstance(unknown, dict) or not known_traffic_mask(unknown.get("traffic", False), traffic) or
            (before is not None and (not isinstance(before, dict) or not latest_docs_traffic(before.get("traffic")))) or
            (before is None and change.get("actions") != ["create"])):
        errors.append("docs traffic must be known and route 100 percent to the untagged latest revision")
    try:
        scaling = after["scaling"]
        template = after["template"]
        if (not isinstance(scaling, list) or len(scaling) != 1 or
                type(scaling[0].get("min_instance_count")) is not int or
                type(scaling[0].get("max_instance_count")) is not int or
                scaling[0]["min_instance_count"] != 0 or scaling[0]["max_instance_count"] != 2):
            errors.append("docs must scale from zero to two instances")
        if not isinstance(template, list) or len(template) != 1:
            raise ValueError("invalid template")
        template = template[0]
        if template.get("service_account") != "iyi-docs@iyi-lang.iam.gserviceaccount.com":
            errors.append("docs must use the iyi-docs runtime account")
        mounted = pipeline == "on"
        volumes = template.get("volumes")
        if mounted:
            if not isinstance(volumes, list) or len(volumes) != (2 if on_demand else 1):
                raise ValueError("unexpected docs volumes")
            by_name = {entry.get("name"): entry for entry in volumes}
            if len(by_name) != len(volumes) or set(by_name) != ({"docs-store", "cloudsql"} if on_demand else {"docs-store"}):
                raise ValueError("unexpected docs volume names")
            if on_demand:
                sql_volume = by_name["cloudsql"]
                sql = single_block(sql_volume.get("cloud_sql_instance"))
                if (sql.get("instances") != ["iyi-lang:us-central1:iyi-newsletter"] or
                        any(sql_volume.get(kind) not in (None, []) for kind in ("gcs", "empty_dir", "secret", "nfs"))):
                    errors.append("docs Cloud SQL mount must target the shared instance")
            volume = by_name["docs-store"]
            gcs = single_block(volume.get("gcs"))
            if (template.get("execution_environment") != "EXECUTION_ENVIRONMENT_GEN2" or
                    volume.get("name") != "docs-store" or
                    gcs.get("bucket") != "iyi-iyi-lang-docs-objects" or
                    gcs.get("read_only") is not True or
                    gcs.get("mount_options") != ["metadata-cache-ttl-secs=10"] or
                    any(volume.get(kind) not in (None, []) for kind in ("cloud_sql_instance", "empty_dir", "secret", "nfs"))):
                errors.append("docs store volume must be the read-only bucket on gen2")
        elif volumes not in (None, []):
            errors.append("docs must not mount volumes")
        if template.get("max_instance_request_concurrency") != 20:
            errors.append("docs concurrency must be 20")
        if template.get("timeout") != "60s":
            errors.append("docs timeout must be 60 seconds")
        containers = template["containers"]
        if not isinstance(containers, list) or len(containers) != 1:
            raise ValueError("invalid containers")
        container = containers[0]
        if mounted:
            mounts = container.get("volume_mounts")
            if not isinstance(mounts, list) or len(mounts) != (2 if on_demand else 1):
                raise ValueError("unexpected docs mounts")
            mount_map = {entry.get("name"): entry.get("mount_path") for entry in mounts}
            expected_mounts = {"docs-store": "/docs-store"}
            if on_demand:
                expected_mounts["cloudsql"] = "/cloudsql"
            probe = single_block(container.get("startup_probe"))
            http = single_block(probe.get("http_get"))
            if (mount_map != expected_mounts or
                    http.get("path") != "/health" or http.get("port") != 8080):
                errors.append("docs store mount and startup health probe are required")
        elif container.get("volume_mounts") not in (None, []):
            errors.append("docs must not mount volumes")
        if (container.get("command") not in (None, []) or container.get("args") not in (None, []) or
                container.get("working_dir") not in (None, "")):
            errors.append("docs must use the image entrypoint")
        if public and (not isinstance(approved_image, str) or not approved_image.strip() or
                       container.get("image") != approved_image):
            errors.append("docs image must match the approved resolved image")
        resources = container["resources"]
        if (not isinstance(resources, list) or len(resources) != 1 or
                resources[0].get("limits") != {"cpu": "1", "memory": "1Gi" if mounted else "512Mi"} or
                resources[0].get("cpu_idle") is not True):
            errors.append("docs runtime must use one CPU and 512Mi")
        env = container.get("env", [])
        expected_env = {("IYI_WEB_ENV", "production"), ("DOCS_DIR", "/docs-store" if mounted else "/app/docs-store"),
                        ("DOCS_CANONICAL_ORIGIN", "https://docs.iyi.dev")}
        if not isinstance(env, list) or any(not isinstance(entry, dict) for entry in env):
            raise ValueError("invalid docs environment")
        literals = [entry for entry in env if entry.get("name") != "DATABASE_URL"]
        secret = [entry for entry in env if entry.get("name") == "DATABASE_URL"]
        if (len(literals) != len(expected_env) or
                any(entry.get("value_source") not in (None, []) for entry in literals) or
                {(entry.get("name"), entry.get("value")) for entry in literals} != expected_env or
                len(secret) != (1 if on_demand else 0)):
            errors.append("docs environment must contain only the expected runtime values")
        if on_demand:
            ref = single_block(single_block(secret[0].get("value_source")).get("secret_key_ref"))
            if (ref.get("secret") != "iyi-docs-database-url" or ref.get("version") != "latest" or
                    secret[0].get("value") not in (None, "")):
                errors.append("docs web credential must use the expected secret")
        unknown_template = unknown.get("template", [])
        if unknown_template:
            if not isinstance(unknown_template, list) or len(unknown_template) != 1:
                raise ValueError("unknown template")
            unknown_template = unknown_template[0]
            if (any(unknown_template.get(field, False) is not False
                    for field in ("service_account", "max_instance_request_concurrency", "timeout", "execution_environment")) or
                    unknown_template.get("volumes") not in (None, False, [])):
                raise ValueError("unknown template safety field")
            unknown_containers = unknown_template.get("containers", [])
            if unknown_containers:
                if not isinstance(unknown_containers, list) or len(unknown_containers) != 1:
                    raise ValueError("unknown containers")
                unknown_container = unknown_containers[0]
                if (unknown_container.get("image", False) is not False or
                        any(unknown_container.get(field) not in (None, False, [])
                            for field in ("volume_mounts", "command", "args", "startup_probe")) or
                        unknown_container.get("working_dir", False) is not False):
                    raise ValueError("unknown container safety field")
                unknown_resources = unknown_container.get("resources", [])
                if unknown_resources:
                    if not isinstance(unknown_resources, list) or len(unknown_resources) != 1:
                        raise ValueError("unknown resources")
                    unknown_limits = unknown_resources[0].get("limits", {})
                    if (not isinstance(unknown_limits, dict) or
                            any(unknown_limits.get(field, False) is not False for field in ("cpu", "memory")) or
                            unknown_resources[0].get("cpu_idle", False) is not False):
                        raise ValueError("unknown runtime limit")
                unknown_env = unknown_container.get("env", [])
                if unknown_env:
                    if not isinstance(unknown_env, list) or any(
                            not isinstance(entry, dict) or
                            entry.get("name", False) is not False or
                            entry.get("value", False) is not False or
                            entry.get("value_source") not in (None, False, [])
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


def docs_resource_errors(plan, changes, approved_image):
    """Require each selected Docs resource once in changes and planned state."""
    required = {
        'google_cloud_run_v2_service.services["iyi-docs"]': ("google_cloud_run_v2_service", "name", "iyi-docs"),
        'google_cloud_run_v2_service_iam_member.docs_proof_invoker["iyi-docs"]':
            ("google_cloud_run_v2_service_iam_member", "name", "iyi-docs"),
        'google_firebase_hosting_site.sites["iyi-docs"]': ("google_firebase_hosting_site", "site_id", "iyi-docs"),
    }
    try:
        with (Path(__file__).resolve().parent.parent / "deploy/custom-domains.json").open(encoding="utf-8") as source:
            selection = json.load(source)
        if (not isinstance(selection, dict) or set(selection) != {"sites"} or
                not isinstance(selection["sites"], list) or
                any(not isinstance(site, str) for site in selection["sites"]) or
                len(selection["sites"]) != len(set(selection["sites"]))):
            raise ValueError("invalid domain selection")
        if "iyi-docs" in selection["sites"]:
            required['google_firebase_hosting_custom_domain.sites["iyi-docs"]'] = (
                "google_firebase_hosting_custom_domain", "custom_domain", "docs.iyi.dev")
        planned = plan["planned_values"]["root_module"]["resources"]
        if not isinstance(planned, list):
            raise ValueError("missing planned resources")
        for address, (kind, field, value) in required.items():
            matching_changes = [r for r in changes if isinstance(r, dict) and r.get("address") == address]
            matching_planned = [r for r in planned if isinstance(r, dict) and r.get("address") == address]
            if len(matching_changes) != 1 or len(matching_planned) != 1:
                raise ValueError("missing or duplicate resource")
            item = matching_planned[0]
            values = item["values"]
            actual = values.get(field)
            if field == "name" and isinstance(actual, str):
                actual = actual.split("/")[-1]
            if item.get("mode") != "managed" or item.get("type") != kind or actual != value:
                raise ValueError("unexpected planned resource")
            if address.startswith("google_cloud_run_v2_service.services"):
                image = values["template"][0]["containers"][0]["image"]
                if not isinstance(approved_image, str) or not approved_image.strip() or image != approved_image:
                    raise ValueError("unexpected planned image")
                if not latest_docs_traffic(values.get("traffic")):
                    raise ValueError("unexpected planned Docs traffic")
    except (OSError, KeyError, IndexError, TypeError, AttributeError, ValueError):
        return ["public docs require the complete unique planned resource set"]
    return []


PACKS_SECRETS = {"iyi-packs-writer-database-url", "iyi-packs-reader-database-url", "iyi-packs-github-token"}


def contains_packs_secret(value):
    if isinstance(value, str):
        return any(secret in value for secret in PACKS_SECRETS)
    if isinstance(value, dict):
        return any(contains_packs_secret(v) for v in value.values())
    if isinstance(value, list):
        return any(contains_packs_secret(v) for v in value)
    return False


def packs_run_errors(resource, change, after, flags, approved_image, catalog_config):
    errors = []
    address, name = resource.get("address"), after.get("name")
    is_job = resource.get("type") == "google_cloud_run_v2_job"
    job = name == "iyi-packs-catalog" or address == 'google_cloud_run_v2_job.jobs["iyi-packs-catalog"]'
    site = name == "iyi-packs" or address == 'google_cloud_run_v2_service.services["iyi-packs"]'
    if not job and not site:
        if contains_packs_secret(after):
            return ["packs secret used outside its intended runtime"]
        try:
            template = after["template"][0]
            mask = (change.get("after_unknown") or {}).get("template") or [{}]
            if is_job:
                template = template["template"][0]
                mask = (mask[0].get("template") or [{}])
            identity = template.get("service_account")
            if (not isinstance(identity, str) or not identity or
                    identity == "iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com" or
                    mask[0].get("service_account") not in (None, False)):
                return ["unexpected or unknown Cloud Run identity"]
        except (KeyError, IndexError, TypeError, AttributeError):
            return ["unexpected or unknown Cloud Run identity"]
        return []
    try:
        if job:
            if (not is_job or name != "iyi-packs-catalog" or address != 'google_cloud_run_v2_job.jobs["iyi-packs-catalog"]' or
                    not flags["database_provision"] or after.get("project") != "iyi-lang" or
                    after.get("location") != "us-central1"):
                raise ValueError("job identity")
            outer = after["template"][0]
            template = outer["template"][0]
            limits = {
                "task count": type(outer.get("task_count")) is int and outer["task_count"] == 1,
                "parallelism": type(outer.get("parallelism")) is int and outer["parallelism"] == 1,
                "delay": outer.get("delay_execution") is False or outer.get("delay_execution") in (None, ""),
                "timeout": template.get("timeout") == "1800s",
                "retries": type(template.get("max_retries")) is int and template["max_retries"] == 1,
                "execution token": all(after.get(field) in (None, "") for field in ("run_execution_token", "start_execution_token")),
            }
            failed = [key for key, value in limits.items() if not value]
            if failed:
                raise ValueError("job execution limits: " + ", ".join(failed))
            unknown = change.get("after_unknown") or {}
            if (not isinstance(unknown, dict) or any(unknown_at(unknown, field)
                    for field in ("run_execution_token", "start_execution_token")) or
                    any(unknown_at(unknown, "template", 0, field) for field in ("task_count", "parallelism", "delay_execution")) or
                    any(unknown_at(unknown, "template", 0, "template", 0, field)
                        for field in ("timeout", "max_retries"))):
                raise ValueError("unknown job execution limits")
            if template.get("service_account") != "iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com":
                raise ValueError("job service account")
            expected = {"DATABASE_URL": "iyi-packs-writer-database-url", "GITHUB_TOKEN": "iyi-packs-github-token"}
            attached = True
        else:
            if is_job or name != "iyi-packs" or address != 'google_cloud_run_v2_service.services["iyi-packs"]':
                raise ValueError("service identity")
            template = after["template"][0]
            expected = {"DATABASE_URL": "iyi-packs-reader-database-url"}
            attached = flags["database_ready"]
            if attached and template.get("service_account") != "iyi-packs@iyi-lang.iam.gserviceaccount.com":
                raise ValueError("reader service account")
        containers = template["containers"]
        if not isinstance(containers, list) or len(containers) != 1:
            raise ValueError("container count")
        container = containers[0]
        env = container.get("env") or []
        if job:
            if (not isinstance(approved_image, str) or not approved_image or container.get("image") != approved_image or
                    container.get("command") not in (None, []) or container.get("args") not in (None, [])):
                raise ValueError("job image or command")
            expected_plain = {
                "PACKS_REQUIRE_TOKEN": "1",
                "PACKS_MIN_MODULES": str(catalog_config["min_modules"]),
                "PACKS_REQUIRED_MODULES": ",".join(catalog_config["required_modules"]),
                "PACKS_REQUIRED_READMES": ",".join(catalog_config["required_readmes"]),
            }
            if len(env) != len(expected) + len(expected_plain):
                raise ValueError("job environment count")
            for key, value in expected_plain.items():
                matches = [entry for entry in env if entry.get("name") == key]
                if len(matches) != 1 or matches[0].get("value") != value or matches[0].get("value_source") not in (None, []):
                    raise ValueError("job environment values")
        entries = [item for item in env if item.get("name") in expected or contains_packs_secret(item)]
        # Scrub only the admitted environment entries, then inspect the entire
        # resource so a secret cannot be smuggled into another field.
        remainder = copy.deepcopy(after)
        remainder_template = remainder["template"][0]["template"][0] if job else remainder["template"][0]
        remainder_template["containers"][0]["env"] = [item for item in env if item not in entries]
        if contains_packs_secret(remainder):
            raise ValueError("unexpected secret reference")
        if attached:
            if len(entries) != len(expected):
                raise ValueError("secret entry count")
            for key, secret in expected.items():
                matches = [e for e in entries if e.get("name") == key]
                if len(matches) != 1 or matches[0].get("value") not in (None, ""):
                    raise ValueError("secret entry value")
                sources = matches[0]["value_source"]
                if len(sources) != 1 or set(sources[0]) != {"secret_key_ref"} or len(sources[0]["secret_key_ref"]) != 1:
                    raise ValueError("secret source shape")
                ref = sources[0]["secret_key_ref"][0]
                if ref.get("secret") != secret or ref.get("version") != "latest":
                    raise ValueError("secret reference")
            volumes = template.get("volumes") or []
            mounts = container.get("volume_mounts") or []
            if len(volumes) != 1 or volumes[0].get("name") != "cloudsql" or volumes[0]["cloud_sql_instance"][0]["instances"] != ["iyi-lang:us-central1:iyi-newsletter"]:
                raise ValueError("Cloud SQL volume")
            if len(mounts) != 1 or mounts[0].get("name") != "cloudsql" or mounts[0].get("mount_path") != "/cloudsql":
                raise ValueError("Cloud SQL mount")
        elif entries or template.get("volumes") or container.get("volume_mounts"):
            raise ValueError("disabled reader wiring")
        # The selected safety fields must be known at plan time.
        unknown = change.get("after_unknown") or {}
        if not isinstance(unknown, dict):
            raise ValueError()
        mask = unknown.get("template")
        if mask not in (None, False, []):
            if not isinstance(mask, list) or len(mask) != 1 or not isinstance(mask[0], dict):
                raise ValueError()
            masked_template = mask[0]
            if job:
                nested = masked_template.get("template")
                if nested not in (None, False, []):
                    if not isinstance(nested, list) or len(nested) != 1 or not isinstance(nested[0], dict):
                        raise ValueError()
                    masked_template = nested[0]
                else:
                    masked_template = {}
            if unknown_at(masked_template, "service_account") or unknown_at(masked_template, "volumes"):
                raise ValueError("unknown service account or volume")
            masked_containers = masked_template.get("containers")
            if masked_containers not in (None, False, []):
                if not isinstance(masked_containers, list) or len(masked_containers) != 1 or not isinstance(masked_containers[0], dict):
                    raise ValueError()
                masked = masked_containers[0]
                if (unknown_at(masked, "volume_mounts") or
                        (job and any(unknown_at(masked, field) for field in ("image", "args", "command")))):
                    raise ValueError("unknown mounts or job command")
                masked_env = masked.get("env")
                if masked_env not in (None, False, []):
                    if not isinstance(masked_env, list) or len(masked_env) != len(env):
                        raise ValueError("unknown environment shape")
                    for entry, mask_entry in zip(env, masked_env):
                        if (not isinstance(mask_entry, dict) or
                                mask_entry.get("name") not in (None, False) or
                                unknown_at(mask_entry, "value_source") or
                                ((job or entry.get("name") in expected) and mask_entry.get("value") not in (None, False))):
                            raise ValueError("unknown environment value or source")
    except ValueError as exc:
        errors.append(f"invalid packs runtime or secret wiring: {'job' if job else 'service'}: {exc}")
    except (KeyError, IndexError, TypeError, AttributeError):
        errors.append(f"invalid packs runtime or secret wiring: {'job' if job else 'service'}: malformed template")
    return errors


def packs_scheduler_errors(resource, change, after, flags):
    try:
        target = after["http_target"][0]
        oauth = target["oauth_token"][0]
        unknown = change.get("after_unknown") or {}
        if not isinstance(unknown, dict):
            raise ValueError()
        checks = {
            "provision flag": flags["database_provision"],
            "address": resource.get("address") == "google_cloud_scheduler_job.packs_catalog[0]",
            "project": after.get("project") == "iyi-lang",
            "region": after.get("region") == "us-central1",
            "name": after.get("name") == "iyi-packs-catalog",
            "time zone": after.get("time_zone") == "Etc/UTC",
            "pause flag": type(after.get("paused")) is bool and after["paused"] is flags["catalog_paused"],
            "schedule": after.get("schedule") == "17 */6 * * *",
            # The Google provider suppresses 180s against an empty value. For an
            # HTTP target, Cloud Scheduler's omitted deadline is exactly 180s.
            "deadline": after.get("attempt_deadline") in (None, "", "180s"),
            "retry count": len(after.get("retry_config", [])) == 1 and type(after["retry_config"][0].get("retry_count")) is int and after["retry_config"][0]["retry_count"] == 1,
            "URI": target.get("uri") == "https://run.googleapis.com/v2/projects/iyi-lang/locations/us-central1/jobs/iyi-packs-catalog:run",
            "method": target.get("http_method") == "POST",
            "OIDC": target.get("oidc_token") in (None, []),
            "body": target.get("body") in (None, ""),
            "headers": target.get("headers") in (None, {}),
            "OAuth account": oauth.get("service_account_email") == "iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com",
            "OAuth scope": oauth.get("scope") == "https://www.googleapis.com/auth/cloud-platform",
            "unknown fields": all(not unknown_at(unknown, k) for k in
                ("project", "region", "name", "schedule", "time_zone", "paused", "attempt_deadline")),
            "unknown target fields": all(not unknown_at(unknown, "http_target", 0, k) for k in
                ("uri", "http_method", "oidc_token", "oauth_token", "body")),
            "unknown retry count": not unknown_at(unknown, "retry_config", 0, "retry_count"),
        }
        return ["invalid packs scheduler: " + name for name, valid in checks.items() if not valid]
    except (KeyError, IndexError, TypeError, AttributeError, ValueError):
        return ["invalid packs scheduler: malformed fields"]


UPTIME_FILTER = 'metric.type = "monitoring.googleapis.com/uptime_check/check_passed" AND resource.type = "uptime_url" AND metric.labels.check_id = "{}"'
JOB_FAILURE_FILTER = 'metric.type = "run.googleapis.com/job/completed_execution_count" AND resource.type = "cloud_run_job" AND resource.labels.job_name = "iyi-packs-catalog" AND metric.labels.result = "failed"'
MONITORING_ADDRESSES = {
    "google_monitoring_notification_channel.packs": "google_monitoring_notification_channel",
    "google_monitoring_uptime_check_config.packs": "google_monitoring_uptime_check_config",
    "google_monitoring_alert_policy.packs": "google_monitoring_alert_policy",
}


def monitoring_reference(plan, path, resource, attribute):
    """Accept a computed ID only when the saved configuration references its owner."""
    try:
        resources = plan["configuration"]["root_module"]["resources"]
        matching = [item for item in resources if item.get("address") == "google_monitoring_alert_policy.packs"]
        if len(matching) != 1:
            return False
        expression = matching[0]["expressions"]
        for key in path:
            expression = expression[key]
        return set(expression["references"]) == {resource, resource + "." + attribute}
    except (KeyError, IndexError, TypeError, AttributeError):
        return False


def monitoring_after(changes, address):
    matching = [r for r in changes if isinstance(r, dict) and r.get("address") == address and r.get("mode") == "managed"]
    if len(matching) != 1:
        return {}
    return matching[0].get("change", {}).get("after") or {}


def packs_monitoring_errors(resource, change, after, plan, changes):
    kind = resource.get("type")
    address = resource.get("address")
    unknown = change.get("after_unknown") or {}
    try:
        if MONITORING_ADDRESSES.get(address) != kind or after.get("project") != "iyi-lang" or not isinstance(unknown, dict):
            raise ValueError("identity")
        if unknown_at(unknown, "project"):
            raise ValueError("unknown project")
        if kind == "google_monitoring_notification_channel":
            if (after.get("type") != "email" or after.get("display_name") != "Packs catalog alerts" or
                    after.get("enabled") is not True or after.get("labels") != {"email_address": "jason@waldrip.net"} or
                    after.get("sensitive_labels") not in (None, []) or
                    any(unknown_at(unknown, k) for k in ("type", "display_name", "enabled", "labels", "sensitive_labels"))):
                raise ValueError("email channel")
        elif kind == "google_monitoring_uptime_check_config":
            monitored = after["monitored_resource"]
            http = after["http_check"]
            if (after.get("display_name") != "Packs catalog health" or after.get("timeout") != "10s" or
                    after.get("period") != "900s" or len(monitored) != 1 or
                    monitored[0].get("type") != "uptime_url" or
                    monitored[0].get("labels") != {"project_id": "iyi-lang", "host": "packs.iyi.dev"} or
                    len(http) != 1):
                raise ValueError("uptime identity")
            http = http[0]
            codes = http.get("accepted_response_status_codes")
            if (http.get("path") != "/health/catalog" or http.get("port") != 443 or
                    http.get("request_method") != "GET" or http.get("use_ssl") is not True or http.get("validate_ssl") is not True or
                    not isinstance(codes, list) or len(codes) != 1 or codes[0].get("status_value") != 200 or
                    codes[0].get("status_class") not in (None, "") or
                    http.get("body") not in (None, "") or http.get("auth_info") not in (None, []) or
                    http.get("headers") not in (None, {}) or http.get("content_type") not in (None, "") or
                    http.get("custom_content_type") not in (None, "") or http.get("ping_config") not in (None, []) or
                    http.get("mask_headers") not in (None, False) or
                    http.get("service_agent_authentication") not in (None, []) or
                    after.get("content_matchers") not in (None, []) or after.get("resource_group") not in (None, []) or
                    after.get("synthetic_monitor") not in (None, []) or after.get("tcp_check") not in (None, [])):
                raise ValueError("uptime target")
            if (any(unknown_at(unknown, k) for k in ("display_name", "timeout", "period", "monitored_resource",
                    "content_matchers", "resource_group", "synthetic_monitor", "tcp_check")) or
                    any(unknown_at(unknown, "http_check", 0, k) for k in
                         ("path", "port", "request_method", "use_ssl", "validate_ssl", "accepted_response_status_codes",
                         "body", "auth_info", "content_type", "custom_content_type", "ping_config", "mask_headers",
                         "service_agent_authentication"))):
                raise ValueError("unknown uptime target")
        elif kind == "google_monitoring_alert_policy":
            conditions = after["conditions"]
            if (after.get("display_name") != "Packs catalog health" or after.get("combiner") != "OR" or
                    after.get("enabled") is not True or len(conditions) != 2 or
                    any(unknown_at(unknown, k) for k in ("display_name", "combiner", "enabled"))):
                raise ValueError("alert policy identity")
            channel = after.get("notification_channels")
            channel_unknown = unknown_at(unknown, "notification_channels")
            if channel_unknown:
                if (channel not in (None, [], [None]) or not monitoring_reference(plan, ["notification_channels"],
                        "google_monitoring_notification_channel.packs", "name")):
                    raise ValueError("unknown notification channel")
            else:
                expected_channel = monitoring_after(changes, "google_monitoring_notification_channel.packs").get("name")
                if not isinstance(expected_channel, str) or not expected_channel or channel != [expected_channel]:
                    raise ValueError("notification channel")
            for index, (label, period, aligner, reducer) in enumerate((
                    ("Packs catalog uptime failure", "1200s", "ALIGN_NEXT_OLDER", "REDUCE_COUNT_FALSE"),
                    ("Packs catalog execution failure", "3600s", "ALIGN_SUM", "REDUCE_SUM"))):
                condition = conditions[index]
                if condition.get("display_name") != label or len(condition.get("condition_threshold") or []) != 1:
                    raise ValueError("condition identity")
                if any(condition.get(k) not in (None, []) for k in
                       ("condition_absent", "condition_matched_log", "condition_monitoring_query_language",
                        "condition_prometheus_query_language", "condition_sql")):
                    raise ValueError("condition kind")
                threshold = condition["condition_threshold"][0]
                aggregations = threshold.get("aggregations") or []
                if (threshold.get("comparison") != "COMPARISON_GT" or threshold.get("duration") != "0s" or
                        type(threshold.get("threshold_value")) not in (int, float) or threshold["threshold_value"] != 0 or
                        len(aggregations) != 1 or aggregations[0].get("alignment_period") != period or
                        aggregations[0].get("per_series_aligner") != aligner or aggregations[0].get("cross_series_reducer") != reducer or
                        aggregations[0].get("group_by_fields") not in (None, []) or
                        threshold.get("denominator_filter") not in (None, "") or
                        any(threshold.get(k) not in (None, []) for k in ("denominator_aggregations", "forecast_options", "trigger"))):
                    raise ValueError("condition threshold")
                for field in ("display_name", "condition_absent", "condition_matched_log", "condition_monitoring_query_language",
                              "condition_prometheus_query_language", "condition_sql"):
                    if unknown_at(unknown, "conditions", index, field):
                        raise ValueError("unknown condition")
                for field in ("comparison", "duration", "threshold_value", "aggregations", "denominator_filter",
                              "denominator_aggregations", "forecast_options", "trigger"):
                    if unknown_at(unknown, "conditions", index, "condition_threshold", 0, field):
                        raise ValueError("unknown threshold")
                filter_unknown = unknown_at(unknown, "conditions", index, "condition_threshold", 0, "filter")
                if index == 0 and filter_unknown:
                    if (threshold.get("filter") is not None or not monitoring_reference(plan,
                            ["conditions", 0, "condition_threshold", 0, "filter"],
                            "google_monitoring_uptime_check_config.packs", "uptime_check_id")):
                        raise ValueError("unknown uptime filter")
                elif filter_unknown:
                    raise ValueError("unknown execution filter")
                elif index == 0:
                    check_id = monitoring_after(changes, "google_monitoring_uptime_check_config.packs").get("uptime_check_id")
                    if not isinstance(check_id, str) or not check_id or threshold.get("filter") != UPTIME_FILTER.format(check_id):
                        raise ValueError("uptime filter")
                elif threshold.get("filter") != JOB_FAILURE_FILTER:
                    raise ValueError("execution filter")
    except ValueError as exc:
        return ["invalid packs monitoring: " + str(exc)]
    except (KeyError, IndexError, TypeError, AttributeError):
        return ["invalid packs monitoring: malformed fields"]
    return []


def docs_pipeline_service_errors(resource, change, after, image, on_demand):
    """Validate the hosted builder and worker's known security-sensitive fields."""
    address = resource.get("address")
    builder = address == "google_cloud_run_v2_service.docs_builder_c[0]"
    worker = address == "google_cloud_run_v2_service.docs_worker_b[0]"
    if not (builder or worker):
        if after.get("name") in ("iyi-docs-builder", "iyi-docs-builder-b", "iyi-docs-builder-c", "iyi-docs-worker", "iyi-docs-worker-b"):
            return ["unexpected docs pipeline service address"]
        template = single_block(after.get("template"))
        if resource.get("type") == "google_cloud_run_v2_job":
            template = single_block(template.get("template"))
        if template.get("service_account") in (
                "iyi-docs-builder@iyi-lang.iam.gserviceaccount.com",
                "iyi-docs-worker@iyi-lang.iam.gserviceaccount.com"):
            return ["docs pipeline identities may not run other workloads"]
        return []
    try:
        name = "iyi-docs-builder-c" if builder else "iyi-docs-worker-b"
        runtime = "iyi-docs-builder" if builder else "iyi-docs-worker"
        limit = 2 if builder else 1
        if (after["name"] != name or after["project"] != "iyi-lang" or
                after["location"] != "us-central1" or after["ingress"] != "INGRESS_TRAFFIC_ALL" or
                after["invoker_iam_disabled"] is not False):
            raise ValueError("service identity or IAM")
        scale = single_block(after["scaling"])
        if scale.get("min_instance_count") != 0 or scale.get("max_instance_count") != limit:
            raise ValueError("service scaling")
        template = single_block(after["template"])
        if (template.get("service_account") != runtime + "@iyi-lang.iam.gserviceaccount.com" or
                template.get("execution_environment") != ("EXECUTION_ENVIRONMENT_GEN1" if builder else "EXECUTION_ENVIRONMENT_GEN2") or
                template.get("timeout") != ("1000s" if builder else "1800s") or
                template.get("max_instance_request_concurrency") != (1 if builder else 2) or
                single_block(template.get("scaling")).get("max_instance_count") != limit):
            raise ValueError("service template")
        container = single_block(template["containers"])
        if (not image or container.get("image") != image or
                container.get("args") != (["builder"] if builder else ["worker"]) or
                container.get("command") not in (None, []) or
                single_block(container.get("ports")).get("container_port") != 8080):
            raise ValueError("container image or command")
        resources = single_block(container.get("resources"))
        if (resources.get("limits") != ({"cpu": "2", "memory": "4Gi"} if builder else {"cpu": "1", "memory": "2Gi"}) or
                resources.get("cpu_idle") is not (False if builder else True) or
                (builder and resources.get("startup_cpu_boost") is not True)):
            raise ValueError("container resources")
        probe = single_block(container.get("startup_probe"))
        if (single_block(probe.get("http_get")).get("path") != ("/live" if builder else "/health") or
                single_block(probe.get("http_get")).get("port") != 8080 or
                (builder and (probe.get("period_seconds") != 1 or probe.get("failure_threshold") != 120))):
            raise ValueError("startup probe")
        envs = container.get("env")
        if not isinstance(envs, list) or len({e.get("name") for e in envs}) != len(envs):
            raise ValueError("environment")
        env = {e.get("name"): e for e in envs}
        if builder:
            if set(env) != {"DOCS_BUILD_DEADLINE"} or env["DOCS_BUILD_DEADLINE"].get("value") != "900" or env["DOCS_BUILD_DEADLINE"].get("value_source") not in (None, []):
                raise ValueError("builder environment")
        else:
            expected = {"DOCS_BUCKET": "iyi-iyi-lang-docs-objects", "DOCS_REQUESTS": "1" if on_demand else "0",
                        "DOCS_BUILDER_CONCURRENCY": "2"}
            budget_names = {"DOCS_BUDGET_TOTAL_SECONDS", "DOCS_BUDGET_REQUEST_SECONDS", "DOCS_BUDGET_OWNER_SECONDS"}
            if set(env) != set(expected) | budget_names | {"DOCS_BUILDER_URL", "DATABASE_URL", "DOCS_PIN_GENERATION"}:
                raise ValueError("worker environment")
            generation = env["DOCS_PIN_GENERATION"].get("value", "")
            if (not isinstance(generation, str) or generation in (".", "..") or
                    (generation and not re.fullmatch(r"[A-Za-z0-9_+.-]+", generation)) or
                    env["DOCS_PIN_GENERATION"].get("value_source") not in (None, []) or
                    env["DOCS_BUILDER_URL"].get("value_source") not in (None, [])):
                raise ValueError("worker generation pin or builder URL")
            for key, value in expected.items():
                if env[key].get("value", "") != value or env[key].get("value_source") not in (None, []):
                    raise ValueError("worker environment value")
            budgets = {"DOCS_BUDGET_TOTAL_SECONDS": "28800",
                       "DOCS_BUDGET_REQUEST_SECONDS": "14400",
                       "DOCS_BUDGET_OWNER_SECONDS": "7200"}
            for key, value in budgets.items():
                if env[key].get("value") != value or env[key].get("value_source") not in (None, []):
                    raise ValueError("worker budget")
            if not (int(budgets["DOCS_BUDGET_OWNER_SECONDS"]) <= int(budgets["DOCS_BUDGET_REQUEST_SECONDS"])
                    <= int(budgets["DOCS_BUDGET_TOTAL_SECONDS"])):
                raise ValueError("worker budget ordering")
            ref = single_block(single_block(env["DATABASE_URL"].get("value_source")).get("secret_key_ref"))
            if (ref.get("secret") != "iyi-docs-worker-database-url" or ref.get("version") != "latest" or
                    env["DATABASE_URL"].get("value") not in (None, "")):
                raise ValueError("worker secret")
        volumes = template.get("volumes")
        mounts = container.get("volume_mounts")
        if not isinstance(volumes, list) or not isinstance(mounts, list):
            raise ValueError("volumes")
        by_name = {item.get("name"): item for item in volumes}
        mount_map = {item.get("name"): item.get("mount_path") for item in mounts}
        if len(by_name) != len(volumes) or len(mount_map) != len(mounts):
            raise ValueError("duplicate volumes or mounts")
        for name, volume in by_name.items():
            intended = "empty_dir" if name == "scratch" else "cloud_sql_instance" if name == "cloudsql" else "gcs"
            if any(volume.get(kind) not in (None, []) for kind in ("empty_dir", "cloud_sql_instance", "gcs", "secret", "nfs") if kind != intended):
                raise ValueError("unexpected volume source")
        if builder:
            empty = single_block(by_name.get("scratch", {}).get("empty_dir"))
            if (set(by_name) != {"scratch"} or mount_map != {"scratch": "/scratch"} or
                    empty.get("medium") != "MEMORY" or empty.get("size_limit") != "1536Mi"):
                raise ValueError("builder scratch")
        else:
            sql = single_block(by_name.get("cloudsql", {}).get("cloud_sql_instance"))
            gcs = single_block(by_name.get("docs-store", {}).get("gcs"))
            if (set(by_name) != {"cloudsql", "docs-store"} or mount_map != {"cloudsql": "/cloudsql", "docs-store": "/docs-store"} or
                    sql.get("instances") != ["iyi-lang:us-central1:iyi-newsletter"] or
                    gcs.get("bucket") != "iyi-iyi-lang-docs-objects" or gcs.get("read_only") is not True or
                    gcs.get("mount_options") != ["metadata-cache-ttl-secs=10"]):
                raise ValueError("worker mounts")
        unknown = change.get("after_unknown", {})
        if (not isinstance(unknown, dict) or
                any(unknown_at(unknown, key) for key in ("name", "project", "location", "ingress", "invoker_iam_disabled")) or
                any(unknown_at(unknown, "scaling", 0, key) for key in ("min_instance_count", "max_instance_count", "scaling_mode"))):
            raise ValueError("unknown service identity or scaling")
        if any(unknown_at(unknown, "template", 0, key) for key in
               ("service_account", "execution_environment", "timeout", "max_instance_request_concurrency",
                "scaling", "volumes")):
            raise ValueError("unknown service template")
        if (any(unknown_at(unknown, "template", 0, "containers", 0, key) for key in
                ("image", "args", "command", "resources", "volume_mounts", "startup_probe")) or
                unknown_at(unknown, "template", 0, "containers", 0, "ports", 0, "container_port")):
            raise ValueError("unknown container configuration")
        for index, entry in enumerate(envs):
            mask = ("template", 0, "containers", 0, "env", index)
            if (unknown_at(unknown, *mask, "name") or unknown_at(unknown, *mask, "value_source") or
                    (entry["name"] != "DOCS_BUILDER_URL" and unknown_at(unknown, *mask, "value"))):
                raise ValueError("unknown environment")
    except (KeyError, IndexError, TypeError, AttributeError, ValueError) as error:
        return ["invalid docs pipeline service: " + str(error)]
    return []


def docs_pipeline_invoker_errors(resource, after, name):
    grants = {
        'google_cloud_run_v2_service_iam_member.docs_pipeline_invoker["builder-worker"]': ("iyi-docs-builder-c", "serviceAccount:iyi-docs-worker@iyi-lang.iam.gserviceaccount.com"),
        'google_cloud_run_v2_service_iam_member.docs_pipeline_invoker["builder-deployer"]': ("iyi-docs-builder-c", "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"),
        'google_cloud_run_v2_service_iam_member.docs_pipeline_invoker["worker-worker"]': ("iyi-docs-worker-b", "serviceAccount:iyi-docs-worker@iyi-lang.iam.gserviceaccount.com"),
        'google_cloud_run_v2_service_iam_member.docs_pipeline_invoker["worker-deployer"]': ("iyi-docs-worker-b", "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"),
    }
    address = resource.get("address")
    if name in ("iyi-docs-builder", "iyi-docs-builder-b", "iyi-docs-builder-c", "iyi-docs-worker", "iyi-docs-worker-b") or address in grants:
        if grants.get(address) != (name, after.get("member")):
            return ["unexpected docs pipeline invoker grant"]
    return []


def docs_pipeline_scheduler_errors(resource, change, after, pipeline):
    try:
        if (resource.get("address") != "google_cloud_scheduler_job.docs_tick[0]" or
                after.get("name") != "iyi-docs-tick" or after.get("project") != "iyi-lang" or
                after.get("region") != "us-central1" or after.get("schedule") != "* * * * *" or
                after.get("time_zone") != "Etc/UTC" or after.get("paused") is not (pipeline == "off") or
                after.get("attempt_deadline") != "1800s"):
            raise ValueError("identity, schedule or deadline")
        retry = single_block(after.get("retry_config"))
        target = single_block(after.get("http_target"))
        token = single_block(target.get("oidc_token"))
        if (type(retry.get("retry_count")) is not int or retry["retry_count"] != 0 or
                target.get("http_method") != "POST" or target.get("body") not in (None, "") or
                target.get("headers") not in (None, {}) or target.get("oauth_token") not in (None, []) or
                token.get("service_account_email") != "iyi-docs-worker@iyi-lang.iam.gserviceaccount.com"):
            raise ValueError("retry, target or token")
        unknown = change.get("after_unknown", {})
        if not isinstance(unknown, dict) or any(unknown_at(unknown, name) for name in
                ("project", "region", "name", "schedule", "time_zone", "paused", "attempt_deadline")) or unknown_at(unknown, "retry_config", 0, "retry_count"):
            raise ValueError("unknown scheduler identity")
        if any(unknown_at(unknown, "http_target", 0, key) for key in
               ("http_method", "body", "headers", "oauth_token")) or unknown_at(unknown, "http_target", 0, "oidc_token", 0, "service_account_email"):
            raise ValueError("unknown scheduler target")
    except (TypeError, ValueError, AttributeError):
        return ["invalid docs scheduler"]
    return []


def docs_pipeline_source_valid(kind, source=None):
    """Check expression text omitted by Terraform's JSON reference list."""
    files = {
        "builder": "resource.google_cloud_run_v2_service.docs_pipeline.tf",
        "uri": "resource.google_cloud_scheduler_job.docs_tick.tf",
        "audience": "resource.google_cloud_scheduler_job.docs_tick.tf",
    }
    if kind not in files:
        return False
    if source is None:
        try:
            source = (Path(__file__).resolve().parent.parent / "terraform" / files[kind]).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return False
    # Terraform also permits block comments, including multiline text that
    # otherwise looks exactly like an allowed expression.
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
    if kind == "builder":
        return (len(re.findall(r'(?m)^[ \t]*name[ \t]*=[ \t]*"DOCS_BUILDER_URL"[ \t]*$', source)) == 1 and
                bool(re.search(r'(?m)^[ \t]*env[ \t]*\{[ \t]*\n'
                               r'[ \t]*name[ \t]*=[ \t]*"DOCS_BUILDER_URL"[ \t]*\n'
                               r'[ \t]*value[ \t]*=[ \t]*google_cloud_run_v2_service\.docs_builder_c\[0\]\.uri[ \t]*\n'
                               r'[ \t]*\}', source)))
    field = "uri" if kind == "uri" else "audience"
    lines = re.findall(rf'(?m)^[ \t]*{field}[ \t]*=[^\n]*$', source)
    expected = ('"${google_cloud_run_v2_service.docs_worker_b[0].uri}/tick"' if kind == "uri"
                else "google_cloud_run_v2_service.docs_worker_b[0].uri")
    return len(lines) == 1 and bool(re.fullmatch(rf'[ \t]*{field}[ \t]*=[ \t]*{re.escape(expected)}[ \t]*', lines[0]))


def docs_pipeline_reference(plan, address, path, target):
    """Require an unresolved endpoint to refer only to the intended service URI."""
    try:
        resources = plan["configuration"]["root_module"]["resources"]
        matches = [item for item in resources if item.get("address") == address]
        if len(matches) != 1:
            return False
        expression = matches[0]["expressions"]
        for component in path:
            expression = expression[component]
        if (not isinstance(expression, dict) or set(expression) != {"references"} or
                not isinstance(expression["references"], list) or
                any(not isinstance(ref, str) for ref in expression["references"])):
            return False
        refs = set(expression["references"])
        return len(refs) == len(expression["references"]) and refs in (
            {target, target + ".uri"}, {target, target + "[0].uri"},
            {target, target + "[0]", target + "[0].uri"})
    except (KeyError, IndexError, TypeError, AttributeError):
        return False


def docs_pipeline_relationship_errors(plan, changes):
    errors = []
    def change_at(address):
        kind = address.split(".", 1)[0]
        matches = [item.get("change") for item in changes if isinstance(item, dict) and
                   item.get("mode") == "managed" and item.get("type") == kind and item.get("address") == address]
        return matches[0] if len(matches) == 1 and isinstance(matches[0], dict) else None

    builder = change_at("google_cloud_run_v2_service.docs_builder_c[0]")
    worker = change_at("google_cloud_run_v2_service.docs_worker_b[0]")
    scheduler = change_at("google_cloud_scheduler_job.docs_tick[0]")
    if not any((builder, worker, scheduler)):
        return []
    if not all((builder, worker, scheduler)):
        return ["docs pipeline requires both services and scheduler"]
    for key in ("builder-worker", "builder-deployer", "worker-worker", "worker-deployer"):
        if change_at(f'google_cloud_run_v2_service_iam_member.docs_pipeline_invoker["{key}"]') is None:
            errors.append("docs pipeline requires all four invoker grants")
    try:
        builder_after, worker_after = builder["after"], worker["after"]
        env = single_block(single_block(worker_after["template"])["containers"])["env"]
        matches = [index for index, entry in enumerate(env) if entry.get("name") == "DOCS_BUILDER_URL"]
        if len(matches) != 1:
            raise ValueError("worker builder URL")
        index = matches[0]
        unknown = worker.get("after_unknown", {})
        url_unknown = unknown_at(unknown, "template", 0, "containers", 0, "env", index, "value")
        if url_unknown:
            target = "google_cloud_run_v2_service.docs_builder_c"
            resources = plan["configuration"]["root_module"]["resources"]
            config = next(item for item in resources if item.get("address") == "google_cloud_run_v2_service.docs_worker_b")
            entries = config["expressions"]["template"][0]["containers"][0]["env"]
            candidates = [entry for entry in entries if entry.get("name", {}).get("constant_value") == "DOCS_BUILDER_URL"]
            if len(candidates) != 1:
                raise ValueError("unverified builder URL reference")
            value_expression = candidates[0]["value"]
            if (not isinstance(value_expression, dict) or set(value_expression) != {"references"} or
                    not isinstance(value_expression["references"], list) or
                    any(not isinstance(ref, str) for ref in value_expression["references"]) or
                    len(set(value_expression["references"])) != len(value_expression["references"]) or
                    set(value_expression["references"]) not in (
                        {target, target + ".uri"}, {target, target + "[0].uri"},
                        {target, target + "[0]", target + "[0].uri"}) or
                    not docs_pipeline_source_valid("builder")):
                raise ValueError("unverified builder URL reference")
        elif not builder_after.get("uri") or env[index].get("value") != builder_after["uri"]:
            raise ValueError("builder URL mismatch")
        target = single_block(scheduler["after"]["http_target"])
        token = single_block(target["oidc_token"])
        mask = scheduler.get("after_unknown", {})
        for key, actual, expected, path in (
            ("URI", target.get("uri"), str(worker_after.get("uri", "")) + "/tick",
             ("http_target", 0, "uri")),
            ("audience", token.get("audience"), worker_after.get("uri"),
             ("http_target", 0, "oidc_token", 0, "audience")),
        ):
            if unknown_at(mask, *path):
                if (not docs_pipeline_reference(plan, "google_cloud_scheduler_job.docs_tick", path,
                                                "google_cloud_run_v2_service.docs_worker_b") or
                        not docs_pipeline_source_valid("uri" if key == "URI" else "audience")):
                    raise ValueError("unverified scheduler " + key)
            elif not worker_after.get("uri") or actual != expected:
                raise ValueError("scheduler " + key + " mismatch")
    except (KeyError, IndexError, StopIteration, TypeError, AttributeError, ValueError) as error:
        errors.append("invalid docs pipeline relationship: " + str(error))
    return errors


def contains_docs_secret(value):
    if isinstance(value, str):
        return "iyi-docs-worker-database-url" in value or "iyi-docs-database-url" in value
    if isinstance(value, dict):
        return any(contains_docs_secret(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_docs_secret(item) for item in value)
    return False


def has_docs_unsafe(value):
    if isinstance(value, dict):
        return value.get("name") == "DOCS_BUILDER_UNSAFE" or any(has_docs_unsafe(item) for item in value.values())
    if isinstance(value, list):
        return any(has_docs_unsafe(item) for item in value)
    return False


def normalize_docs_rollout(rollout):
    if isinstance(rollout, dict) and set(rollout) == {"public"}:
        rollout = {"pipeline": "off", "on_demand": False, **rollout}
    if (not isinstance(rollout, dict) or set(rollout) != {"public", "pipeline", "on_demand"} or
            type(rollout["public"]) is not bool or type(rollout["on_demand"]) is not bool or
            rollout["pipeline"] not in ("off", "dark", "on") or
            (rollout["pipeline"] == "on" and not rollout["public"]) or
            (rollout["on_demand"] and rollout["pipeline"] != "on")):
        raise ValueError("invalid docs rollout flags")
    return rollout


def check(plan, *, database_provision=None, database_ready=False, recovery_allow_tag=False,
          public_probe_allow_image_reference=False, docs_public=None, docs_image=None, try_traffic="any",
          packs_flags=None, packs_image=None, docs_pipeline_image=None):
    if try_traffic not in ("any", "pinned"):
        return ["invalid Try traffic mode"]
    if database_provision is None:
        with (Path(__file__).resolve().parent.parent / "deploy/newsletter.json").open(encoding="utf-8") as source:
            rollout = json.load(source)
        if set(rollout) != {"database_provision", "database_ready"} or any(type(v) is not bool for v in rollout.values()):
            return ["invalid newsletter rollout flags"]
        database_ready = rollout["database_ready"]
        database_provision = rollout["database_provision"]
        if rollout["database_ready"] and not database_provision:
            return ["newsletter ready without provisioning"]
    if packs_flags is None:
        try:
            with (Path(__file__).resolve().parent.parent / "deploy/packs.json").open(encoding="utf-8") as source:
                packs_flags = json.load(source)
        except (OSError, ValueError):
            return ["invalid packs rollout flags"]
    if (not isinstance(packs_flags, dict) or set(packs_flags) != {"database_provision", "database_ready", "catalog_paused"} or
            any(type(v) is not bool for v in packs_flags.values()) or
            (packs_flags["database_ready"] and not packs_flags["database_provision"]) or
            (packs_flags["database_provision"] and not database_provision)):
        return ["invalid packs rollout flags"]
    try:
        with (Path(__file__).resolve().parent.parent / "deploy/packs-catalog.json").open(encoding="utf-8") as source:
            catalog_config = json.load(source)
        if (not isinstance(catalog_config, dict) or set(catalog_config) != {"min_modules", "required_modules", "required_readmes"} or
                type(catalog_config["min_modules"]) is not int or catalog_config["min_modules"] < 1 or
                any(not isinstance(catalog_config[k], list) or not catalog_config[k] or
                    any(not isinstance(item, str) or not item or "," in item for item in catalog_config[k]) or
                    sorted(set(catalog_config[k])) != catalog_config[k]
                    for k in ("required_modules", "required_readmes"))):
            raise ValueError()
    except (OSError, ValueError, TypeError):
        return ["invalid packs catalog config"]
    docs_rollout = None
    if docs_public is None:
        try:
            with (Path(__file__).resolve().parent.parent / "deploy/docs.json").open(encoding="utf-8") as source:
                rollout = json.load(source)
            rollout = normalize_docs_rollout(rollout)
            docs_public = rollout["public"]
            docs_rollout = rollout
            if rollout["pipeline"] != "off":
                readiness = plan.get("variables", {}).get("docs_pipeline_ready") if isinstance(plan, dict) and isinstance(plan.get("variables"), dict) else None
                if not isinstance(readiness, dict) or readiness.get("value") not in (True, "true"):
                    return ["docs pipeline requires bootstrapped accounts"]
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
        # Terraform show preserves the raw TF_VAR string even for a bool input.
        if (not isinstance(readiness, dict) or set(readiness) != {"value"} or
                (readiness["value"] is not True and readiness["value"] != "true")):
            errors.append("public docs require bootstrapped accounts")
    if any(field in plan and type(plan[field]) is not bool for field in ("errored", "complete")):
        errors.append("invalid plan bookkeeping")
    if plan.get("errored") is True or plan.get("complete") is False:
        errors.append("plan is incomplete or errored")
    changes = plan.get("resource_changes")
    if not isinstance(changes, list):
        return errors + ["missing resource changes"]
    if not changes and not creation_only:
        errors.append("empty resource changes with managed prior state")
    if docs_rollout is not None and docs_rollout["pipeline"] != "off":
        required = {
            "google_cloud_run_v2_service.docs_builder_c[0]",
            "google_cloud_run_v2_service.docs_worker_b[0]",
            "google_cloud_scheduler_job.docs_tick[0]",
        }
        present = [item.get("address") for item in changes if isinstance(item, dict) and item.get("mode") == "managed"]
        if not isinstance(docs_pipeline_image, str) or not docs_pipeline_image.strip() or any(present.count(address) != 1 for address in required):
            errors.append("active docs pipeline requires both services, scheduler and pinned image")
    if docs_public:
        errors.extend(docs_resource_errors(plan, changes, docs_image))
    monitoring_present = [item.get("address") for item in changes
                          if isinstance(item, dict) and item.get("mode") == "managed" and
                          item.get("type") in set(MONITORING_ADDRESSES.values())]
    if monitoring_present and any(monitoring_present.count(address) != 1 for address in MONITORING_ADDRESSES):
        errors.append("packs monitoring requires the complete unique resource set")
    if packs_flags["database_provision"]:
        required = {'google_cloud_run_v2_job.jobs["iyi-packs-catalog"]': "google_cloud_run_v2_job",
                    "google_cloud_scheduler_job.packs_catalog[0]": "google_cloud_scheduler_job"}
        changes = list(changes)
        planned = plan.get("planned_values", {}).get("root_module", {}).get("resources", [])
        if not isinstance(planned, list):
            return errors + ["invalid planned resources"]
        for address, kind in required.items():
            matching = [r for r in changes if isinstance(r, dict) and r.get("mode") == "managed" and r.get("address") == address]
            if not matching:
                matching_planned = [r for r in planned if isinstance(r, dict) and r.get("address") == address]
                if len(matching_planned) == 1 and matching_planned[0].get("mode") == "managed" and matching_planned[0].get("type") == kind:
                    changes.append({"address": address, "mode": "managed", "type": kind,
                                    "change": {"actions": ["no-op"], "after": matching_planned[0].get("values")}})
                    matching = [changes[-1]]
            if len(matching) != 1:
                errors.append("packs provisioning requires its catalog job and scheduler")
        if not isinstance(packs_image, str) or not packs_image.strip():
            errors.append("packs provisioning requires its catalog image")
    protected = {address for address, _ in TRY_SERVICES.values()} | {'google_cloud_run_v2_service.services["iyi-probe-public"]'}
    addresses = Counter(resource.get("address") for resource in changes
                        if isinstance(resource, dict) and resource.get("mode") == "managed" and
                        isinstance(resource.get("address"), str) and resource["address"] in protected)
    if any(count > 1 for count in addresses.values()):
        errors.append("duplicate protected Try service")
    # Permit exactly one incident forget; all deletion and replacement rules
    # and the public Docs checks continue to apply.
    builder_matches = [r for r in changes if isinstance(r, dict) and
                       r.get("address") in ("google_cloud_run_v2_service.docs_builder[0]",
                                            "google_cloud_run_v2_service.docs_builder_staged[0]",
                                            "google_cloud_run_v2_service.docs_worker[0]")]
    docs_cleanup = (builder_matches[0] if len(builder_matches) == 1 and
                    is_failed_docs_builder_forget(builder_matches[0], plan, docs_rollout) else None)
    recoveries = sum(is_tainted_runner_replacement(resource) for resource in changes)
    if recoveries > 1:
        errors.append("multiple runner recoveries are forbidden")
    for resource in changes:
        if not isinstance(resource, dict) or resource.get("mode") not in {"managed", "data"}:
            errors.append("invalid resource change")
            continue
        if resource["mode"] == "data":
            if resource.get("address") in ("google_cloud_run_v2_service.docs_builder[0]",
                                           "google_cloud_run_v2_service.docs_builder_staged[0]",
                                           "google_cloud_run_v2_service.docs_builder_c[0]",
                                           "google_cloud_run_v2_service.docs_worker[0]",
                                           "google_cloud_run_v2_service.docs_worker_b[0]"):
                errors.append("docs builder cannot be a data resource")
            continue
        if resource is docs_cleanup:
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
        if has_docs_unsafe(after):
            errors.append("DOCS_BUILDER_UNSAFE is forbidden")
        if (contains_docs_secret(after) and
                resource.get("address") not in ("google_cloud_run_v2_service.docs_worker_b[0]",
                                                'google_cloud_run_v2_service.services["iyi-docs"]')):
            errors.append("docs secret used outside its intended runtime")
        if (resource.get("address") == "google_cloud_run_v2_service.docs_worker_b[0]" and
                "iyi-docs-database-url" in json.dumps(after)):
            errors.append("docs web credential is not available to the worker")
        if kind in {"google_cloud_run_v2_service", "google_cloud_run_v2_job"}:
            errors.extend(packs_run_errors(resource, change, after, packs_flags, packs_image, catalog_config))
            on_demand = docs_rollout.get("on_demand", False) if docs_rollout is not None else False
            errors.extend(docs_pipeline_service_errors(resource, change, after, docs_pipeline_image, on_demand))
            if not isinstance(after.get("name"), str) or not after["name"].startswith("iyi-"):
                errors.append("Cloud Run resource outside the iyi namespace")
            if kind == "google_cloud_run_v2_service":
                errors.extend(try_service_errors(resource, change, after, try_traffic))
                errors.extend(public_probe_epoch_errors(resource, change, after, public_probe_allow_image_reference))
                if (resource.get("address") == 'google_cloud_run_v2_service.services["iyi-docs"]' or
                        after.get("name") == "iyi-docs"):
                    errors.extend(check_docs_service(resource, after, change, docs_public, docs_image,
                                                     docs_rollout["pipeline"] if docs_rollout else "off",
                                                     docs_rollout["on_demand"] if docs_rollout else False))
        if kind in {"google_monitoring_notification_channel", "google_monitoring_uptime_check_config", "google_monitoring_alert_policy"}:
            errors.extend(packs_monitoring_errors(resource, change, after, plan, changes))
        if kind not in {"google_cloud_run_v2_service", "google_cloud_run_v2_job"} and contains_packs_secret(after):
            errors.append("packs secret used outside its intended runtime")
        if kind == "google_cloud_scheduler_job":
            if resource.get("address") == "google_cloud_scheduler_job.docs_tick[0]" or after.get("name") == "iyi-docs-tick":
                pipeline = docs_rollout.get("pipeline", "off") if docs_rollout is not None else "off"
                errors.extend(docs_pipeline_scheduler_errors(resource, change, after, pipeline))
            else:
                errors.extend(packs_scheduler_errors(resource, change, after, packs_flags))
        if kind == "google_cloud_run_v2_service_iam_member":
            if recoveries and actions == ["update"]:
                errors.append("IAM updates are forbidden during runner recovery")
            name = after.get("name")
            if isinstance(name, str):
                name = name.removeprefix("projects/iyi-lang/locations/us-central1/services/")
            allowed_invoker = (
                (name == "iyi-try-runner" and
                 after.get("member") == "serviceAccount:iyi-try@iyi-lang.iam.gserviceaccount.com") or
                (name in ("iyi-try", "iyi-guides", "iyi-docs", "iyi-try-proof") and
                 after.get("member") == "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com") or
                (name in ("iyi-docs-builder-c", "iyi-docs-worker-b") and after.get("member") in (
                    "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com",
                    "serviceAccount:iyi-docs-worker@iyi-lang.iam.gserviceaccount.com"))
            )
            unknown = change.get("after_unknown", {})
            if (after.get("project") != "iyi-lang" or after.get("location") != "us-central1" or
                    not isinstance(unknown, dict) or
                    any(unknown_at(unknown, field) for field in ("name", "project", "location", "role", "member", "condition")) or
                    after.get("role") != "roles/run.invoker" or after.get("condition") not in (None, []) or
                    not allowed_invoker or
                    ((name == "iyi-try-proof") != (resource.get("address") == PROOF_INVOKER))):
                errors.append("unexpected Cloud Run invoker grant")
            errors.extend(docs_pipeline_invoker_errors(resource, after, name))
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
            if (after.get("project") != "iyi-lang" or after.get("service") not in SERVICES or
                    (after.get("service") == "cloudscheduler.googleapis.com" and not packs_flags["database_provision"])):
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
            allowed = {"google_sql_database.newsletter[0]": "newsletter"}
            if packs_flags["database_provision"]:
                allowed["google_sql_database.packs[0]"] = "packs"
            unknown = change.get("after_unknown") or {}
            if (allowed.get(resource.get("address")) != after.get("name") or after.get("project") != "iyi-lang"
                    or after.get("instance") != "iyi-newsletter" or after.get("deletion_policy") != "PREVENT"
                    or not isinstance(unknown, dict) or any(unknown_at(unknown, k) for k in ("project", "instance", "name", "deletion_policy"))):
                errors.append("unexpected Cloud SQL database")
    errors.extend(docs_pipeline_relationship_errors(plan, [r for r in changes if r is not docs_cleanup]))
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
    import argparse
    import math

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError("invalid JSON constant")

    def finite_float(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("non-finite JSON number")
        return result

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--try-traffic", choices=("any", "pinned"), default="any")
    parser.add_argument("plan_json")
    args = parser.parse_args()
    try:
        with open(args.plan_json, encoding="utf-8") as source:
            plan = json.load(source, object_pairs_hook=unique_object,
                             parse_constant=invalid_constant, parse_float=finite_float)
        if not isinstance(plan, dict):
            raise ValueError("invalid plan")
        is_pr = os.environ.get("GITHUB_EVENT_NAME") == "pull_request"
        service_images = json.loads(os.environ.get("TF_VAR_service_images", "{}"))
        if not isinstance(service_images, dict):
            raise ValueError("invalid service images")
        pipeline_image = service_images.get("iyi-docs-builder")
        if pipeline_image != service_images.get("iyi-docs-worker"):
            raise ValueError("docs pipeline service images differ")
        errors = check(plan, recovery_allow_tag=is_pr, public_probe_allow_image_reference=is_pr,
                       docs_image=service_images.get("iyi-docs"), packs_image=service_images.get("iyi-packs-catalog"),
                       docs_pipeline_image=pipeline_image, try_traffic=args.try_traffic)
        print(summary(plan, errors))
    except (OSError, ValueError, TypeError):
        print("Terraform plan rejected: invalid or unavailable plan data.")
        raise SystemExit(1)
    if errors:
        print("Plan policy: " + "; ".join(sorted(set(errors))), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
