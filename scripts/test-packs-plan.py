#!/usr/bin/env python3
"""Test catalog plan policy against concrete Terraform-shaped changes."""
import copy
import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location("gate", Path(__file__).with_name("check-plan.py"))
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
flags = {"database_provision": True, "database_ready": True, "catalog_paused": False}
off = {"database_provision": False, "database_ready": False, "catalog_paused": False}
image = "us-central1-docker.pkg.dev/iyi-lang/iyi/packs-catalog@sha256:" + "a" * 64
config = json.loads((Path(__file__).parent.parent / "deploy/packs-catalog.json").read_text())
def secret(name, value):
    return {"name": name, "value_source": [{"secret_key_ref": [{"secret": value, "version": "latest"}]}]}
def resource(kind, address, values):
    return {"mode": "managed", "type": kind, "address": address, "change": {"actions": ["create"], "after": values}}
volume = [{"name": "cloudsql", "cloud_sql_instance": [{"instances": ["iyi-lang:us-central1:iyi-newsletter"]}]}]
mount = [{"name": "cloudsql", "mount_path": "/cloudsql"}]
env = [secret("DATABASE_URL", "iyi-packs-writer-database-url"), secret("GITHUB_TOKEN", "iyi-packs-github-token")]
env += [{"name": key, "value": value} for key, value in {
    "PACKS_REQUIRE_TOKEN": "1", "PACKS_MIN_MODULES": str(config["min_modules"]),
    "PACKS_REQUIRED_MODULES": ",".join(config["required_modules"]),
    "PACKS_REQUIRED_READMES": ",".join(config["required_readmes"])}.items()]
runtime = {"service_account": "iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com", "volumes": volume,
           "timeout": "1800s", "max_retries": 1, "containers": [{"image": image, "args": [], "command": [], "volume_mounts": mount, "env": env}]}
job = resource("google_cloud_run_v2_job", 'google_cloud_run_v2_job.jobs["iyi-packs-catalog"]', {
    "name": "iyi-packs-catalog", "project": "iyi-lang", "location": "us-central1",
    "template": [{"task_count": 1, "parallelism": 1, "template": [runtime]}]})
scheduler = resource("google_cloud_scheduler_job", "google_cloud_scheduler_job.packs_catalog[0]", {
    "project": "iyi-lang", "region": "us-central1", "name": "iyi-packs-catalog", "schedule": "17 */6 * * *",
    "time_zone": "Etc/UTC", "paused": False, "attempt_deadline": "180s", "retry_config": [{"retry_count": 1}],
    "http_target": [{"uri": "https://run.googleapis.com/v2/projects/iyi-lang/locations/us-central1/jobs/iyi-packs-catalog:run", "http_method": "POST",
                     "oauth_token": [{"service_account_email": "iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com", "scope": "https://www.googleapis.com/auth/cloud-platform"}]}]})
db = resource("google_sql_database", "google_sql_database.packs[0]", {"project": "iyi-lang", "instance": "iyi-newsletter", "name": "packs", "deletion_policy": "PREVENT"})
website = resource("google_cloud_run_v2_service", 'google_cloud_run_v2_service.services["iyi-packs"]', {
    "name": "iyi-packs", "template": [{"service_account": "iyi-packs@iyi-lang.iam.gserviceaccount.com", "volumes": volume,
        "containers": [{"volume_mounts": mount, "env": [secret("DATABASE_URL", "iyi-packs-reader-database-url")]}]}]})
base = {"resource_changes": [job, scheduler, db, website]}
def check(p, config=flags, newsletter=True, approved=image):
    return gate.check(p, database_provision=newsletter, docs_public=False, packs_flags=config, packs_image=approved)
def mutate(index, path, value):
    candidate = copy.deepcopy(base)
    target = candidate["resource_changes"][index]["change"]["after"]
    for key in path[:-1]: target = target[key]
    target[path[-1]] = value
    assert check(candidate), (index, path, value)
