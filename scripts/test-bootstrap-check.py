#!/usr/bin/env python3
"""Exercise --check against a local, read-only fake gcloud command."""

import json
import os
from pathlib import Path
import pty
import shlex
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bootstrap" / "bootstrap.sh"
MARKER = "managed-by: iyilang/infra bootstrap"
PROVIDER = "projects/477913052471/locations/global/workloadIdentityPools/iyi-github/providers/github"
LABELS = {"stack": "iyi", "managed_by": "iyi_infra"}
NEW_ACCOUNTS = ("iyi-try", "iyi-try-runner", "iyi-guides", "iyi-docs", "iyi-docs-worker", "iyi-docs-builder")
RUNTIME_EMAIL = "iyi-try-runner@iyi-lang.iam.gserviceaccount.com"
DOCS_EMAIL = "iyi-docs@iyi-lang.iam.gserviceaccount.com"
BUILDER = "serviceAccount:iyi-docs-builder@iyi-lang.iam.gserviceaccount.com"
WORKER = "serviceAccount:iyi-docs-worker@iyi-lang.iam.gserviceaccount.com"


def arguments(words):
    return dict(word[2:].split("=", 1) for word in words if word.startswith("--") and "=" in word)


def build_fixture():
    # Derive role permissions and expected bindings from the script's offline
    # preview, so this fixture follows the policy the operator actually checks.
    env = dict(os.environ, PATH="/usr/bin:/bin", IYI_BILLING_ACCOUNT="")
    preview = subprocess.run(["/bin/bash", str(SCRIPT), "--dry-run"], cwd=ROOT,
                             env=env, text=True, capture_output=True, check=True).stdout
    fixture = {"roles": {}, "policies": {}}
    for line in preview.splitlines():
        if not line.startswith("  + gcloud "):
            continue
        words = shlex.split(line)[2:]
        flags = arguments(words)
        if words[:3] == ["iam", "roles", "create"]:
            fixture["roles"][words[3]] = flags["permissions"].split(",")
        if words[:4] == ["iam", "workload-identity-pools", "providers", "create-oidc"]:
            fixture["condition"] = flags["attribute-condition"]
        if "add-iam-policy-binding" in words:
            index = words.index("add-iam-policy-binding")
            key = " ".join(words[:index]) + " " + words[index + 1]
            binding = {"role": flags["role"], "members": [flags["member"]]}
            if flags.get("condition", "").startswith("title="):
                binding["condition"] = {"expression": flags["condition"].split(",expression=", 1)[1]}
            fixture["policies"].setdefault(key, []).append(binding)
    expected = 'resource.name == "projects/_/buckets/iyi-iyi-lang-sum-staging-objects/objects/latest"'
    sum_key = "storage buckets gs://iyi-iyi-lang-sum-staging-objects"
    matching = [b for b in fixture["policies"][sum_key] if b["role"] == "roles/storage.objectUser"]
    assert matching == [{"role": "roles/storage.objectUser",
                         "members": ["serviceAccount:iyi-sum-sequencer@iyi-lang.iam.gserviceaccount.com"],
                         "condition": {"expression": expected}}], matching
    for permission in ("run.jobs.run", "run.executions.get", "run.executions.list", "cloudsql.users.get",
                       *(f"cloudscheduler.jobs.{verb}" for verb in ("create", "get", "list", "update", "pause", "enable")),
                       *(f"monitoring.{kind}.{verb}" for kind in ("alertPolicies", "uptimeCheckConfigs", "notificationChannels")
                         for verb in ("create", "get", "list", "update"))):
        assert permission in fixture["roles"]["iyiTerraformApply"]
    proxy_key = "storage buckets gs://iyi-iyi-lang-proxy-objects"
    assert {"role": "roles/storage.objectViewer",
            "members": ["serviceAccount:iyi-ingest@iyi-lang.iam.gserviceaccount.com"]} in fixture["policies"][proxy_key]
    newsletter_key = "secrets iyi-newsletter-resend-api-key"
    assert fixture["policies"][newsletter_key] == [{"role": "roles/secretmanager.secretAccessor",
        "members": ["serviceAccount:iyi-newsletter@iyi-lang.iam.gserviceaccount.com"]}]
    database_key = "secrets iyi-newsletter-database-url"
    assert sorted((b["role"], m) for b in fixture["policies"][database_key] for m in b["members"]) == sorted([
        ("roles/secretmanager.secretVersionAdder", "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"),
        ("roles/secretmanager.viewer", "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"),
        ("roles/secretmanager.secretAccessor", "serviceAccount:iyi-newsletter@iyi-lang.iam.gserviceaccount.com"),
    ]), fixture["policies"][database_key]
    cloudsql = [b for b in fixture["policies"]["projects iyi-lang"] if b["role"] == "roles/cloudsql.client"]
    sql_expression = "resource.name == 'projects/iyi-lang/instances/iyi-newsletter' && resource.service == 'sqladmin.googleapis.com'"
    assert sorted((m, b["condition"]["expression"]) for b in cloudsql for m in b["members"]) == sorted(
        (f"serviceAccount:{name}@iyi-lang.iam.gserviceaccount.com", sql_expression)
        for name in ("iyi-newsletter", "iyi-packs", "iyi-packs-catalog", "iyi-docs", "iyi-docs-worker")
    ), cloudsql
    invoker = [b for b in fixture["policies"]["projects iyi-lang"] if b["role"] == "roles/run.invoker"]
    assert invoker == [{"role": "roles/run.invoker",
                        "members": ["serviceAccount:iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com"],
                        "condition": {"expression": "resource.service == 'run.googleapis.com' && resource.name == 'projects/iyi-lang/locations/us-central1/jobs/iyi-packs-catalog'"}}], invoker
    deployer = "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"
    for name, runtime, adder in (
        ("writer-database-url", "iyi-packs-catalog", True),
        ("reader-database-url", "iyi-packs", True),
        ("github-token", "iyi-packs-catalog", False),
    ):
        grants = [("roles/secretmanager.viewer", deployer),
                  ("roles/secretmanager.secretAccessor", f"serviceAccount:{runtime}@iyi-lang.iam.gserviceaccount.com")]
        if adder:
            grants.append(("roles/secretmanager.secretVersionAdder", deployer))
        actual = fixture["policies"][f"secrets iyi-packs-{name}"]
        assert sorted((b["role"], m) for b in actual for m in b["members"]) == sorted(grants), actual
    catalog_account = fixture["policies"]["iam service-accounts iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com"]
    assert catalog_account == [{"role": "roles/iam.serviceAccountUser", "members": [deployer]}], catalog_account
    sql_role = fixture["roles"]["iyiNewsletterSqlInstance"]
    assert set(sql_role) == {"cloudsql.instances.update"}
    assert not any(p.startswith("cloudsql.") for p in fixture["roles"]["iyiTerraformPlanRead"])
    assert not any(p in fixture["roles"]["iyiTerraformApply"] for p in sql_role)
    scoped = [b for b in fixture["policies"]["projects iyi-lang"]
              if b["role"] == "projects/iyi-lang/roles/iyiNewsletterSqlInstance"]
    assert scoped == [{"role": "projects/iyi-lang/roles/iyiNewsletterSqlInstance",
                       "members": ["serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"],
                       "condition": {"expression": "resource.name == 'projects/iyi-lang/instances/iyi-newsletter' && resource.service == 'sqladmin.googleapis.com'"}}]
    for name in NEW_ACCOUNTS:
        email = f"{name}@iyi-lang.iam.gserviceaccount.com"
        key = f"iam service-accounts {email}"
        expected = [{"role": "roles/iam.serviceAccountUser", "members": [deployer]}]
        if name == "iyi-docs-worker":
            expected.append({"role": "roles/iam.serviceAccountTokenCreator",
                             "members": ["serviceAccount:service-477913052471@gcp-sa-cloudscheduler.iam.gserviceaccount.com"]})
        assert fixture["policies"][key] == expected, fixture["policies"][key]
    assert not any(BUILDER in binding["members"]
                   for bindings in fixture["policies"].values() for binding in bindings)
    docs_bucket = fixture["policies"]["storage buckets gs://iyi-iyi-lang-docs-objects"]
    def grant(role, member, condition=None):
        binding = {"role": role, "members": [member]}
        if condition is not None:
            binding["condition"] = {"expression": condition}
        return binding
    pr = ("principalSet://iam.googleapis.com/projects/477913052471/locations/global/"
          "workloadIdentityPools/iyi-github/attribute.repo_event/iyilang/infra:pull_request")
    assert docs_bucket == [
        grant("projects/iyi-lang/roles/iyiTerraformBucketRead", deployer),
        grant("projects/iyi-lang/roles/iyiTerraformBucketRead", pr),
        grant("roles/storage.objectViewer", deployer),
        grant("roles/storage.objectCreator", deployer, 'resource.name.startsWith("projects/_/buckets/iyi-iyi-lang-docs-objects/objects/attest/")'),
        grant("roles/storage.objectViewer", "serviceAccount:iyi-docs@iyi-lang.iam.gserviceaccount.com"),
        grant("roles/storage.objectViewer", WORKER),
        grant("roles/storage.objectCreator", WORKER,
              'resource.name.startsWith("projects/_/buckets/iyi-iyi-lang-docs-objects/objects/index/") || resource.name.startsWith("projects/_/buckets/iyi-iyi-lang-docs-objects/objects/exports/") || resource.name.startsWith("projects/_/buckets/iyi-iyi-lang-docs-objects/objects/builds/")'),
        grant("roles/storage.objectUser", WORKER, 'resource.name == "projects/_/buckets/iyi-iyi-lang-docs-objects/objects/current"'),
    ], docs_bucket
    for secret, runtime in (("iyi-docs-worker-database-url", WORKER),
                            ("iyi-docs-database-url", "serviceAccount:iyi-docs@iyi-lang.iam.gserviceaccount.com")):
        assert fixture["policies"][f"secrets {secret}"] == [
            grant("roles/secretmanager.viewer", deployer),
            grant("roles/secretmanager.secretVersionAdder", deployer),
            grant("projects/iyi-lang/roles/iyiTerraformSecretRead", pr),
            grant("roles/secretmanager.secretAccessor", runtime),
        ]
    return fixture


