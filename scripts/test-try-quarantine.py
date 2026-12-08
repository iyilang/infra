#!/usr/bin/env python3
"""Exercise quarantine against stateful, local command fakes."""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
script = root / "scripts/try-quarantine.sh"

fake = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

command = Path(sys.argv[0]).name
args = sys.argv[1:]
with Path(os.environ["CALLS"]).open("a", encoding="utf-8") as log:
    log.write(json.dumps([command, *args]) + "\n")
state_path = Path(os.environ["FAKE_STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))

def done(status=0, output=""):
    state_path.write_text(json.dumps(state), encoding="utf-8")
    if output:
        print(output, end="")
    sys.exit(status)

if command == "timeout":
    if len(args) < 2 or args[1] not in ("gcloud", "npx"):
        done(2)
    os.execvp(args[1], args[1:])

if command == "sleep":
    done()

if command == "gcloud":
    if args == ["auth", "print-access-token"]:
        if state.get("fail_token"):
            done(1)
        done(output="fake-access-token\n")
    if args[:3] == ["run", "services", "list"]:
        if state.get("fail_list"):
            done(1)
        done(output="".join(s + "\n" for s in state["services"]))
    if args[:2] != ["run", "services"] or len(args) < 4:
        done(2)
    operation, service = args[2:4]
    if service not in state["services"]:
        done(1)
    record = state["services"][service]
    if operation == "get-iam-policy":
        record["reads"] = record.get("reads", 0) + 1
        if record["reads"] in state.get("fail_reads", {}).get(service, []):
            done(1)
        if service in state.get("invalid_policies", []):
            done(output='{"bindings":false}\n')
        done(output=json.dumps(record["policy"]) + "\n")
    if operation == "remove-iam-policy-binding":
        if "--all" not in args:
            done(2)
        member = next((arg.split("=", 1)[1] for arg in args if arg.startswith("--member=")), "")
        role = next((arg.split("=", 1)[1] for arg in args if arg.startswith("--role=")), "")
        if member not in ("allUsers", "allAuthenticatedUsers") or not role:
            done(2)
        key = service + "|" + role + "|" + member
        if key in state.get("fail_removals", []):
            done(1)
        found = False
        for binding in record["policy"].get("bindings", []):
            if binding["role"] == role and member in binding["members"]:
                found = True
                if key not in state.get("sticky_removals", []):
                    binding["members"].remove(member)
        record["policy"]["bindings"] = [b for b in record["policy"].get("bindings", []) if b["members"]]
        if key in state.get("raced_removals", []):
            done(1)
        done(0 if found else 1)
    if operation == "update":
        if "--invoker-iam-check" not in args or service in state.get("fail_updates", []):
            done(1)
        record["invoker_check"] = True
        done()
    if operation == "describe":
        done(output="https://" + service + "-test.run.app\n")
    done(2)

if command == "npx":
    expected = ["hosting:sites:list",
                "--project", "iyi-lang", "--config", "probe/firebase.json",
                "--non-interactive", "--json"]
    if args != expected or state.get("fail_sites"):
        done(1)
    if state.get("invalid_sites"):
        done(output='{"status":"success","result":{}}')
    payload = {"status": "success", "result": {"sites": [
        {"name": "projects/iyi-lang/sites/" + name} for name in state["sites"]
    ]}}
    done(output=json.dumps(payload))

if command == "curl":
    url = urlsplit(args[-1])
    if url.hostname == "firebasehosting.googleapis.com":
        if "Authorization: Bearer fake-access-token" not in sys.stdin.read():
            done(2)
        if "--header" not in args or "X-Goog-User-Project: iyi-lang" not in args:
            done(2)
        parts = url.path.split("/")
        service = parts[5]
        if parts[6:] == ["channels", "live"]:
            state["channel_reads"].append(service)
            if service in state.get("fail_channels", []):
                done(1)
            if service in state.get("invalid_channels", []):
                done(output="{}")
            payload = {"name": "projects/iyi-lang/sites/" + service + "/channels/live",
                       "url": "https://" + service + ".web.app"}
            release = state.get("release", {}).get(service, "DEPLOY")
            if release == "null":
                payload["release"] = None
            elif release == "SITE_DISABLE":
                payload["release"] = {"name": "sites/" + service + "/releases/disabled",
                                      "type": "SITE_DISABLE"}
            elif release != "absent":
                payload["release"] = {"name": "sites/" + service + "/channels/live/releases/r1",
                                      "type": release, "version": {"name": "sites/" + service + "/versions/v1"}}
            done(output=json.dumps(payload))
        if parts[6:] != ["customDomains"]:
            done(2)
        state["domain_reads"].append(service)
        page_arg = next((a for a in args if a.startswith("pageToken=")), "pageToken=")
        page_token = page_arg.split("=", 1)[1]
        if service in state.get("fail_domains", []) or page_token in state.get("fail_domain_pages", {}).get(service, []):
            done(1)
        if service in state.get("invalid_domains", []):
            done(output='{"customDomains": false}')
        raw_pages = state.get("raw_domain_pages", {}).get(service, {})
        if page_token in raw_pages:
            done(output=raw_pages[page_token])
        number = int(page_token[5:]) if page_token else 0
        pages = state["domains"].get(service, [[]])
        if number >= len(pages):
            done(2)
        payload = {"customDomains": []}
        for domain in pages[number]:
            if isinstance(domain, str):
                domain = {"domain": domain}
            domain = domain.copy()
            host = domain.pop("domain")
            domain["name"] = "projects/iyi-lang/sites/" + service + "/customDomains/" + host
            payload["customDomains"].append(domain)
        if number + 1 < len(pages):
            payload["nextPageToken"] = "page-" + str(number + 1)
        done(output=json.dumps(payload))
    if "--dump-header" not in args or "--write-out" not in args:
        done(2)
    nonces = [arg for arg in args if arg.startswith("_iyi_quarantine_") and "=" in arg]
    busted = all(flag in args for flag in ("--header", "Cache-Control: no-cache", "--get", "--data-urlencode"))
    busted = busted and len(nonces) == 1 and bool(nonces[0].split("=", 1)[0].removeprefix("_iyi_quarantine_"))
    host, path = url.hostname, url.path
    key = host + path
    if host in state.get("dns_fail_hosts", []):
        done(6, "000")
    if key in state.get("curl_failures", []):
        done(28, "000")
    if key in state.get("warmed_cache", []) and not busted:
        code, cache = "200", "HIT"
    else:
        sequences = state.get("response_sequences", {})
        if key in sequences:
            code = sequences[key][0]
            if len(sequences[key]) > 1:
                sequences[key].pop(0)
        else:
            code = state.get("http_codes", {}).get(key, "403")
        cache = state.get("cache_headers", {}).get(key, "MISS")
    header_file = Path(args[args.index("--dump-header") + 1])
    extra_headers = state.get("extra_headers", {}).get(key, {})
    headers = "HTTP/2 " + code + "\r\nX-Cache: " + cache + "\r\n"
    headers += "".join(name + ": " + value + "\r\n" for name, value in extra_headers.items())
    header_file.write_text(headers + "\r\n", encoding="utf-8")
    done(output=code)

done(2)
'''


def initial_state():
    private = {"bindings": [{"role": "roles/run.invoker", "members": ["serviceAccount:front@example.test"]}]}
    return {
        "services": {
            "iyi-try": {"policy": copy.deepcopy(private)},
            "iyi-guides": {"policy": copy.deepcopy(private)},
        },
        "sites": ["iyi-try", "iyi-guides"],
        "domains": {"iyi-try": [[]], "iyi-guides": [[]]},
        "domain_reads": [],
        "channel_reads": [],
    }


def public_policy():
    return {"bindings": [
        {"role": "roles/run.invoker", "members": ["allUsers", "serviceAccount:keep@example.test"]},
        {"role": "roles/run.invoker", "condition": {"title": "conditional", "expression": "request.time < timestamp('2099-01-01T00:00:00Z')"},
         "members": ["allUsers", "user:keep@example.test"]},
        {"role": "roles/run.servicesInvoker", "condition": {"title": "alternate", "expression": "true"},
         "members": ["allAuthenticatedUsers", "serviceAccount:release@example.test"]},
        {"role": "roles/viewer", "members": ["allUsers", "user:reader@example.test"]},
    ]}


def probe_calls(calls):
    return [call for call in calls if call[0] == "curl" and "--write-out" in call]


def checked_urls(calls):
    return [call[-1] for call in probe_calls(calls)]


def assert_both_attempted(calls):
    for service, dynamic in (("iyi-try", "/api/v1/limits"), ("iyi-guides", "/installing")):
        assert any(c[:5] == ["gcloud", "run", "services", "update", service] for c in calls), calls
        for host in (service + "-test.run.app", service + ".web.app", service + ".firebaseapp.com"):
            for path in ("/health", dynamic):
                assert "https://" + host + path in checked_urls(calls), (host, path, calls)


with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    executable = bin_dir / "fake"
    executable.write_text(fake, encoding="utf-8")
    executable.chmod(0o755)
    for name in ("gcloud", "npx", "curl", "timeout", "sleep"):
        (bin_dir / name).symlink_to(executable)
    calls_path = tmp / "calls"
    state_path = tmp / "state.json"
    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "CALLS": str(calls_path),
        "IYI_FIREBASE_CLI": "npx",
        "FAKE_STATE": str(state_path), "TF_VAR_try_accounts_ready": "true",
        "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra",
        "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main",
        "IYI_PROJECT_ID": "iyi-lang", "IYI_TRY_QUARANTINE_WAIT": "0",
    }

    def run(state, *, extra_env=None, target=script):
        calls_path.write_text("", encoding="utf-8")
        state_path.write_text(json.dumps(state), encoding="utf-8")
        result = subprocess.run(["bash", str(target)], cwd=root, env=env | (extra_env or {}),
                                capture_output=True, text=True, timeout=30)
        calls = [json.loads(line) for line in calls_path.read_text(encoding="utf-8").splitlines()]
        updated = json.loads(state_path.read_text(encoding="utf-8"))
        assert "fake-access-token" not in calls_path.read_text(encoding="utf-8")
        assert "fake-access-token" not in result.stdout + result.stderr
        assert all(c[0] != "npx" or "deploy" not in c for c in calls), calls
        return result, calls, updated

    def assert_requires_probe(state, domain, *, target=script):
        failed, calls, _ = run(state, target=target)
        assert failed.returncode != 0, ("probe unexpectedly succeeded", domain, failed.stdout, failed.stderr)
        for path in ("/health", "/api/v1/limits"):
            assert "https://" + domain + path in checked_urls(calls), (domain, path, calls)
        assert "https://" + domain + "/health did not prove origin refusal (HTTP 000" in failed.stderr, failed.stderr
        assert_both_attempted(calls)

    def assert_listing_failure(state, *, target=script):
        failed, calls, _ = run(state, target=target)
        assert failed.returncode != 0, ("listing unexpectedly accepted", failed.stdout, failed.stderr)
        assert "Cannot list custom Hosting domains for iyi-try" in failed.stderr, failed.stderr
        assert_both_attempted(calls)

    missing_cli, calls, _ = run(initial_state(), extra_env={"IYI_FIREBASE_CLI": str(tmp / "missing-firebase")})
    assert missing_cli.returncode != 0 and "Cannot list Firebase Hosting sites." in missing_cli.stderr, missing_cli.stderr
    assert_both_attempted(calls)

    state = initial_state()
    state["services"]["iyi-guides"]["policy"] = public_policy()
    passed, calls, updated = run(state)
    assert passed.returncode == 0, passed.stderr
    assert_both_attempted(calls)
    assert updated["services"]["iyi-try"]["reads"] == 2
    assert updated["services"]["iyi-guides"]["reads"] == 2
    assert updated["services"]["iyi-try"]["invoker_check"]
    assert updated["services"]["iyi-guides"]["invoker_check"]
    expected = public_policy()
    for binding in expected["bindings"]:
        binding["members"] = [m for m in binding["members"] if m not in ("allUsers", "allAuthenticatedUsers")]
    assert updated["services"]["iyi-guides"]["policy"] == expected, updated
    removals = [c for c in calls if c[:4] == ["gcloud", "run", "services", "remove-iam-policy-binding"]]
    assert len(removals) == 3 and all("--all" in c for c in removals), removals
    assert any("--role=roles/run.servicesInvoker" in c and "--member=allAuthenticatedUsers" in c for c in removals)
    assert any("--role=roles/viewer" in c and "--member=allUsers" in c for c in removals)
    assert updated["domain_reads"] == ["iyi-try", "iyi-guides"]
    assert updated["channel_reads"] == ["iyi-try", "iyi-guides"]
    probes = probe_calls(calls)
    nonces = [next(a for a in c if a.startswith("_iyi_quarantine_")).split("=", 1)[0] for c in probes]
    assert len(nonces) == len(set(nonces)), nonces
    assert all("--get" in c and "Cache-Control: no-cache" in c and "--dump-header" in c for c in probes)
    state = initial_state()
    state["http_codes"] = {"iyi-guides.web.app/installing": "401"}
    passed, calls, _ = run(state)
    assert passed.returncode == 0, passed.stderr
    assert_both_attempted(calls)


    # A stale cache response is not proof, including a cached refusal.
    for code, cache in (("200", "HIT"), ("401", "HIT"), ("403", "MISS, HiT from cache"), ("404", "MISS")):
        state = initial_state()
        state["http_codes"] = {"iyi-guides.web.app/installing": code}
        state["cache_headers"] = {"iyi-guides.web.app/installing": cache}
        failed, calls, _ = run(state)
        assert failed.returncode != 0 and "iyi-guides.web.app/installing did not prove origin refusal" in failed.stderr, failed.stderr
        assert_both_attempted(calls)
    for extra in ({"Age": "30"}, {"Age": "invalid"}, {"Age": "-1"},
                  {"Via": "1.1 cache (HIT)"}, {"X-Cache-Status": "HIT"},
                  {"X-Cache-Hits": "1"}):
        state = initial_state()
        state["extra_headers"] = {"iyi-guides.web.app/installing": extra}
        failed, calls, _ = run(state)
        assert failed.returncode != 0 and "iyi-guides.web.app/installing did not prove origin refusal" in failed.stderr, (
            "positive or invalid cache age and hit markers must not prove closure", extra, failed.stderr)
        assert_both_attempted(calls)
    state = initial_state()
    state["extra_headers"] = {"iyi-guides.web.app/installing": {"Age": "0", "Via": "1.1 cache (MISS)"}}
    passed, _, _ = run(state)
    assert passed.returncode == 0, ("zero age and a miss must remain acceptable", passed.stderr)
    # A warmed response stays cached, but a fresh query reaches the origin.
    # Mutating either cache-buster makes that same response fail the check.
    state = initial_state()
    state["warmed_cache"] = ["iyi-guides.web.app/installing"]
    passed, calls, _ = run(state)
    assert passed.returncode == 0, passed.stderr
    original = script.read_text(encoding="utf-8")
    for old, new in (
        ("--header 'Cache-Control: no-cache' --get", "--get"),
        ('--data-urlencode "_iyi_quarantine_$nonce=1"', ""),
    ):
        mutated = original.replace(old, new)
        assert mutated != original
        mutant = tmp / "missing-cache-buster.sh"
        mutant.write_text(mutated, encoding="utf-8")
        failed, calls, _ = run(state, target=mutant)
        assert failed.returncode != 0 and "HTTP 200, cache hit" in failed.stderr, failed.stderr


    # Each retry carries a fresh cache-busting query, and eventual refusal passes.
    state = initial_state()
    state["response_sequences"] = {"iyi-try-test.run.app/health": ["200", "403"]}
    passed, calls, _ = run(state, extra_env={"IYI_TRY_QUARANTINE_WAIT": "10"})
    assert passed.returncode == 0, passed.stderr
    nonces = [next(a for a in c if a.startswith("_iyi_quarantine_")).split("=", 1)[0] for c in probe_calls(calls)]
    assert len(nonces) == len(set(nonces)), nonces
    assert checked_urls(calls).count("https://iyi-try-test.run.app/health") == 2

    # A successful IAM command cannot hide a surviving grant.
    state = initial_state()
    state["services"]["iyi-try"]["policy"] = public_policy()
    state["sticky_removals"] = ["iyi-try|roles/run.invoker|allUsers"]
    failed, calls, _ = run(state)
    assert failed.returncode != 0 and "iyi-try still has a public IAM member" in failed.stderr, failed.stderr
    assert_both_attempted(calls)

    # The SDK fake rejects a missing --all and the policy reread catches it.
    original = script.read_text(encoding="utf-8")
    mutated = original.replace('--role="$role" --all --quiet', '--role="$role" --quiet')
    assert mutated != original
    mutant = tmp / "missing-all.sh"
    mutant.write_text(mutated, encoding="utf-8")
    state = initial_state()
    state["services"]["iyi-try"]["policy"] = public_policy()
    failed, calls, _ = run(state, target=mutant)
    assert failed.returncode != 0 and "still has a public IAM member" in failed.stderr, failed.stderr
    assert any(c[:4] == ["gcloud", "run", "services", "remove-iam-policy-binding"] and "--all" not in c for c in calls)

    # A concurrent removal can make the command fail while the reread is clean.
    state = initial_state()
    state["services"]["iyi-try"]["policy"] = public_policy()
    state["raced_removals"] = ["iyi-try|roles/run.invoker|allUsers"]
    passed, calls, _ = run(state)
    assert passed.returncode == 0 and "checking the policy again" in passed.stderr, passed.stderr
    assert_both_attempted(calls)

    state = initial_state()
    state["services"]["iyi-try"]["policy"] = public_policy()
    state["fail_removals"] = ["iyi-try|roles/run.servicesInvoker|allAuthenticatedUsers"]
    failed, calls, _ = run(state)
    assert failed.returncode != 0 and "still has a public IAM member" in failed.stderr, failed.stderr
    assert_both_attempted(calls)

    for read_number in (1, 2):
        state = initial_state()
        state["fail_reads"] = {"iyi-try": [read_number]}
        failed, calls, _ = run(state)
        assert failed.returncode != 0 and "IAM policy for iyi-try" in failed.stderr, failed.stderr
        assert_both_attempted(calls)

    state = initial_state()
    state["invalid_policies"] = ["iyi-try"]
    failed, calls, _ = run(state)
    assert failed.returncode != 0 and "valid IAM policy" in failed.stderr, failed.stderr
    assert_both_attempted(calls)

    state = initial_state()
    state["fail_list"] = True
    failed, calls, _ = run(state)
    assert failed.returncode != 0 and "Cannot list Cloud Run services" in failed.stderr, failed.stderr
    assert_both_attempted(calls)

    state = initial_state()
    state["fail_updates"] = ["iyi-try"]
    failed, calls, _ = run(state)
    assert failed.returncode != 0 and "Cannot enforce invoker IAM for iyi-try" in failed.stderr, failed.stderr
    assert_both_attempted(calls)

    state = initial_state()
    state["domains"]["iyi-try"] = [["other.iyi.dev"], ["try.iyi.dev"]]
    state["domains"]["iyi-guides"] = [["guides.iyi.dev"]]
    passed, calls, updated = run(state)
    assert passed.returncode == 0, passed.stderr
    assert updated["domain_reads"] == ["iyi-try", "iyi-try", "iyi-guides"]
    for host, dynamic in (("other.iyi.dev", "/api/v1/limits"), ("try.iyi.dev", "/api/v1/limits"),
                          ("guides.iyi.dev", "/installing")):
        for path in ("/health", dynamic):
            assert "https://" + host + path in checked_urls(calls), (host, path)

    state["dns_fail_hosts"] = ["try.iyi.dev"]
    failed, calls, _ = run(state)
    assert failed.returncode != 0 and "https://try.iyi.dev/health did not prove origin refusal (HTTP 000" in failed.stderr, failed.stderr
    assert "https://guides.iyi.dev/health" in checked_urls(calls)
    assert_both_attempted(calls)

    # Only explicit missing or pending ownership can excuse an unreachable
    # custom domain. Every other state, including an omitted field, is probed.
    state = initial_state()
    state["domains"]["iyi-try"] = [
        [{"domain": "missing.iyi.dev", "ownershipState": "OWNERSHIP_MISSING"},
         {"domain": "active.iyi.dev", "ownershipState": "ACTIVE"},
         {"domain": "owned.iyi.dev", "ownershipState": "OWNERSHIP_ACTIVE"}],
        [{"domain": "pending.iyi.dev", "ownershipState": "OWNERSHIP_PENDING"},
         {"domain": "future.iyi.dev", "ownershipState": "FUTURE_STATE"},
         {"domain": "unreported.iyi.dev"}],
    ]
    state["dns_fail_hosts"] = ["missing.iyi.dev", "pending.iyi.dev"]
    passed, calls, updated = run(state)
    assert passed.returncode == 0, (passed.stdout, passed.stderr)
    assert updated["domain_reads"] == ["iyi-try", "iyi-try", "iyi-guides"], updated["domain_reads"]
    assert_both_attempted(calls)
    for domain, ownership in (("missing.iyi.dev", "OWNERSHIP_MISSING"),
                              ("pending.iyi.dev", "OWNERSHIP_PENDING")):
        assert "Skipping custom domain " + domain + " for iyi-try (" + ownership + ")." in passed.stderr
        assert all("https://" + domain + "/" not in url for url in checked_urls(calls)), (domain, calls)
    for domain in ("active.iyi.dev", "owned.iyi.dev", "future.iyi.dev", "unreported.iyi.dev"):
        for path in ("/health", "/api/v1/limits"):
            assert "https://" + domain + path in checked_urls(calls), (domain, path, calls)
        unreachable = copy.deepcopy(state)
        unreachable["dns_fail_hosts"].append(domain)
        assert_requires_probe(unreachable, domain)

    # Every page must be readable and well formed before it can authorize skips.
    for ownership in (None, False, 0, [], {}):
        invalid = initial_state()
        invalid["domains"]["iyi-try"] = [[{"domain": "bad.iyi.dev", "ownershipState": ownership}]]
        assert_listing_failure(invalid)
    for raw in ("", "{", "{}{}", "[]", '{"nextPageToken": 5}', '{"customDomains": false}'):
        invalid = initial_state()
        invalid["raw_domain_pages"] = {"iyi-try": {"": raw}}
        assert_listing_failure(invalid)
    for failure in ("api", "malformed", "nonstring"):
        invalid = initial_state()
        invalid["domains"]["iyi-try"] = [["first.iyi.dev"], ["second.iyi.dev"]]
        if failure == "api":
            invalid["fail_domain_pages"] = {"iyi-try": ["page-1"]}
        elif failure == "malformed":
            invalid["raw_domain_pages"] = {"iyi-try": {"page-1": "{"}}
        else:
            invalid["domains"]["iyi-try"][1] = [{"domain": "second.iyi.dev", "ownershipState": None}]
        assert_listing_failure(invalid)

    # Exercise the same assertions against unsafe versions of the real script.
    original = script.read_text(encoding="utf-8")
    for label, suffix, domain in (
        ("active", "|ACTIVE", "active.iyi.dev"),
        ("owned", "|OWNERSHIP_ACTIVE", "owned.iyi.dev"),
        ("absent", '|""', "unreported.iyi.dev"),
    ):
        old = "OWNERSHIP_MISSING|OWNERSHIP_PENDING)"
        mutant_source = original.replace(old, "OWNERSHIP_MISSING|OWNERSHIP_PENDING" + suffix + ")")
        assert mutant_source != original
        mutant = tmp / ("unsafe-" + label + ".sh")
        mutant.write_text(mutant_source, encoding="utf-8")
        unreachable = copy.deepcopy(state)
        unreachable["dns_fail_hosts"].append(domain)
        try:
            assert_requires_probe(unreachable, domain, target=mutant)
        except AssertionError as error:
            assert error.args[0][0] == "probe unexpectedly succeeded", error
        else:
            raise AssertionError("probe assertion accepted " + label + " skip mutant")

    old = 'echo "Cannot list custom Hosting domains for $service." >&2\n    failed=1'
    mutant_source = original.replace(old, 'echo "Cannot list custom Hosting domains for $service." >&2\n    :')
    assert mutant_source != original
    mutant = tmp / "unsafe-unreadable-listing.sh"
    mutant.write_text(mutant_source, encoding="utf-8")
    invalid = initial_state()
    invalid["fail_domains"] = ["iyi-try"]
    try:
        assert_listing_failure(invalid, target=mutant)
    except AssertionError as error:
        assert error.args[0][0] == "listing unexpectedly accepted", error
    else:
        raise AssertionError("listing assertion accepted unreadable listing mutant")

    state = initial_state()
    state["curl_failures"] = ["iyi-try.web.app/health"]
    failed, calls, _ = run(state)
    assert failed.returncode != 0 and "iyi-try.web.app/health did not prove origin refusal (HTTP 000" in failed.stderr
    assert_both_attempted(calls)

    for failure in ("fail_domains", "invalid_domains", "fail_channels", "invalid_channels"):
        state = initial_state()
        state[failure] = ["iyi-try"]
        failed, calls, updated = run(state)
        assert failed.returncode != 0, (failure, failed.stderr)
        assert updated["channel_reads"] == ["iyi-try", "iyi-guides"]
        assert_both_attempted(calls)
    state = initial_state()
    state["fail_token"] = True
    failed, calls, _ = run(state)
    assert failed.returncode != 0 and "Cannot read the live Hosting release" in failed.stderr, failed.stderr
    assert_both_attempted(calls)


    state = initial_state()
    del state["services"]["iyi-guides"]
    passed, calls, _ = run(state)
    assert passed.returncode == 0, passed.stderr
    assert not any(c[:5] == ["gcloud", "run", "services", "update", "iyi-guides"] for c in calls)
    assert "https://iyi-guides.web.app/health" in checked_urls(calls)

    state = initial_state()
    state["sites"] = ["iyi-try"]
    passed, calls, updated = run(state)
    assert passed.returncode == 0, passed.stderr
    assert updated["channel_reads"] == ["iyi-try"]
    assert "https://iyi-guides-test.run.app/health" in checked_urls(calls)
    assert "https://iyi-guides.web.app/health" not in checked_urls(calls)

    # Firebase returns an existing live channel with absent or null release for
    # a never-released site. API evidence, not a Hosting 404, establishes absence.
    for release in ("absent", "null", "SITE_DISABLE"):
        state = initial_state()
        state["release"] = {"iyi-guides": release}
        passed, calls, updated = run(state)
        assert passed.returncode == 0 and "iyi-guides has no live Hosting release" in passed.stdout, passed.stderr
        assert updated["channel_reads"] == ["iyi-try", "iyi-guides"]
        assert "https://iyi-guides-test.run.app/installing" in checked_urls(calls)
        assert "https://iyi-guides.web.app/health" not in checked_urls(calls)

    for failure in ("fail_sites", "invalid_sites"):
        state = initial_state()
        state[failure] = True
        failed, calls, _ = run(state)
        assert failed.returncode != 0 and "Cannot list Firebase Hosting sites" in failed.stderr, failed.stderr
        assert_both_attempted(calls)

    disabled, calls, _ = run(initial_state(), extra_env={"TF_VAR_try_accounts_ready": "false"})
    assert disabled.returncode == 0 and not calls
    forbidden, calls, _ = run(initial_state(), extra_env={"GITHUB_REF": "refs/heads/workstation"})
    assert forbidden.returncode != 0 and not calls

print("Quarantine removes public IAM members and proves uncached origin refusal with local fakes.")