assert not check(base), check(base)
# Existing Cloud Run jobs report the optional boolean delay_execution as false.
candidate = copy.deepcopy(base)
candidate["resource_changes"][0]["change"]["after"]["template"][0]["delay_execution"] = False
assert not check(candidate), check(candidate)
candidate["resource_changes"][0]["change"]["after"]["template"][0]["delay_execution"] = True
assert check(candidate), "delayed execution must be rejected"
assert check(base, off) and check(base, flags, False) and check(base, flags, True, None)
for bad in ({"database_provision": False, "database_ready": True, "catalog_paused": False},
            {"database_provision": 1, "database_ready": False, "catalog_paused": False},
            {"database_provision": False, "database_ready": False}, {**off, "extra": False}):
    assert check(base, bad)
for i in (0, 1):
    candidate = copy.deepcopy(base)
    candidate["resource_changes"].pop(i)
    assert check(candidate), "missing job or scheduler must fail"
candidate = copy.deepcopy(base)
saved = candidate["resource_changes"].pop(0)
candidate["planned_values"] = {"root_module": {"resources": [{"address": saved["address"], "type": saved["type"], "mode": "managed", "values": saved["change"]["after"]}]}}
assert not check(candidate), "planned state may supply the unchanged catalog job"
candidate["planned_values"]["root_module"]["resources"][0]["values"]["template"][0]["template"][0]["containers"][0]["image"] = "other"
assert check(candidate), "planned-state resources must pass the same checks"
for field in ("project", "instance", "name", "deletion_policy"):
    mutate(2, (field,), "bad")
for field in ("project", "location"):
    mutate(0, (field,), "bad")
outer = ("template", 0)
tpl = outer + ("template", 0)
c = tpl + ("containers", 0)
for path, value in [(("run_execution_token",), "go"), (("start_execution_token",), "go"),
                    (outer + ("task_count",), 2), (outer + ("parallelism",), 2), (outer + ("delay_execution",), "10s"),
                    (tpl + ("timeout",), "3600s"), (tpl + ("max_retries",), 2),
                    (tpl + ("service_account",), "wrong"), (tpl + ("volumes",), []),
                    (tpl + ("volumes", 0, "name"), "cloud-sql"),
                    (c + ("volume_mounts", 0, "name"), "cloud-sql"),
                    (c + ("image",), "wrong"), (c + ("command",), ["sh"]),
                    (c + ("args",), ["--danger"]), (c + ("volume_mounts",), []),
                    (c + ("env",), env + [{"name": "EXTRA", "value": "1"}]),
                    (c + ("env",), env + [secret("EXTRA", "other-secret")]),
                    (c + ("env", 0, "value_source", 0, "secret_key_ref", 0, "secret"), "wrong"),
                    (c + ("env", 1, "value_source", 0, "secret_key_ref", 0, "version"), "1")]:
    mutate(0, path, value)
for unknown in ({"run_execution_token": True}, {"template": [{"parallelism": True}]},
                {"template": [{"delay_execution": True}]},
                {"template": [{"template": [{"service_account": True}]}]},
                {"template": [{"template": [{"containers": [{"image": True}]}]}]}):
    candidate = copy.deepcopy(base)
    candidate["resource_changes"][0]["change"]["after_unknown"] = unknown
    assert check(candidate), unknown
# Provider plans may leave an unrelated Hosting URL unresolved, while the
# reader identity, mount and secret reference must remain known.
candidate = copy.deepcopy(base)
service_change = candidate["resource_changes"][3]["change"]
service_change["after"]["template"][0]["containers"][0]["env"].append({"name": "PACKS_URL"})
service_change["after_unknown"] = {"template": [{"volumes": [{"cloud_sql_instance": [{"instances": [False]}]}],
    "containers": [{"env": [{"value_source": [{"secret_key_ref": [{}]}]}, {"value": True}],
                    "volume_mounts": [{}]}]}]}
assert not check(candidate), check(candidate)
for mask in ({"template": [{"service_account": True}]},
             {"template": [{"volumes": True}]},
             {"template": [{"containers": [{"env": [{"value_source": True}]}]}]}):
    candidate = copy.deepcopy(base)
    candidate["resource_changes"][3]["change"]["after_unknown"] = mask
    assert check(candidate), mask