def fake_gcloud(words):
    state = json.loads(Path(os.environ["IYI_FAKE_STATE"]).read_text())
    scenario = os.environ["IYI_FAKE_SCENARIO"]
    if words[:2] == ["config", "list"]:
        result = {"auth": "not an object"} if scenario == "malformed-config" else {}
    elif words[:2] == ["auth", "list"]:
        print("operator@example.test")
        return
    elif words[:2] == ["auth", "print-access-token"]:
        print("local-fake-token")
        return
    elif words[:2] == ["projects", "describe"]:
        print("477913052471")
        return
    elif words[:2] == ["projects", "get-ancestors"]:
        if scenario == "ancestors-unreadable":
            print("PERMISSION_DENIED", file=sys.stderr)
            raise SystemExit(1)
        result = "invalid" if scenario == "ancestors-malformed" else [
            {"resourceId": {"type": "project", "id": "iyi-lang"}},
            {"resourceId": {"type": "folder", "id": "123"}},
            {"resourceId": {"type": "organization", "id": "456"}}]
    elif words[:2] == ["services", "list"]:
        print("\n".join(["iam.googleapis.com", "iamcredentials.googleapis.com", "sts.googleapis.com",
                         "cloudresourcemanager.googleapis.com", "artifactregistry.googleapis.com",
                         "secretmanager.googleapis.com", "storage.googleapis.com", "billingbudgets.googleapis.com",
                         "cloudbilling.googleapis.com", "sqladmin.googleapis.com", "cloudscheduler.googleapis.com"]))
        return
    elif words[:3] == ["billing", "projects", "describe"]:
        account = "XYZ999-XYZ999-XYZ999" if scenario == "billing-other-account" else "ABC123-DEF456-ABC123"
        result = {"billingEnabled": scenario != "billing-disabled", "billingAccountName": f"billingAccounts/{account}"}
    elif words[:4] == ["iam", "service-accounts", "keys", "list"]:
        keyed = ((scenario == "user-managed-key" and
                  "--iam-account=iyi-try-runner@iyi-lang.iam.gserviceaccount.com" in words) or
                 (scenario == "docs-user-managed-key" and f"--iam-account={DOCS_EMAIL}" in words) or
                 (scenario == "builder-user-managed-key" and
                  "--iam-account=iyi-docs-builder@iyi-lang.iam.gserviceaccount.com" in words))
        result = [{"name": "projects/iyi-lang/serviceAccounts/x/keys/y"}] if keyed else []
    elif words[:3] == ["billing", "budgets", "list"]:
        result = [{"displayName": "iyi-lang monthly alert", "budgetFilter": {"projects": ["projects/477913052471"]},
                   "amount": {"specifiedAmount": {"currencyCode": "USD", "units": "200"}},
                   "thresholdRules": [{"thresholdPercent": x} for x in (0.5, 0.9, 1)]}]
    elif words[:3] == ["iam", "workload-identity-pools", "describe"]:
        result = {"description": MARKER, "state": "ACTIVE"}
    elif words[:4] == ["iam", "workload-identity-pools", "providers", "list"]:
        result = [{"name": PROVIDER, "state": "ACTIVE"}]
    elif words[:4] == ["iam", "workload-identity-pools", "providers", "describe"]:
        result = {"description": MARKER, "state": "ACTIVE", "oidc": {"issuerUri": "https://token.actions.githubusercontent.com"},
                  "attributeCondition": state["condition"], "attributeMapping": {
                      "google.subject": "assertion.sub", "attribute.repository": "assertion.repository",
                      "attribute.repo_event": "assertion.repository + ':' + assertion.event_name"}}
    elif words[:3] == ["iam", "service-accounts", "describe"]:
        if scenario == "missing-new-accounts" and words[3].split("@", 1)[0] in NEW_ACCOUNTS:
            print("ERROR: NOT_FOUND 404: service account not found", file=sys.stderr)
            raise SystemExit(1)
        result = {"description": MARKER}
    elif words[:3] == ["storage", "buckets", "describe"]:
        result = {"projectNumber": "477913052471", "location": "US-CENTRAL1", "labels": LABELS,
                  "iamConfiguration": {"uniformBucketLevelAccess": {"enabled": True},
                                       "publicAccessPrevention": "enforced"}, "versioning": {"enabled": True}}
    elif words[:3] == ["artifacts", "repositories", "describe"]:
        if scenario == "registry-permission-denied":
            print("ERROR: PERMISSION_DENIED 403: repository not found or forbidden", file=sys.stderr)
            raise SystemExit(1)
        if scenario == "registry-not-found":
            print("ERROR: NOT_FOUND 404: repository not found", file=sys.stderr)
            raise SystemExit(1)
        if scenario == "registry-stdout-banner":
            print("Encryption: Google-managed key")
        labels = dict(LABELS)
        if scenario == "wrong-label":
            labels["managed_by"] = "someone_else"
        result = {"format": "MAVEN" if scenario == "wrong-format" else "DOCKER", "labels": labels,
                  "cleanupPolicyDryRun": False, "cleanupPolicies": {
                      "retain-recent-images": {"action": "KEEP", "mostRecentVersions": {"keepCount": 5}},
                      "remove-older-images": {"action": "DELETE", "condition": {"olderThan": "2592000s"}}}}
        if scenario == "registry-cleanup-absent":
            result["cleanupPolicies"] = {}
        print("Encryption: Google-managed key\nRepository Size: 0.000MB", file=sys.stderr)
    elif words[:2] == ["secrets", "describe"]:
        result = {"labels": LABELS}
    elif words[:3] == ["iam", "roles", "describe"]:
        result = {"description": MARKER, "stage": "GA", "includedPermissions": state["roles"][words[3]]}
        if scenario == "legacy-apply-role" and words[3] == "iyiTerraformApply":
            result["includedPermissions"] = [p for p in result["includedPermissions"]
                                             if p not in ("run.jobs.run", "run.executions.get", "run.executions.list")]
    elif "get-iam-policy" in words:
        index = words.index("get-iam-policy")
        key = " ".join(words[:index]) + " " + words[index + 1]
        if scenario in ("unconditional-sum-writer", "wrong-sum-condition"):
            for binding in state["policies"].get(key, []):
                if binding["role"] == "roles/storage.objectUser":
                    if scenario == "unconditional-sum-writer":
                        binding.pop("condition")
                    else:
                        binding["condition"]["expression"] += " && false"
        bindings = state["policies"].get(key, [])
        if scenario == "ancestor-policy-unreadable" and key == "resource-manager folders 123":
            print("PERMISSION_DENIED", file=sys.stderr)
            raise SystemExit(1)
        if scenario == "docs-worker-unconditional" and key == "storage buckets gs://iyi-iyi-lang-docs-objects":
            bindings = bindings + [{"role": "roles/storage.objectCreator", "members": [WORKER]}]
        if scenario == "docs-bucket-outsider" and key == "storage buckets gs://iyi-iyi-lang-docs-objects":
            bindings = bindings + [{"role": "roles/storage.objectAdmin", "members": ["user:attacker@example.test"]}]
        if scenario == "docs-web-bucket-writer" and key == "storage buckets gs://iyi-iyi-lang-docs-objects":
            bindings = bindings + [{"role": "roles/storage.objectCreator", "members": [f"serviceAccount:{DOCS_EMAIL}"]}]
        if scenario == "docs-web-worker-secret" and key == "secrets iyi-docs-worker-database-url":
            bindings = bindings + [{"role": "roles/secretmanager.secretAccessor", "members": [f"serviceAccount:{DOCS_EMAIL}"]}]
        if scenario in ("docs-service-outsider", "docs-worker-service-outsider") and key == (
            "run services iyi-docs-builder-c" if scenario == "docs-service-outsider" else "run services iyi-docs-worker-b"
        ):
            bindings = bindings + [{"role": "roles/run.invoker", "members": ["user:attacker@example.test"]}]
        if scenario == "builder-project-grant" and key == "projects iyi-lang":
            bindings = bindings + [{"role": "roles/viewer", "members": [BUILDER]}]
        if scenario == "builder-bucket-grant" and key == "storage buckets gs://iyi-iyi-lang-docs-objects":
            bindings = bindings + [{"role": "roles/storage.objectViewer", "members": [BUILDER]}]
        if scenario == "builder-ancestor-grant" and key == "resource-manager folders 123":
            bindings = bindings + [{"role": "roles/viewer", "members": [BUILDER]}]
        if scenario == "builder-secret-grant" and key == "secrets iyi-docs-database-url":
            bindings = bindings + [{"role": "roles/secretmanager.secretAccessor", "members": [BUILDER]}]
        if scenario == "worker-extra-token-creator" and key == "iam service-accounts iyi-docs-worker@iyi-lang.iam.gserviceaccount.com":
            bindings = bindings + [{"role": "roles/iam.serviceAccountTokenCreator", "members": ["user:attacker@example.test"]}]
        if scenario == "account-extra-grant" and key == "iam service-accounts iyi-try-runner@iyi-lang.iam.gserviceaccount.com":
            bindings = bindings + [{"role": "roles/iam.serviceAccountTokenCreator", "members": ["user:attacker@example.test"]}]
        if scenario == "project-runtime-role" and key == "projects iyi-lang":
            bindings = bindings + [{"role": "roles/run.invoker", "members": ["serviceAccount:iyi-try-runner@iyi-lang.iam.gserviceaccount.com"]}]
        if scenario == "newsletter-unscoped-role" and key == "projects iyi-lang":
            bindings = bindings + [{"role": "roles/cloudsql.client", "members": ["serviceAccount:iyi-newsletter@iyi-lang.iam.gserviceaccount.com"]}]
        if scenario in ("packs-unscoped-sql", "catalog-unscoped-invoker", "catalog-wrong-job") and key == "projects iyi-lang":
            member = ("iyi-packs" if scenario == "packs-unscoped-sql" else "iyi-packs-catalog")
            role = "roles/cloudsql.client" if scenario == "packs-unscoped-sql" else "roles/run.invoker"
            extra = {"role": role, "members": [f"serviceAccount:{member}@iyi-lang.iam.gserviceaccount.com"]}
            if scenario == "catalog-wrong-job":
                extra["condition"] = {"expression": "resource.service == 'run.googleapis.com' && resource.name == 'projects/iyi-lang/locations/us-east1/jobs/iyi-packs-catalog'"}
            bindings = bindings + [extra]
        if scenario == "docs-extra-grant" and key == f"iam service-accounts {DOCS_EMAIL}":
            bindings = bindings + [{"role": "roles/iam.serviceAccountTokenCreator", "members": ["user:attacker@example.test"]}]
        if scenario == "docs-project-runtime-role" and key == "projects iyi-lang":
            bindings = bindings + [{"role": "roles/run.invoker", "members": [f"serviceAccount:{DOCS_EMAIL}"]}]
        result = {"bindings": [{"role": "roles/owner", "members": "not an array"}]} if scenario == "malformed-policy" else {"bindings": bindings}
    else:
        raise SystemExit(f"fake gcloud rejected non-read or unknown command: {words!r}")
    if scenario == "all-warnings":
        print("WARNING: fake diagnostic on stderr", file=sys.stderr)
    print(json.dumps(result))


