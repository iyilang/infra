#!/usr/bin/env python3
"""Reject incomplete or unsafe public Docs plans."""
import copy
import importlib.util
import inspect
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_plan", ROOT / "scripts/check-plan.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

IMAGE = "us-central1-docker.pkg.dev/iyi-lang/iyi/docs@sha256:" + "a" * 64
SERVICE = 'google_cloud_run_v2_service.services["iyi-docs"]'
GRANT = 'google_cloud_run_v2_service_iam_member.docs_proof_invoker["iyi-docs"]'
SITE = 'google_firebase_hosting_site.sites["iyi-docs"]'
DOMAIN = 'google_firebase_hosting_custom_domain.sites["iyi-docs"]'


def row(kind, address, value):
    return {"mode": "managed", "type": kind, "address": address,
            "change": {"actions": ["create"], "after": value}}


def valid_plan():
    resources = [
        row("google_cloud_run_v2_service", SERVICE, {
            "name": "iyi-docs", "project": "iyi-lang", "location": "us-central1",
            "ingress": "INGRESS_TRAFFIC_ALL", "invoker_iam_disabled": True,
            "scaling": [{"min_instance_count": 0, "max_instance_count": 2}],
            "template": [{"service_account": "iyi-docs@iyi-lang.iam.gserviceaccount.com",
                          "max_instance_request_concurrency": 20, "timeout": "60s", "volumes": [],
                          "containers": [{"image": IMAGE, "args": [], "command": None,
                                          "volume_mounts": [],
                                          "resources": [{"cpu_idle": True, "limits": {"cpu": "1", "memory": "512Mi"}}],
                                          "env": [{"name": "DOCS_DIR", "value": "/app/docs-store", "value_source": []},
                                                  {"name": "IYI_WEB_ENV", "value": "production", "value_source": []}]}]}],
        }),
        row("google_cloud_run_v2_service_iam_member", GRANT, {
            "name": "iyi-docs", "project": "iyi-lang", "location": "us-central1",
            "role": "roles/run.invoker", "member": "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com",
        }),
        row("google_firebase_hosting_site", SITE, {
            "site_id": "iyi-docs", "project": "iyi-lang", "deletion_policy": "PREVENT",
        }),
        row("google_firebase_hosting_custom_domain", DOMAIN, {
            "site_id": "iyi-docs", "project": "iyi-lang", "custom_domain": "docs.iyi.dev",
            "deletion_policy": "PREVENT", "wait_dns_verification": False, "redirect_target": None,
        }),
    ]
    planned = [{"mode": r["mode"], "type": r["type"], "address": r["address"],
                "values": copy.deepcopy(r["change"]["after"])} for r in resources]
    return {"variables": {"docs_accounts_ready": {"value": True}},
            "resource_changes": resources, "planned_values": {"root_module": {"resources": planned}}}


def check(plan, approved=IMAGE):
    kwargs = {"docs_public": True}
    if "docs_image" in inspect.signature(gate.check).parameters:
        kwargs["docs_image"] = approved
    return gate.check(plan, **kwargs)


def service(plan):
    return plan["resource_changes"][0]["change"]["after"]


def template(plan):
    return service(plan)["template"][0]


def container(plan):
    return template(plan)["containers"][0]


def unknown(plan, value):
    plan["resource_changes"][0]["change"]["after_unknown"] = value


baseline = valid_plan()
assert not check(baseline), ("valid public Docs plan refused", check(baseline))
mutations = {
    "extra environment": lambda p: container(p)["env"].append({"name": "EXTRA", "value": "x"}),
    "secret environment": lambda p: container(p)["env"].append({"name": "SECRET", "value_source": [{"secret_key_ref": [{"secret": "x", "version": "latest"}]}]}),
    "required secret source": lambda p: container(p)["env"][0].update(value_source=[{"secret_key_ref": [{"secret": "x", "version": "latest"}]}]),
    "unknown secret source": lambda p: unknown(p, {"template": [{"containers": [{"env": [{"value_source": [{"secret_key_ref": [{"secret": True}]}]}]}]}]}),
    "unknown image": lambda p: unknown(p, {"template": [{"containers": [{"image": True}]}]}),
    "wrong image": lambda p: container(p).update(image="other:latest"),
    "command override": lambda p: container(p).update(command=["/bin/sh"]),
    "args override": lambda p: container(p).update(args=["--public"]),
    "unknown command": lambda p: unknown(p, {"template": [{"containers": [{"command": True}]}]}),
    "wrong CPU": lambda p: container(p)["resources"][0]["limits"].update(cpu="2"),
    "unknown CPU": lambda p: unknown(p, {"template": [{"containers": [{"resources": [{"limits": {"cpu": True}}]}]}]}),
    "wrong memory": lambda p: container(p)["resources"][0]["limits"].update(memory="1Gi"),
    "wrong timeout": lambda p: template(p).update(timeout="300s"),
    "unknown timeout": lambda p: unknown(p, {"template": [{"timeout": True}]}),
    "wrong concurrency": lambda p: template(p).update(max_instance_request_concurrency=21),
    "wrong max instances": lambda p: service(p)["scaling"][0].update(max_instance_count=3),
}

misses = []
for label, mutate in mutations.items():
    candidate = copy.deepcopy(baseline)
    mutate(candidate)
    if not check(candidate):
        misses.append(label)

if not check(baseline, approved="us-central1-docker.pkg.dev/iyi-lang/iyi/docs@sha256:" + "b" * 64):
    misses.append("wrong approved image")
if not check(baseline, approved=None):
    misses.append("missing approved image")

for address in (SERVICE, GRANT, SITE, DOMAIN):
    candidate = copy.deepcopy(baseline)
    candidate["resource_changes"] = [r for r in candidate["resource_changes"] if r["address"] != address]
    if not check(candidate):
        misses.append("missing change " + address)
    candidate = copy.deepcopy(baseline)
    candidate["resource_changes"].append(copy.deepcopy(next(r for r in baseline["resource_changes"] if r["address"] == address)))
    if not check(candidate):
        misses.append("duplicate change " + address)
    candidate = copy.deepcopy(baseline)
    resources = candidate["planned_values"]["root_module"]["resources"]
    candidate["planned_values"]["root_module"]["resources"] = [r for r in resources if r["address"] != address]
    if not check(candidate):
        misses.append("missing planned resource " + address)
    candidate = copy.deepcopy(baseline)
    resources = candidate["planned_values"]["root_module"]["resources"]
    resources.append(copy.deepcopy(next(r for r in resources if r["address"] == address)))
    if not check(candidate):
        misses.append("duplicate planned resource " + address)

assert not misses, "accepted unsafe public Docs plans: " + "; ".join(misses)
print("Public Docs plan rejects unsafe runtime, image and resource-set mutations.")