mutate(3, ("template", 0, "service_account"), "evil@example")
mutate(3, ("template", 0, "volumes", 0, "name"), "cloud-sql")
mutate(3, ("template", 0, "containers", 0, "volume_mounts", 0, "name"), "cloud-sql")
mutate(3, ("template", 0, "containers", 0, "env", 0, "value_source", 0, "secret_key_ref", 0, "secret"), "iyi-packs-writer-database-url")
assert check(base, {**flags, "database_ready": False})
for kind, template in (("google_cloud_run_v2_service", [{"service_account": "iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com"}]),
                       ("google_cloud_run_v2_job", [{"template": [{"service_account": "iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com"}]}])):
    foreign = resource(kind, kind + ".other", {"name": "iyi-other", "template": template})
    candidate = copy.deepcopy(base); candidate["resource_changes"].append(foreign)
    assert check(candidate)
    candidate = copy.deepcopy(base)
    foreign = copy.deepcopy(foreign)
    t = foreign["change"]["after"]["template"][0]
    identity = t["template"][0] if kind.endswith("job") else t
    identity["service_account"] = None
    candidate["resource_changes"].append(foreign)
    assert check(candidate)
    identity["service_account"] = "iyi-other@iyi-lang.iam.gserviceaccount.com"
    foreign["change"]["after_unknown"] = {"template": [{"template": [{"service_account": True}]}]} if kind.endswith("job") else {"template": [{"service_account": True}]}
    candidate = copy.deepcopy(base); candidate["resource_changes"].append(foreign)
    assert check(candidate)
# Google provider suppresses its 180s default, so either absent plan spelling
# means the HTTP target's documented three-minute default.
for default_deadline in (None, ""):
    candidate = copy.deepcopy(base)
    candidate["resource_changes"][1]["change"]["after"]["attempt_deadline"] = default_deadline
    assert not check(candidate), (default_deadline, check(candidate))
candidate = copy.deepcopy(base)
candidate["resource_changes"][1]["change"]["after_unknown"] = {"attempt_deadline": True}
assert check(candidate)
# The provider may leave scheduler-managed fields unknown while all target
# authorization and routing fields are known. Keep rejecting unknown boundaries.
candidate = copy.deepcopy(base)
candidate["resource_changes"][1]["change"]["after_unknown"] = {
    "http_target": [{"headers": True, "oauth_token": [{}], "oidc_token": []}],
    "retry_config": [{"max_backoff_duration": True, "max_doublings": True,
                      "max_retry_duration": True, "min_backoff_duration": True}],
    "state": True, "id": True,
}
assert not check(candidate), check(candidate)
for field in ("uri", "http_method", "oidc_token", "oauth_token", "body"):
    candidate = copy.deepcopy(base)
    candidate["resource_changes"][1]["change"]["after_unknown"] = {"http_target": [{field: True}]}
    assert check(candidate), field
candidate = copy.deepcopy(base)
candidate["resource_changes"][1]["change"]["after_unknown"] = {"retry_config": [{"retry_count": True}]}
assert check(candidate)
for path, value in [(("project",), "other"), (("region",), "other"), (("name",), "other"),
                    (("schedule",), "18 */6 * * *"), (("time_zone",), "UTC"), (("paused",), True),
                    (("attempt_deadline",), "120s"), (("attempt_deadline",), "30s"),
                    (("attempt_deadline",), "1800s"), (("retry_config", 0, "retry_count"), 2),
                    (("http_target", 0, "uri"), "https://other"), (("http_target", 0, "http_method"), "GET"),
                    (("http_target", 0, "oidc_token"), [{}]), (("http_target", 0, "body"), "e30="),
                    (("http_target", 0, "headers"), {"X-Override": "1"}), (("http_target", 0, "oauth_token", 0, "service_account_email"), "other"),
                    (("http_target", 0, "oauth_token", 0, "scope"), "other")]:
    mutate(1, path, value)
api = resource("google_project_service", 'google_project_service.iyi["cloudscheduler.googleapis.com"]',
               {"project": "iyi-lang", "service": "cloudscheduler.googleapis.com"})
candidate = {"resource_changes": [api]}
assert check(candidate, off)
print("Packs plan gate admission and rejection cases passed.")
