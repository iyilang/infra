#!/usr/bin/env python3
"""Exercise packs plan admission with valid and hostile plans."""
import copy
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("gate", Path(__file__).with_name("check-plan.py"))
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
flags = {"database_provision": True, "database_ready": True, "catalog_paused": False}
off = {"database_provision": False, "database_ready": False, "catalog_paused": False}
def plan(kind, address, values):
    return {"resource_changes": [{"mode": "managed", "type": kind, "address": address,
                                  "change": {"actions": ["create"], "after": values}}]}
def check(value, config=flags, newsletter=True):
    return gate.check(value, database_provision=newsletter, docs_public=False, packs_flags=config)
def reject_changes(original, changes):
    for path, bad in changes:
        candidate = copy.deepcopy(original)
        cursor = candidate["resource_changes"][0]["change"]["after"]
        for key in path[:-1]:
            cursor = cursor[key]
        cursor[path[-1]] = bad
        assert check(candidate), path


db = plan("google_sql_database", "google_sql_database.packs[0]", {"project": "iyi-lang", "instance": "iyi-newsletter", "name": "packs", "deletion_policy": "PREVENT"})
assert not check(db)
reject_changes(db, [((field,), "bad") for field in ("project", "instance", "name", "deletion_policy")])
candidate = copy.deepcopy(db)
candidate["resource_changes"][0]["address"] = "google_sql_database.other[0]"
assert check(candidate) and check(db, off) and check(db, flags, False)
for bad in ({"database_provision": False, "database_ready": True, "catalog_paused": False},
            {"database_provision": 1, "database_ready": False, "catalog_paused": False},
            {"database_provision": False, "database_ready": False},
            {**off, "extra": False}):
    assert check(db, bad)


def secret(name, value):
    return {"name": name, "value_source": [{"secret_key_ref": [{"secret": value, "version": "latest"}]}]}
volume = [{"name": "cloud-sql", "cloud_sql_instance": [{"instances": ["iyi-lang:us-central1:iyi-newsletter"]}]}]
mount = [{"name": "cloud-sql", "mount_path": "/cloudsql"}]
runtime = {"service_account": "iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com", "volumes": volume,
           "containers": [{"volume_mounts": mount, "env": [secret("DATABASE_URL", "iyi-packs-writer-database-url"), secret("GITHUB_TOKEN", "iyi-packs-github-token")]}]}
job = plan("google_cloud_run_v2_job", 'google_cloud_run_v2_job.jobs["iyi-packs-catalog"]', {"name": "iyi-packs-catalog", "project": "iyi-lang", "location": "us-central1", "template": [{"template": [runtime]}]})
assert not check(job) and check(job, off)
prefix = ("template", 0, "template", 0)
reject_changes(job, [(("project",), "other"), (("location",), "other"),
                     (("labels",), {"leak": "iyi-packs-github-token"}),
                     (prefix + ("service_account",), "other"),
                     (prefix + ("volumes", 0, "cloud_sql_instance", 0, "instances"), ["other"]),
                     (prefix + ("containers", 0, "volume_mounts", 0, "mount_path"), "/other"),
                     (prefix + ("containers", 0, "env", 0, "value_source", 0, "secret_key_ref", 0, "secret"), "other"),
                     (prefix + ("containers", 0, "env", 1, "value_source", 0, "secret_key_ref", 0, "version"), "1"),
                     (prefix + ("containers", 0, "env"), [])])
candidate = copy.deepcopy(job)
candidate["resource_changes"][0]["change"]["after_unknown"] = {"template": [{"template": [{"volumes": True}]}]}
assert check(candidate)
candidate = copy.deepcopy(job)
candidate["resource_changes"][0]["change"]["after_unknown"] = {"template": [{"template": [{"containers": [{"env": [{"name": True}, {}]}]}]}]}
assert check(candidate)
candidate = copy.deepcopy(job)
candidate["resource_changes"][0]["change"]["after_unknown"] = {"template": [{"template": [{"containers": [{"env": [{"value_source": True}, {}]}]}]}]}
assert check(candidate)
website = plan("google_cloud_run_v2_service", 'google_cloud_run_v2_service.services["iyi-packs"]', {"name": "iyi-packs", "template": [{"volumes": volume, "containers": [{"volume_mounts": mount, "env": [secret("DATABASE_URL", "iyi-packs-reader-database-url")]}]}]})
assert not check(website)
assert check(website, {**flags, "database_ready": False})
reject_changes(website, [(("template", 0, "containers", 0, "env", 0, "value_source", 0, "secret_key_ref", 0, "secret"), "iyi-packs-writer-database-url")])
foreign = plan("google_cloud_run_v2_service", 'google_cloud_run_v2_service.services["iyi-other"]', {"name": "iyi-other", "env": [secret("X", "iyi-packs-github-token")]})
assert check(foreign)

scheduler = plan("google_cloud_scheduler_job", "google_cloud_scheduler_job.packs_catalog[0]", {
    "project": "iyi-lang", "region": "us-central1", "name": "iyi-packs-catalog", "schedule": "17 */6 * * *", "time_zone": "Etc/UTC", "paused": False,
    "http_target": [{"uri": "https://run.googleapis.com/v2/projects/iyi-lang/locations/us-central1/jobs/iyi-packs-catalog:run", "http_method": "POST",
                     "oauth_token": [{"service_account_email": "iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com", "scope": "https://www.googleapis.com/auth/cloud-platform"}]}]})
assert not check(scheduler) and check(scheduler, off)
reject_changes(scheduler, [(("project",), "other"), (("region",), "other"), (("name",), "other"),
                           (("schedule",), "* * * *"), (("time_zone",), "UTC"), (("paused",), True),
                           (("http_target", 0, "uri"), "https://other"), (("http_target", 0, "http_method"), "GET"),
                           (("http_target", 0, "oidc_token"), [{}]), (("http_target", 0, "oauth_token", 0, "service_account_email"), "other"),
                           (("http_target", 0, "oauth_token", 0, "scope"), "other")])
candidate = copy.deepcopy(scheduler)
candidate["resource_changes"][0]["change"]["after_unknown"] = {"http_target": True}
assert check(candidate)
print("Packs plan gate admission and rejection cases passed.")
