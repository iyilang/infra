#!/usr/bin/env python3
"""Exercise Docs release and rollback without cloud writes."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urlsplit

from docs_test_support import install_dns_fixture

ROOT = Path(__file__).resolve().parent.parent
ORIGIN = "https://iyi-docs-example-uc.a.run.app"
HOSTS = {"iyi-docs-example-uc.a.run.app", "iyi-docs.web.app", "iyi-docs.firebaseapp.com", "docs.iyi.dev"}

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    calls = tmp / "calls"
    iam_state = tmp / "iam-state.json"
    initial_policy = {"bindings": [
        {"role": "roles/run.invoker", "members": [
            "allUsers", "allAuthenticatedUsers",
            "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com",
            "serviceAccount:docs-proof@iyi-lang.iam.gserviceaccount.com"]},
        {"role": "roles/run.invoker", "members": ["allUsers"],
         "condition": {"title": "conditional", "expression": "true"}},
        {"role": "roles/run.invoker", "members": ["serviceAccount:docs-proof@iyi-lang.iam.gserviceaccount.com"],
         "condition": {"title": "proof-condition", "expression": "true"}},
        {"role": "roles/run.viewer", "members": ["user:reader@example.test"]},
    ]}
    fake = bin_dir / "fake"
    fake.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
from urllib.parse import urlsplit
name, args = Path(sys.argv[0]).name, sys.argv[1:]
with Path(os.environ["CALLS"]).open("a", encoding="utf-8") as out:
    out.write(json.dumps([name, *args]) + "\\n")
if name == "gcloud":
    if args[:2] == ["auth", "print-access-token"]: print("domain-test-token"); sys.exit(0)
    if args[:3] == ["run", "services", "get-iam-policy"]:
        state_path = Path(os.environ["IAM_STATE"])
        state = json.loads(state_path.read_text())
        state["reads"] += 1
        state_path.write_text(json.dumps(state))
        if os.environ.get("IAM_READ_FAIL") == "true" or (state["reads"] > 1 and os.environ.get("IAM_REREAD_FAIL") == "true"): sys.exit(1)
        if os.environ.get("IAM_INVALID") == "true": print("not json"); sys.exit(0)
        print(json.dumps(state["policy"])); sys.exit(0)
    if args[:3] == ["run", "services", "remove-iam-policy-binding"]:
        if args[3] != "iyi-docs" or "--role=roles/run.invoker" not in args or "--all" not in args: sys.exit(2)
        principal = next((arg.split("=", 1)[1] for arg in args if arg.startswith("--member=")), "")
        revoke_failed = os.environ.get("IAM_REVOKE_FAIL") == principal
        if revoke_failed and os.environ.get("IAM_FAILED_REMOVES") != "true": sys.exit(1)
        path = Path(os.environ["IAM_STATE"])
        state = json.loads(path.read_text())
        for binding in state["policy"]["bindings"]:
            if binding["role"] == "roles/run.invoker" and os.environ.get("IAM_RETAIN") != principal:
                binding["members"] = [m for m in binding["members"] if m != principal]
                if os.environ.get("IAM_DROP_PROOF") == "true":
                    binding["members"] = [m for m in binding["members"] if not m.startswith("serviceAccount:docs-proof@")]
        if os.environ.get("IAM_DROP_CONDITION") == "true":
            state["policy"]["bindings"] = [b for b in state["policy"]["bindings"]
                                           if b.get("condition", {}).get("title") != "proof-condition"]
        path.write_text(json.dumps(state)); sys.exit(1 if revoke_failed else 0)
    if args[:3] == ["run", "services", "update"] and os.environ.get("FAIL_CLOSE") == "true": sys.exit(1)
    if args[:3] == ["run", "services", "describe"]: print("https://iyi-docs-example-uc.a.run.app")
    sys.exit(0)
if name == "npx":
    if "hosting:sites:list" in args:
        print(json.dumps({"status": "success", "result": {"sites": [{"name": "projects/iyi-lang/sites/" + s} for s in ("iyi-docs", "iyi-try", "iyi-guides")]}}))
    if "deploy" in args and "hosting/docs.firebase.json" in args and os.environ.get("FAIL_DOCS") == "true": sys.exit(1)
    if "deploy" in args and "hosting/docs-private.firebase.json" in args and os.environ.get("FAIL_WITHDRAW") == "true": sys.exit(1)
    sys.exit(0)
if name == "curl":
    host = urlsplit(args[-1]).hostname
    if host == "firebasehosting.googleapis.com":
        if sys.stdin.read() != 'header = "Authorization: Bearer domain-test-token"\\n': sys.exit(2)
        if os.environ.get("DOMAIN_API_FAIL") == "true": sys.exit(1)
        print(json.dumps({"name": "projects/iyi-lang/sites/iyi-docs/customDomains/docs.iyi.dev",
                          "hostState": os.environ.get("HOST_STATE", "HOST_ACTIVE")}))
        sys.exit(0)
    if host == os.environ.get("FAIL_HOST"): sys.exit(60)
    status = 403 if host.endswith(".run.app") else 404
    if host == os.environ.get("OPEN_HOST"): status = 200
    if host == os.environ.get("REDIRECT_HOST"): status = 302
    age = "Age: 5\\r\\n" if host == os.environ.get("CACHED_HOST") else ""
    Path(args[args.index("--dump-header") + 1]).write_text("HTTP/1.1 " + str(status) + " Status\\r\\n" + age + "\\r\\n")
    Path(args[args.index("--output") + 1]).write_text("denied")
    print(status, end="")
    sys.exit(0)
sys.exit(2)
''', encoding="utf-8")
    fake.chmod(0o755)
    for name in ("gcloud", "npx", "curl"):
        (bin_dir / name).symlink_to(fake)
    env = os.environ | install_dns_fixture(tmp) | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "CALLS": str(calls),
        "IYI_FIREBASE_CLI": "npx",
        "IAM_STATE": str(iam_state),
        "RUNNER_TEMP": str(tmp), "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra",
        "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ID": "42",
        "IYI_PROJECT_ID": "iyi-lang", "IYI_DOCS_PUBLIC": "true", "TF_VAR_docs_accounts_ready": "true",
        "IYI_TRY_PUBLIC": "true", "TF_VAR_try_accounts_ready": "true", "TF_VAR_custom_domains_enabled": "false",
        "TF_VAR_service_images": json.dumps({"iyi-docs": "docs", "iyi-try": "try", "iyi-guides": "guides"}),
        "IYI_DOCS_PROOF_URL": ORIGIN,
    }

    def run(script, **overrides):
        calls.write_text("", encoding="utf-8")
        iam_state.write_text(json.dumps({"policy": initial_policy, "reads": 0}), encoding="utf-8")
        result = subprocess.run(["bash", str(ROOT / "scripts" / script)], cwd=ROOT, env=env | overrides,
                                capture_output=True, text=True)
        return result, [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]

    # A Docs failure cannot prevent the independent Try and Guides release.
    shared, shared_calls = run("deploy.sh", FAIL_DOCS="true")
    assert shared.returncode == 0, (shared.stderr, shared_calls)
    assert any("hosting/guides.firebase.json" in call and "deploy" in call for call in shared_calls), shared_calls
    assert any("hosting/try-public.firebase.json" in call and "deploy" in call for call in shared_calls), shared_calls
    assert not any("hosting/docs.firebase.json" in call for call in shared_calls), shared_calls

    deployed, deploy_calls = run("deploy-docs.sh")
    assert deployed.returncode == 0, (deployed.stderr, deploy_calls)
    assert any("hosting/docs.firebase.json" in call and "deploy" in call for call in deploy_calls), deploy_calls
    assert not any("iyi-try" in " ".join(call) or "iyi-guides" in " ".join(call) for call in deploy_calls), deploy_calls
    failed, _ = run("deploy-docs.sh", FAIL_DOCS="true")
    assert failed.returncode != 0, "Docs Hosting failure was hidden"
    for overrides in ({"IYI_DOCS_PUBLIC": "false"}, {"TF_VAR_docs_accounts_ready": "false"},
                      {"TF_VAR_service_images": "{}"}, {"IYI_PROJECT_ID": "other"}):
        failed, log = run("deploy-docs.sh", **overrides)
        assert failed.returncode != 0 and not log, (overrides, failed.stderr, log)

    rolled_back, rollback_calls = run("rollback-docs.sh")
    assert rolled_back.returncode == 0, (rolled_back.stderr, rollback_calls)
    assert any(call[:4] == ["gcloud", "run", "services", "update"] and "iyi-docs" in call and
               "--invoker-iam-check" in call for call in rollback_calls), rollback_calls
    assert any("hosting/docs-private.firebase.json" in call and "deploy" in call for call in rollback_calls), rollback_calls
    reads = [call for call in rollback_calls if call[:4] == ["gcloud", "run", "services", "get-iam-policy"]]
    removals = [call for call in rollback_calls if call[:4] == ["gcloud", "run", "services", "remove-iam-policy-binding"]]
    assert len(reads) == 2, rollback_calls
    assert {next(arg for arg in call if arg.startswith("--member=")) for call in removals} == {
        "--member=allUsers", "--member=allAuthenticatedUsers"}, removals
    assert all(call[4] == "iyi-docs" and "--project=iyi-lang" in call and "--region=us-central1" in call and
               "--role=roles/run.invoker" in call and "--all" in call for call in removals), removals
    after_policy = json.loads(iam_state.read_text(encoding="utf-8"))["policy"]
    invokers = {member for binding in after_policy["bindings"] if binding["role"] == "roles/run.invoker"
                for member in binding["members"]}
    assert not ({"allUsers", "allAuthenticatedUsers"} & invokers), ("broad invoker survived rollback", invokers)
    assert {"serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com",
            "serviceAccount:docs-proof@iyi-lang.iam.gserviceaccount.com"} <= invokers, invokers
    assert any(binding["role"] == "roles/run.viewer" and binding["members"] == ["user:reader@example.test"]
               for binding in after_policy["bindings"]), after_policy
    assert any(binding.get("condition", {}).get("title") == "proof-condition" and
               "serviceAccount:docs-proof@iyi-lang.iam.gserviceaccount.com" in binding["members"]
               for binding in after_policy["bindings"]), after_policy
    for overrides in ({"IAM_READ_FAIL": "true"}, {"IAM_REREAD_FAIL": "true"}, {"IAM_INVALID": "true"},
                      {"IAM_REVOKE_FAIL": "allUsers"}, {"IAM_REVOKE_FAIL": "allAuthenticatedUsers"},
                      {"IAM_REVOKE_FAIL": "allUsers", "IAM_FAILED_REMOVES": "true"},
                      {"IAM_RETAIN": "allUsers"}, {"IAM_RETAIN": "allAuthenticatedUsers"},
                      {"IAM_DROP_PROOF": "true"}, {"IAM_DROP_CONDITION": "true"}):
        failed, log = run("rollback-docs.sh", **overrides)
        assert failed.returncode != 0, ("IAM rollback defect was accepted", overrides, failed.stderr)
        assert "Docs" in failed.stderr, ("IAM failure lacked a diagnostic", overrides, failed.stderr)
        assert any("hosting/docs-private.firebase.json" in call for call in log), ("Hosting withdrawal was skipped", overrides)
        assert any(call[0] == "curl" for call in log), ("denial probes were skipped", overrides)
    source = (ROOT / "scripts/rollback-docs.sh").read_text(encoding="utf-8")
    for label, old, new, options in (
        ("IAM read failure ignored", "echo 'Cannot read a valid Docs IAM policy.' >&2\n  failed=1",
         "echo 'Cannot read a valid Docs IAM policy.' >&2\n  :", {"IAM_READ_FAIL": "true"}),
        ("IAM revoke failure ignored", 'echo "Could not revoke the Docs $member invoker grant." >&2\n        failed=1',
         'echo "Could not revoke the Docs $member invoker grant." >&2\n        :',
         {"IAM_REVOKE_FAIL": "allUsers", "IAM_FAILED_REMOVES": "true"}),
        ("surviving allUsers ignored", '(($members | index("allUsers")) == null)', 'true',
         {"IAM_RETAIN": "allUsers"}),
        ("surviving authenticated invoker ignored", '(($members | index("allAuthenticatedUsers")) == null)', 'true',
         {"IAM_RETAIN": "allAuthenticatedUsers"}),
        ("lost proof principal ignored", 'all($protected[]; . as $entry | ($entries | index($entry)) != null)', 'true',
         {"IAM_DROP_PROOF": "true"}),
        ("lost proof condition ignored", 'all($protected[]; . as $entry | ($entries | index($entry)) != null)', 'true',
         {"IAM_DROP_CONDITION": "true"}),
    ):
        mutant = source.replace(old, new, 1)
        assert mutant != source, ("IAM mutation did not apply", label)
        path = tmp / "mutant-iam-rollback.sh"
        path.write_text(mutant, encoding="utf-8")
        result, _ = run(str(path), **options)
        assert result.returncode == 0, ("IAM test did not distinguish this mutation", label, result.stderr)
        print("mutation detected:", label)
    curls = [call for call in rollback_calls if call[0] == "curl" and urlsplit(call[-1]).hostname != "firebasehosting.googleapis.com"]
    assert {urlsplit(call[-1]).hostname for call in curls} == HOSTS, curls
    assert all("-q" in call and not ({"-k", "--insecure", "-L", "--location"} & set(call)) for call in curls), curls
    assert not any("iyi-try" in " ".join(call) or "iyi-guides" in " ".join(call) for call in rollback_calls), rollback_calls
    private, private_calls = run("rollback-docs.sh", IYI_DOCS_PUBLIC="false")
    assert private.returncode == 0, ("a private-gate rollback must withdraw Hosting too", private.stderr)
    assert any("hosting/docs-private.firebase.json" in call and "deploy" in call for call in private_calls), private_calls
    assert {urlsplit(call[-1]).hostname for call in private_calls if call[0] == "curl" and urlsplit(call[-1]).hostname != "firebasehosting.googleapis.com"} == HOSTS, private_calls
    assert not any("iyi-try" in " ".join(call) or "iyi-guides" in " ".join(call) for call in private_calls), private_calls
    for mode in ("nxdomain", "empty"):
        skipped, log = run("rollback-docs.sh", IYI_TEST_DNS_MODE=mode)
        hosts = {urlsplit(call[-1]).hostname for call in log if call[0] == "curl"}
        assert skipped.returncode == 0 and "docs.iyi.dev not exposed yet: skipped" in skipped.stdout, (mode, skipped.stderr)
        assert hosts == HOSTS - {"docs.iyi.dev"}, (mode, hosts)
    for state in ("HOST_UNHOSTED", "HOST_MISMATCH"):
        skipped, log = run("rollback-docs.sh", HOST_STATE=state)
        hosts = {urlsplit(call[-1]).hostname for call in log if call[0] == "curl"}
        assert skipped.returncode == 0 and "docs.iyi.dev not exposed yet: skipped" in skipped.stdout, (state, skipped.stderr)
        assert "docs.iyi.dev" not in hosts and HOSTS - {"docs.iyi.dev"} <= hosts, (state, hosts)
    for overrides in ({"IYI_TEST_DNS_MODE": "error"}, {"HOST_STATE": "HOST_CONFLICT"},
                      {"HOST_STATE": "HOST_UNREACHABLE"}, {"HOST_STATE": "HOST_UNKNOWN"},
                      {"DOMAIN_API_FAIL": "true"}):
        failed, log = run("rollback-docs.sh", **overrides)
        hosts = {urlsplit(call[-1]).hostname for call in log if call[0] == "curl"}
        assert failed.returncode != 0 and "not exposed yet: skipped" not in failed.stdout, (overrides, failed.stdout)
        assert HOSTS - {"docs.iyi.dev"} <= hosts, (overrides, hosts)
    rollback_source = (ROOT / "scripts/rollback-docs.sh").read_text(encoding="utf-8")
    for label, old, new, options, must_pass in (
        ("active domain omitted", '    bases+=(https://docs.iyi.dev)', '    :',
         {"OPEN_HOST": "docs.iyi.dev"}, True),
        ("NXDOMAIN treated as failure", 'if [[ "$status" != 3 ]]; then',
         'if [[ "$status" != 4 ]]; then', {"IYI_TEST_DNS_MODE": "nxdomain"}, False),
        ("resolver error treated as absent", 'if [[ "$status" != 3 ]]; then',
         'if [[ "$status" != 1 ]]; then', {"IYI_TEST_DNS_MODE": "error"}, True),
    ):
        mutant = rollback_source.replace(old, new, 1)
        assert mutant != rollback_source, ("rollback mutation did not apply", label)
        path = tmp / "mutant-rollback.sh"
        path.write_text(mutant, encoding="utf-8")
        result, _ = run(str(path), **options)
        assert (result.returncode == 0) == must_pass, (label, result.stderr)
        print("mutation detected:", label)
    for key in ("OPEN_HOST", "REDIRECT_HOST", "CACHED_HOST", "FAIL_HOST"):
        for host in HOSTS:
            failed, _ = run("rollback-docs.sh", **{key: host})
            assert failed.returncode != 0, (key, host)
    for key in ("FAIL_CLOSE", "FAIL_WITHDRAW"):
        failed, log = run("rollback-docs.sh", **{key: "true"})
        assert failed.returncode != 0 and any(call[0] == "curl" for call in log), (key, failed.stderr, log)
        assert any("hosting/docs-private.firebase.json" in call for call in log), (key, log)
    for overrides in ({"IYI_DOCS_PUBLIC": "invalid"}, {"IYI_PROJECT_ID": "other"},
                      {"IYI_DOCS_PROOF_URL": "https://evil.example"}):
        failed, log = run("rollback-docs.sh", **overrides)
        assert failed.returncode != 0 and not log, (overrides, failed.stderr, log)

print("Docs release and rollback stay isolated from Try and Guides and reject unsafe hosts.")