def run_check(fake_dir, scenario):
    env = dict(os.environ, PATH=f"{fake_dir}:/usr/bin:/bin",
               IYI_BILLING_ACCOUNT="ABC123-DEF456-ABC123", IYI_FAKE_SCENARIO=scenario,
               IYI_FAKE_STATE=str(Path(fake_dir) / "state.json"))
    for name in ("GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_OAUTH_ACCESS_TOKEN", "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
                 "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT", "CLOUDSDK_AUTH_ACCESS_TOKEN", "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE",
                 "CLOUDSDK_AUTH_DISABLE_CREDENTIALS", "CLOUDSDK_CORE_ACCOUNT", "CI", "GITHUB_ACTIONS"):
        env.pop(name, None)
    return subprocess.run(["/bin/bash", str(SCRIPT), "--check"], cwd=ROOT, env=env, text=True, capture_output=True)


def run_apply(fake_dir, scenario, *extra):
    # apply refuses a non-interactive session, so a pseudo-terminal stands in for the human.
    primary, secondary = pty.openpty()
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("CLOUDSDK_", "GOOGLE_")) and name not in ("CI", "GITHUB_ACTIONS")}
    env.update(PATH=f"{fake_dir}:/usr/bin:/bin", IYI_BILLING_ACCOUNT="ABC123-DEF456-ABC123",
               IYI_FAKE_SCENARIO=scenario, IYI_FAKE_STATE=str(Path(fake_dir) / "state.json"))
    process = subprocess.Popen(["/bin/bash", str(SCRIPT), "--apply", *extra], cwd=ROOT, env=env,
                               stdin=secondary, stdout=secondary, stderr=secondary, close_fds=True)
    os.close(secondary)
    chunks = []
    while True:
        try:
            chunk = os.read(primary, 4096)
        except OSError:
            break
        if not chunk:
            break
        chunks.append(chunk)
    os.close(primary)
    return process.wait(), b"".join(chunks).decode(errors="replace")


def main():
    with tempfile.TemporaryDirectory(prefix="iyi-bootstrap-check-") as directory:
        fake = Path(directory) / "gcloud"
        fake.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(__file__)} --fake-gcloud \"$@\"\n")
        fake.chmod(0o755)
        (Path(directory) / "state.json").write_text(json.dumps(build_fixture()))
        for scenario in ("registry-warning", "all-warnings"):
            result = run_check(directory, scenario)
            if result.returncode != 0:
                raise AssertionError(f"{scenario}: expected a clean check, got exit {result.returncode}\n{result.stderr}\n{result.stdout}")
            if "Bootstrap check: all required resources are present and compatible." not in result.stdout:
                raise AssertionError(f"{scenario}: missing clean summary")
        result = run_check(directory, "ancestors-unreadable")
        if result.returncode == 0 or "inherited grants: unproven (could not read)" not in result.stderr:
            raise AssertionError(f"unreadable ancestors were accepted: {result.stdout}\n{result.stderr}")
        result = run_check(directory, "missing-new-accounts")
        if result.returncode == 0:
            raise AssertionError("missing new runtime accounts were accepted")
        for name in NEW_ACCOUNTS:
            expected = f"service account {name}@iyi-lang.iam.gserviceaccount.com: ABSENT"
            if expected not in result.stdout + result.stderr:
                raise AssertionError(f"missing account not reported: {expected}\n{result.stderr}\n{result.stdout}")
        for scenario, expected in (
            ("ancestors-malformed", "inherited grants: unproven (invalid inventory)"),
            ("ancestor-policy-unreadable", "inherited grants: unproven (could not read)"),
            ("docs-worker-unconditional", f"unexpected direct IAM binding on gs://iyi-iyi-lang-docs-objects: {WORKER} roles/storage.objectCreator"),
            ("docs-bucket-outsider", "unexpected direct IAM binding on gs://iyi-iyi-lang-docs-objects: user:attacker@example.test roles/storage.objectAdmin"),
            ("docs-web-bucket-writer", f"unexpected direct IAM binding on gs://iyi-iyi-lang-docs-objects: serviceAccount:{DOCS_EMAIL} roles/storage.objectCreator"),
            ("docs-web-worker-secret", f"unexpected direct IAM binding on iyi-docs-worker-database-url: serviceAccount:{DOCS_EMAIL} roles/secretmanager.secretAccessor"),
            ("docs-service-outsider", "unexpected direct IAM binding on iyi-docs-builder-c: user:attacker@example.test roles/run.invoker"),
            ("docs-worker-service-outsider", "unexpected direct IAM binding on iyi-docs-worker-b: user:attacker@example.test roles/run.invoker"),
            ("billing-other-account", "DRIFT: the supplied billing account"),
            ("billing-disabled", "DRIFT: the supplied billing account"),
            ("account-extra-grant", f"DRIFT: service account {RUNTIME_EMAIL} grants access beyond"),
            ("project-runtime-role", "DRIFT: project iyi-lang grants a project role to a runtime account"),
            ("docs-extra-grant", f"DRIFT: service account {DOCS_EMAIL} grants access beyond"),
            ("docs-project-runtime-role", "DRIFT: project iyi-lang grants a project role to a runtime account"),
            ("builder-project-grant", "builder service account has a binding on project IAM policy on iyi-lang"),
            ("builder-bucket-grant", "builder service account has a binding on IAM policy on bucket gs://iyi-iyi-lang-docs-objects"),
            ("builder-ancestor-grant", "builder service account has a binding on ancestor folder 123"),
            ("builder-secret-grant", "builder service account has a binding on IAM policy on secret iyi-docs-database-url"),
            ("builder-user-managed-key", "service account iyi-docs-builder@iyi-lang.iam.gserviceaccount.com has a user-managed key"),
            ("worker-extra-token-creator", "service account iyi-docs-worker@iyi-lang.iam.gserviceaccount.com grants access beyond"),
            ("docs-user-managed-key", f"DRIFT: service account {DOCS_EMAIL} has a user-managed key"),
            ("newsletter-unscoped-role", "DRIFT: project iyi-lang grants a project role to a runtime account"),
            ("packs-unscoped-sql", "DRIFT: project iyi-lang grants a project role to a runtime account"),
            ("catalog-unscoped-invoker", "DRIFT: project iyi-lang grants a project role to a runtime account"),
            ("catalog-wrong-job", "DRIFT: project iyi-lang grants a project role to a runtime account"),
            ("user-managed-key", f"DRIFT: service account {RUNTIME_EMAIL} has a user-managed key"),
        ):
            result = run_check(directory, scenario)
            output = result.stdout + result.stderr
            if result.returncode == 0 or expected not in output:
                raise AssertionError(f"{scenario}: accepted drift or omitted its message\n{output}")
            if "ABC123-DEF456-ABC123" in output or "XYZ999-XYZ999-XYZ999" in output:
                raise AssertionError(f"{scenario}: printed a billing account ID\n{output}")
        if "--check-only" not in sys.argv[1:]:
            code, output = run_apply(directory, "registry-warning")
            if code != 0 or "Repository variables" not in output or "fake gcloud rejected" in output:
                raise AssertionError(f"converged apply made a write or failed (exit {code})\n{output}")
            code, output = run_apply(directory, "registry-cleanup-absent")
            if code == 0 or "--activate-registry-cleanup" not in output or "fake gcloud rejected" in output:
                raise AssertionError(f"apply activated registry cleanup without the flag (exit {code})\n{output}")
            code, output = run_apply(directory, "registry-cleanup-absent", "--activate-registry-cleanup")
            if code == 0 or "fake gcloud rejected" not in output or "set-cleanup-policies" not in output:
                raise AssertionError(f"flagged apply did not reach the reviewed activation (exit {code})\n{output}")
        for scenario in ("wrong-format", "wrong-label"):
            result = run_check(directory, scenario)
            if result.returncode == 0 or "wrong format or ownership labels" not in result.stderr:
                raise AssertionError(f"{scenario}: registry drift was accepted\n{result.stderr}\n{result.stdout}")
        for scenario in ("unconditional-sum-writer", "wrong-sum-condition"):
            result = run_check(directory, scenario)
            if result.returncode == 0 or "Binding roles/storage.objectUser on bucket gs://iyi-iyi-lang-sum-staging-objects" not in result.stdout:
                raise AssertionError(f"{scenario}: accepted missing or incorrect condition\n{result.stderr}\n{result.stdout}")
        result = run_check(directory, "legacy-apply-role")
        if result.returncode == 0 or "custom role iyiTerraformApply needs additional permissions" not in result.stderr:
            raise AssertionError(f"legacy role: failed to identify required update\n{result.stderr}\n{result.stdout}")
        for scenario, expected in (
            ("malformed-config", "UNREADABLE (invalid auth section)"),
            ("malformed-policy", "UNREADABLE (invalid IAM policy bindings)"),
            ("registry-stdout-banner", "UNREADABLE (expected a single JSON object)"),
            ("registry-permission-denied", "UNREADABLE (authorization or authentication error)"),
            ("registry-not-found", "Artifact Registry repository iyi: ABSENT"),
        ):
            result = run_check(directory, scenario)
            if result.returncode == 0 or expected not in result.stderr + result.stdout:
                raise AssertionError(f"{scenario}: failed to reject or classify the response\n{result.stderr}\n{result.stdout}")
            if "Bootstrap check: all required resources are present and compatible." in result.stdout:
                raise AssertionError(f"{scenario}: failed check claimed success")
    print("Bootstrap check accepts stderr diagnostics and rejects wrong registry format and ownership labels.")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--fake-gcloud":
        fake_gcloud(sys.argv[2:])
    else:
        main()
