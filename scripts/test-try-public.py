#!/usr/bin/env python3
"""Exercise public Try opening, containment, and smoke checks with local stubs."""
import json
import os
import signal
import shutil
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
SHA = "a" * 40


def valid_gate(value):
    return isinstance(value, dict) and set(value) == {"public"} and type(value["public"]) is bool


GATE = json.loads((ROOT / "deploy/try-guides.json").read_text(encoding="utf-8"))
assert valid_gate(GATE), "the public gate must contain exactly one boolean public field"
for value in ({"public": True}, {"public": False}):
    assert valid_gate(value), ("both gate settings must be valid", value)
for value in (None, [], {}, {"public": 0}, {"public": 1}, {"public": "true"},
              {"public": None}, {"public": False, "extra": True}):
    assert not valid_gate(value), ("malformed gate must be refused", value)

preview = json.loads((ROOT / "hosting/try.firebase.json").read_text(encoding="utf-8"))
live = json.loads((ROOT / "hosting/try-public.firebase.json").read_text(encoding="utf-8"))
assert live == preview, "the live Try configuration must match the playground preview"
assert not (ROOT / "hosting/try-public-permanent.firebase.json").exists(), (
    "both public origins must use the same Try Hosting configuration")
assert not live["hosting"].get("redirects"), "Try Hosting must not redirect the playground"
assert live["hosting"]["rewrites"] == [
    {"source": "**", "run": {"serviceId": "iyi-try", "region": "us-central1"}}
], "Try Hosting must rewrite the root and other paths to the playground"
for source in ("/", "**"):
    assert any(header["source"] == source and
               {"key": "X-Robots-Tag", "value": "noindex, nofollow"} in header["headers"]
               for header in live["hosting"]["headers"]), ("Try noindex header missing", source)

GH = '''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with pathlib.Path(os.environ["CALLS"]).open("a", encoding="utf-8") as log:
    log.write("gh " + " ".join(args) + "\\n")
if args != ["api", "repos/iyilang/infra/git/ref/heads/main", "--jq", ".object.sha"]:
    sys.exit(2)
path = pathlib.Path(os.environ["STATE"])
state = json.loads(path.read_text(encoding="utf-8"))
state["main_checks"] += 1
path.write_text(json.dumps(state), encoding="utf-8")
n = str(state["main_checks"])
if os.environ.get("GH_FAIL_AT") == n:
    print(os.environ["EXPECTED_SHA"])
    print("GitHub API unavailable", file=sys.stderr)
    sys.exit(1)
if os.environ.get("GH_EMPTY_AT") == n:
    sys.exit(0)
if os.environ.get("GH_INVALID_AT") == n:
    print("not-a-commit")
elif os.environ.get("GH_STALE_AT") == n:
    print("b" * 40)
else:
    print(state.get("main_tip", os.environ["EXPECTED_SHA"]))
'''

GCLOUD = '''#!/usr/bin/env python3
import json, os, pathlib, signal, sys
args = sys.argv[1:]
with pathlib.Path(os.environ["CALLS"]).open("a", encoding="utf-8") as log:
    log.write("gcloud " + " ".join(args) + "\\n")
state_path = pathlib.Path(os.environ["STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
if args == ["auth", "print-access-token"]:
    print("stub-access-token")
    sys.exit(0)
urls = {"iyi-try": "https://front-test.run.app", "iyi-guides": "https://guides-test.run.app",
        "iyi-try-runner": "https://runner-test.run.app"}
if args[:3] == ["run", "services", "list"]:
    print("\\n".join(urls))
    sys.exit(0)
if args[:4] == ["run", "services", "describe", "iyi-try-runner"] and "--format=json" in args:
    state["runner_describes"] = state.get("runner_describes", 0) + 1
    state_path.write_text(json.dumps(state), encoding="utf-8")
    n = str(state["runner_describes"])
    if os.environ.get("RUNNER_DESC_FAIL_AT") == n:
        sys.exit(1)
    if os.environ.get("RUNNER_DESC_JSON"):
        print(os.environ["RUNNER_DESC_JSON"])
        sys.exit(0)
    annotations = {}
    if os.environ.get("RUNNER_IAM_DISABLED_AT") == n:
        annotations["run.googleapis.com/invoker-iam-disabled"] = "true"
    elif os.environ.get("RUNNER_EXPLICIT_FALSE") == "true":
        annotations["run.googleapis.com/invoker-iam-disabled"] = "false"
    print(json.dumps({"apiVersion": "serving.knative.dev/v1", "kind": "Service",
                      "metadata": {"name": "iyi-try-runner", "annotations": annotations}}))
    sys.exit(0)
if args[:3] == ["run", "services", "describe"] and args[3] in urls and "--format=value(status.url)" in args:
    print(json.loads(os.environ.get("SERVICE_URLS_JSON", "{}")).get(args[3], urls[args[3]]))
    sys.exit(0)
if args[:3] == ["run", "services", "get-iam-policy"] and args[3] in urls:
    service = args[3]
    if os.environ.get("FAIL_POLICY_ONCE") == service and not state.get("policy_failure_consumed"):
        state["policy_failure_consumed"] = True
        state_path.write_text(json.dumps(state), encoding="utf-8")
        sys.exit(1)
    if service == "iyi-try-runner" and os.environ.get("MALFORMED_RUNNER_POLICY") == "true":
        print("not JSON")
        sys.exit(0)
    if service == "iyi-try-runner" and os.environ.get("RUNNER_POLICY_JSON"):
        print(os.environ["RUNNER_POLICY_JSON"])
        sys.exit(0)
    if service == "iyi-try-runner":
        members = ["serviceAccount:iyi-try@iyi-lang.iam.gserviceaccount.com"]
        if state.get("runner_public"):
            members.append(state["runner_public"])
    else:
        members = ["allUsers"] if service in state["public"] else []
        members.append("serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com")
    print(json.dumps({"bindings": [{"role": "roles/run.invoker", "members": members}], "etag": "stub"}))
    sys.exit(0)
if args[:3] == ["run", "services", "add-iam-policy-binding"] and args[3] in ("iyi-try", "iyi-guides"):
    if all(flag in args for flag in ("--member=allUsers", "--role=roles/run.invoker", "--condition=None")):
        if args[3] not in state["public"]:
            state["public"].append(args[3])
        if args[3] == "iyi-guides" and os.environ.get("DRIFT_AFTER_FINAL_GRANT") == "true":
            state["main_tip"] = "b" * 40
        state_path.write_text(json.dumps(state), encoding="utf-8")
        if os.environ.get("KILL_GRANT_SERVICE") == args[3]:
            os.kill(os.getppid(), signal.SIGKILL)
            sys.exit(0)
        if os.environ.get("TERM_GRANT_SERVICE") == args[3]:
            os.kill(os.getppid(), getattr(signal, os.environ.get("GRANT_SIGNAL", "SIGTERM")))
        if os.environ.get("FAIL_GRANT_SERVICE") == args[3]:
            print("grant failed after applying", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
if args[:3] == ["run", "services", "remove-iam-policy-binding"] and args[3] in ("iyi-try", "iyi-guides"):
    if "--member=allUsers" in args and args[3] in state["public"]:
        state["public"].remove(args[3])
        state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)
if args[:3] == ["run", "services", "update"] and args[3] in ("iyi-try", "iyi-guides"):
    sys.exit(0)
sys.exit(1)
'''

NPX = '''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with pathlib.Path(os.environ["CALLS"]).open("a", encoding="utf-8") as log:
    log.write("npx " + " ".join(args) + "\\n")
if "hosting:sites:list" in args:
    print(json.dumps({"status": "success", "result": {"sites": [
        {"name": "projects/iyi-lang/sites/iyi-try"},
        {"name": "projects/iyi-lang/sites/iyi-guides"},
    ]}}))
    sys.exit(0)
sys.exit(2)
'''

CURL = '''#!/usr/bin/env python3
import json, os, pathlib, sys
from urllib.parse import urlparse
args = sys.argv[1:]
with pathlib.Path(os.environ["CALLS"]).open("a", encoding="utf-8") as log:
    log.write("curl " + " ".join(args) + "\\n")
state = json.loads(pathlib.Path(os.environ["STATE"]).read_text(encoding="utf-8"))
public = set(state["public"])


def option(*names):
    for index, arg in enumerate(args):
        if arg in names and index + 1 < len(args):
            return args[index + 1]
    return None
def redirect_options():
    follow = os.environ.get("FAKE_CURLRC_FOLLOW") == "true" and (not args or args[0] != "--disable")
    maximum = 50
    for index, arg in enumerate(args):
        if arg in ("--location", "--location-trusted"):
            follow = True
        elif arg in ("--no-location", "--no-location-trusted"):
            follow = False
        elif arg == "--max-redirs" and index + 1 < len(args):
            maximum = int(args[index + 1])
        elif arg.startswith("--max-redirs="):
            maximum = int(arg.split("=", 1)[1])
        elif arg.startswith("-") and not arg.startswith("--") and "L" in arg[1:]:
            follow = True
    return follow, maximum




url = next((arg for arg in args if arg.startswith("https://")), "")
parsed = urlparse(url)
host = parsed.hostname or ""
path = parsed.path or "/"
if host == os.environ.get("DNS_FAIL_HOST") and (
        state.get("dns_failure_seen") != host or os.environ.get("DNS_FAIL_PERSISTENT") == "true"):
    state["dns_failure_seen"] = host
    pathlib.Path(os.environ["STATE"]).write_text(json.dumps(state), encoding="utf-8")
    print("Could not resolve host", file=sys.stderr)
    sys.exit(6)
forged = any(arg.startswith(("Fastly-Client-IP:", "X-Forwarded-For:")) for arg in args)
headers = ["HTTP/2 200", "x-robots-tag: noindex, nofollow"]
body = ""
status = 200


def identity(surface):
    spoof = forged and os.environ.get("SPOOF_" + surface.upper()) == "true"
    return json.dumps({"client": {"ip": "192.0.2.1" if spoof else "unknown", "source": "shared"},
                       "global": {"daily_runner_seconds": 36000, "runner_slots": 1}})


if host == "firebasehosting.googleapis.com":
    if "/sites/iyi-try/" in path:
        site, domain = "iyi-try", "try.iyi.dev"
    elif "/sites/iyi-guides/" in path:
        site, domain = "iyi-guides", "guides.iyi.dev"
    else:
        sys.exit(2)
    if path.endswith("/channels/live"):
        body = json.dumps({"name": f"sites/{site}/channels/live", "release": {
            "name": f"sites/{site}/channels/live/releases/release1", "type": "DEPLOY",
            "version": {"name": f"sites/{site}/versions/v1"}}})
    elif path.endswith("/customDomains"):
        body = json.dumps({"customDomains": [{"name": f"projects/iyi-lang/sites/{site}/customDomains/{domain}",
                                              "ownershipState": os.environ.get("DOMAIN_OWNERSHIP", "OWNERSHIP_ACTIVE")}]})
    else:
        sys.exit(2)
elif host == "runner-test.run.app":
    status = int(os.environ.get("RUNNER_POST_STATUS", "403")) if option("-X") == "POST" and path == "/execute" else 404
elif host == "front-test.run.app":
    if "iyi-try" not in public:
        status = 403
    elif path == "/health":
        body = json.dumps({"status": "ok"})
    elif path == "/api/v1/limits":
        body = identity("direct")
    else:
        status = 404
elif host == "guides-test.run.app":
    if "iyi-guides" not in public:
        status = 403
    elif path == "/health":
        body = "ok"
    else:
        status = 404
elif host in ("iyi-guides.web.app", "iyi-guides.firebaseapp.com", "guides.iyi.dev"):
    if "iyi-guides" in state["hosting_closed"]:
        status = 404
    elif "iyi-guides" not in public:
        status = 403
    elif path == "/health":
        body = "ok"
    elif path == "/":
        status = int(os.environ.get("GUIDES_DEST_STATUS", "200")) if host == "guides.iyi.dev" else 200
        body = "<!doctype html>"
    elif path == "/api/v1/versions":
        status = int(os.environ.get("GUIDES_VERSIONS_STATUS", "200")) if host == "guides.iyi.dev" else 200
        body = json.dumps({"versions": [{"version": "0.22.0"}]})
    elif path == "/api/v1/limits":
        body = identity("permanent" if host == "guides.iyi.dev" else "hosting")
    else:
        status = 404
elif host in ("iyi-try.web.app", "iyi-try.firebaseapp.com", "try.iyi.dev"):
    if "iyi-try" in state["hosting_closed"]:
        status = 404
    elif "iyi-try" not in public:
        status = 403
    elif path == "/":
        body = ('<!doctype html><html><head><title>iyi try</title>'
                '<script src="/assets/app.js" defer></script></head><body><main>'
                '<textarea id="source">puts "hello, iyi"</textarea>'
                '<button id="run">Run</button><p id="status"></p><pre id="out"></pre>'
                '</main></body></html>')
        bad = os.environ.get("BAD_HOME", "") if host == os.environ.get("BAD_HOME_HOST") else ""
        follow, maximum = redirect_options()
        if bad == "redirect" and follow and maximum == 0:
            print("Maximum redirects followed", file=sys.stderr)
            sys.exit(47)
        if bad == "redirect" and not follow:
            status = 302
            headers = ["HTTP/2 302", "location: https://guides.iyi.dev/", "x-robots-tag: noindex, nofollow"]
        elif bad == "status-code":
            status = 503
            headers[0] = "HTTP/2 503"
        elif bad == "cached-down":
            nonce = option("--data-urlencode") or ""
            fresh = ("--get" in args and option("--header") == "Cache-Control: no-cache" and
                     nonce.startswith("_iyi_try_home_") and nonce.endswith("=1"))
            if fresh:
                status = 503
                headers[0] = "HTTP/2 503"
        elif bad in ("template", "noscript", "inert", "hidden", "comment", "script-container"):
            start, end = body.index("<textarea"), body.index("</main>")
            opening, closing = {
                "template": ("<template>", "</template>"),
                "noscript": ("<noscript>", "</noscript>"),
                "inert": ("<div inert>", "</div>"),
                "hidden": ("<div hidden>", "</div>"),
                "comment": ("<!--", "-->"),
                "script-container": ("<script>", "</script>"),
            }[bad]
            body = body[:start] + opening + body[start:end] + closing + body[end:]
        elif bad == "script-elements":
            start, end = body.index("<textarea"), body.index("</main>")
            controls = "".join('<script id="' + control + '"></script>'
                               for control in ("source", "run", "out", "status"))
            body = body[:start] + controls + body[end:]
        elif bad == "cache-miss":
            headers.extend(["Age: 0", "Via: 1.1 cache (MISS)", "X-Cache-Hits: 0"])
        elif bad == "inert-siblings":
            body = body.replace("<textarea", '<template><div id="source">shadow</div></template><textarea', 1)
        elif bad.startswith("cache-"):
            headers.append({
                "cache-age": "Age: 1",
                "cache-invalid-age": "Age: unknown",
                "cache-via": "Via: 1.1 proxy (HIT)",
                "cache-xcache": "X-Cache: HIT",
                "cache-xhits": "X-Cache-Hits: 1",
                "cache-cf": "CF-Cache-Status: HIT",
                "cache-status": "Cache-Status: edge; hit",
                "cache-xproxy": "X-Proxy-Cache: HIT",
            }[bad])
        elif bad == "wrong-page":
            body = "<html><head><title>Guides</title></head><body><main>Guides</main></body></html>"
        elif bad in ("source", "run", "out", "status"):
            body = body.replace('id="' + bad + '"', 'id="missing"')
        elif bad == "script":
            body = body.replace('/assets/app.js', '/other.js')
        elif bad == "type":
            headers.append("Content-Type: application/json")
        if bad != "type":
            headers.append("Content-Type: text/html; charset=utf-8")
        if host == os.environ.get("RETRY_HOME_HOST") and not state.get("home_retry_seen"):
            state["home_retry_seen"] = True
            pathlib.Path(os.environ["STATE"]).write_text(json.dumps(state), encoding="utf-8")
            status = 503
            headers[0] = "HTTP/2 503"
    elif path == "/health":
        status = int(os.environ.get("TRY_HEALTH_STATUS", "200")) if host == "try.iyi.dev" else 200
        body = json.dumps({"status": "ok"})
    elif path == "/openapi.json":
        status = int(os.environ.get("TRY_OPENAPI_STATUS", "200")) if host == "try.iyi.dev" else 200
        body = json.dumps({"openapi": "3.1.0"})
    else:
        status = 404
else:
    status = 599
if status in (401, 403):
    headers = ["HTTP/2 " + str(status), "cache-control: private, no-store", "x-robots-tag: noindex, nofollow"]
    if host == os.environ.get("CACHE_HIT_HOST"):
        headers.append("x-cache: HIT")
if host == os.environ.get("NO_NOINDEX_HOST"):
    headers = [line for line in headers if not line.lower().startswith("x-robots-tag:")]
dump = option("--dump-header", "-D")
if dump:
    pathlib.Path(dump).write_text("".join(line + "\\r\\n" for line in headers) + "\\r\\n", encoding="utf-8")
out = option("--output", "-o")
if out is None:
    sys.stdout.write(body)
elif out != "/dev/null":
    pathlib.Path(out).write_text(body, encoding="utf-8")
write = option("--write-out", "-w")
if write is not None:
    sys.stdout.write(write.replace("%{http_code}", str(status)))
sys.exit(0)
'''

script = ROOT / "scripts/try-public.sh"
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    for name, source in (("gh", GH), ("gcloud", GCLOUD), ("curl", CURL), ("npx", NPX),
                         ("timeout", '#!/usr/bin/env bash\nshift\nexec "$@"\n')):
        command = bin_dir / name
        command.write_text(source, encoding="utf-8")
        command.chmod(0o755)
    state_path = tmp / "state.json"
    calls = tmp / "calls"
    base = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "IYI_FIREBASE_CLI": "npx",
        "CALLS": str(calls), "STATE": str(state_path), "EXPECTED_SHA": SHA,
        "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": SHA, "IYI_PROJECT_ID": "iyi-lang",
        "TF_VAR_try_accounts_ready": "true", "IYI_TRY_PUBLIC": "true", "TF_VAR_custom_domains_enabled": "true",
        "TF_VAR_try_daily_runner_seconds": "36000", "IYI_TRY_PUBLIC_WAIT": "0", "IYI_TRY_QUARANTINE_WAIT": "0",
    }

    base.pop("TF_VAR_public_base_urls", None)
    permanent = {"iyi-guides": "https://guides.iyi.dev", "iyi-try": "https://try.iyi.dev"}

    def run(mode, public=(), runner_public="", *, custom=False, target=script, **extra):
        state_path.write_text(json.dumps({"public": list(public), "runner_public": runner_public,
                                          "main_checks": 0, "hosting_closed": []}), encoding="utf-8")
        calls.write_text("", encoding="utf-8")
        options = {"TF_VAR_public_base_urls": json.dumps(permanent)} if custom else {}
        result = subprocess.run(["bash", str(target), mode], cwd=ROOT, env=base | options | extra,
                                capture_output=True, text=True)
        return result, calls.read_text(encoding="utf-8"), json.loads(state_path.read_text(encoding="utf-8"))

    def redirect_mutation_tests():
        original = script.read_text(encoding="utf-8")
        needle = "status=$(curl --disable --silent"
        assert original.count(needle) == 1
        mutant_dir = tmp / "redirect-mutants"
        mutant_dir.mkdir()
        for filename in ("public-bases.sh", "try-proof-lib.sh"):
            shutil.copy2(ROOT / "scripts" / filename, mutant_dir / filename)
        for flags in ("--location", "-L", "--location --max-redirs 5", "-sL"):
            mutant = mutant_dir / "try-public.sh"
            changed = original.replace(needle, "status=$(curl --disable " + flags + " --silent", 1)
            assert changed != original
            mutant.write_text(changed, encoding="utf-8")
            result, log, _ = run("smoke-hosting", public=["iyi-try", "iyi-guides"], target=mutant,
                                 BAD_HOME_HOST="iyi-try.web.app", BAD_HOME="redirect")
            assert result.returncode == 0 and "Public Try Hosting smoke passed." in result.stdout, (
                "fake curl must follow an explicit redirect option", flags, log, result.stdout, result.stderr)
        for flags in ("--location --max-redirs 0", "-L --max-redirs=0"):
            mutant = mutant_dir / "try-public.sh"
            changed = original.replace(needle, "status=$(curl --disable " + flags + " --silent", 1)
            assert changed != original
            mutant.write_text(changed, encoding="utf-8")
            result, log, _ = run("smoke-hosting", public=["iyi-try", "iyi-guides"], target=mutant,
                                 BAD_HOME_HOST="iyi-try.web.app", BAD_HOME="redirect")
            assert result.returncode != 0 and "Public check try-home failed." in result.stderr, (
                "fake curl must refuse a redirect when the maximum is zero", flags, log, result.stderr)

    if os.environ.get("IYI_TEST_FOCUS") == "redirect-mutations":
        redirect_mutation_tests()
        raise SystemExit(0)

    def home_contract_tests():
        case = os.environ.get("IYI_TEST_HOME_CASE", "")
        tested = 0
        for host, custom, check in (("iyi-try.web.app", False, "try-home"),
                                    ("try.iyi.dev", True, "permanent-try-home")):
            for bad in ("redirect", "status-code", "wrong-page", "source", "run", "out",
                        "status", "script", "type", "noindex", "cached-down", "template", "noscript",
                        "inert", "hidden", "comment", "script-container", "script-elements", "cache-age",
                        "cache-invalid-age", "cache-via", "cache-xcache", "cache-xhits", "cache-cf",
                        "cache-status", "cache-xproxy"):
                if case and case != f"{host}:{bad}":
                    continue
                tested += 1
                extra = ({"NO_NOINDEX_HOST": host} if bad == "noindex" else
                         {"BAD_HOME_HOST": host, "BAD_HOME": bad, "FAKE_CURLRC_FOLLOW": "true"})
                result, log, _ = run("smoke-hosting", public=["iyi-try", "iyi-guides"],
                                     custom=custom, **extra)
                assert result.returncode != 0 and f"Public check {check} failed." in result.stderr, (
                    "Hosting must reject a redirect or a broken playground response", host, bad, log,
                    result.stdout, result.stderr)
            for good in ("cache-miss", "inert-siblings"):
                if case and case != f"{host}:{good}":
                    continue
                tested += 1
                result, log, _ = run("smoke-hosting", public=["iyi-try", "iyi-guides"], custom=custom,
                                     BAD_HOME_HOST=host, BAD_HOME=good)
                assert result.returncode == 0 and "Public Try Hosting smoke passed." in result.stdout, (
                    "a fresh page with live controls must pass", host, good, log, result.stdout, result.stderr)
        if not case or case == "retry":
            tested += 1
            result, log, _ = run("smoke-hosting", public=["iyi-try", "iyi-guides"],
                                 RETRY_HOME_HOST="iyi-try.web.app", IYI_TRY_PUBLIC_WAIT="20")
            requests = [line for line in log.splitlines() if "https://iyi-try.web.app/" in line and
                        "--data-urlencode _iyi_try_home_" in line]
            nonces = [line.split("--data-urlencode ", 1)[1].split()[0] for line in requests]
            assert result.returncode == 0 and len(nonces) == 2 and len(set(nonces)) == 2, (
                "each retry must use a fresh cache-busting query", nonces, log, result.stdout, result.stderr)
        assert tested, ("unknown Try home test case", case)

    if os.environ.get("IYI_TEST_FOCUS") == "home-contract":
        home_contract_tests()
        raise SystemExit(0)


    def smoke_split_tests():
        opened = ["iyi-try", "iyi-guides"]
        broken_home = {"BAD_HOME_HOST": "iyi-try.web.app", "BAD_HOME": "redirect"}

        def assert_only_direct(log):
            requests = [line for line in log.splitlines() if line.startswith("curl ")]
            assert not any("web.app" in line or "iyi.dev" in line for line in requests), (
                "direct smoke must not request Hosting or permanent origins", log)
            return requests

        def assert_only_hosting(log):
            assert not any(line.startswith("gcloud ") or
                           (line.startswith("curl ") and ".run.app" in line)
                           for line in log.splitlines()), (
                "Hosting smoke must not call gcloud or request run.app", log)

        result, log, _ = run("smoke-direct", public=opened, custom=True, **broken_home)
        requests = assert_only_direct(log)
        assert result.returncode == 0 and "Public Try direct smoke passed." in result.stdout, (
            "direct smoke must work before the Hosting release is published", log, result.stdout, result.stderr)
        for url in ("https://runner-test.run.app/execute", "https://front-test.run.app/health",
                    "https://guides-test.run.app/health", "https://front-test.run.app/api/v1/limits"):
            assert any(url in line for line in requests), ("missing direct smoke request", url, log)
        assert any("https://runner-test.run.app/execute" in line and "-X POST" in line for line in requests), log
        assert any("https://front-test.run.app/api/v1/limits" in line and
                   "Fastly-Client-IP:" in line and "X-Forwarded-For:" in line for line in requests), log

        for extra, public, failure in (
            ({"RUNNER_POST_STATUS": "200"}, opened, "runner-refused"),
            ({}, ["iyi-try"], "guides-run-health"),
            ({"SPOOF_DIRECT": "true"}, opened, "identity-direct-forged"),
            ({}, [], "front-health"),
        ):
            result, log, _ = run("smoke-direct", public=public, custom=True, **extra)
            assert_only_direct(log)
            assert result.returncode != 0 and f"Public check {failure} failed." in result.stderr, (
                "direct smoke must refuse a broken direct path", extra, public, log, result.stderr)
        for service in ("iyi-try", "iyi-guides", "iyi-try-runner"):
            result, log, _ = run("smoke-direct", public=opened, custom=True,
                                 SERVICE_URLS_JSON=json.dumps({service: "https://invalid.example"}))
            assert result.returncode != 0 and "Invalid public Try service URLs." in result.stderr and \
                "curl " not in log, ("invalid service URL must be refused", service, log, result.stderr)

        result, log, _ = run("smoke-hosting", public=opened, custom=True)
        assert_only_hosting(log)
        assert result.returncode == 0 and "Public Try Hosting smoke passed." in result.stdout, (
            "Hosting smoke must accept the playground", log, result.stdout, result.stderr)
        for url in ("https://iyi-try.web.app/", "https://iyi-try.web.app/health",
                    "https://iyi-try.web.app/openapi.json", "https://iyi-guides.web.app/health",
                    "https://iyi-guides.web.app/", "https://iyi-guides.web.app/api/v1/versions",
                    "https://iyi-guides.web.app/api/v1/limits", "https://try.iyi.dev/",
                    "https://try.iyi.dev/health", "https://try.iyi.dev/openapi.json",
                    "https://guides.iyi.dev/health", "https://guides.iyi.dev/",
                    "https://guides.iyi.dev/api/v1/versions", "https://guides.iyi.dev/api/v1/limits"):
            assert any(line.startswith("curl ") and url in line for line in log.splitlines()), (
                "missing Hosting smoke request", url, log)
        for check in ("guides-health", "guides-home", "guides-versions", "try-home", "try-health",
                      "try-openapi", "permanent-try-home", "permanent-try-health",
                      "permanent-try-openapi", "permanent-guides-health", "permanent-guides-home",
                      "permanent-guides-versions", "identity-permanent-normal", "identity-permanent-forged",
                      "identity-hosting-normal", "identity-hosting-forged"):
            assert f"Public check {check} passed." in result.stdout, ("missing Hosting check", check, result.stdout)
        result, log, _ = run("smoke-hosting", public=opened, custom=True, **broken_home)
        assert_only_hosting(log)
        assert result.returncode != 0 and "Public check try-home failed." in result.stderr, (
            "Hosting smoke must reject a redirect", log, result.stderr)


        result, log, _ = run("smoke-hosting", public=opened)
        assert_only_hosting(log)
        assert result.returncode == 0 and "Public Try Hosting smoke passed." in result.stdout and \
            "https://guides.iyi.dev/" not in log and "https://try.iyi.dev/" not in log, (
                "default Hosting smoke must skip permanent origins", log, result.stdout, result.stderr)
        for extra, failure in (
            ({"SPOOF_HOSTING": "true"}, "identity-hosting-forged"),
            ({"SPOOF_PERMANENT": "true"}, "identity-permanent-forged"),
            ({"GUIDES_DEST_STATUS": "503"}, "permanent-guides-home"),
        ):
            result, log, _ = run("smoke-hosting", public=opened, custom=True, **extra)
            assert_only_hosting(log)
            assert result.returncode != 0 and f"Public check {failure} failed." in result.stderr, (
                "Hosting smoke must refuse a broken Hosting path", extra, log, result.stderr)

        result, log, _ = run("smoke", public=opened, custom=True)
        assert result.returncode == 0 and all(message in result.stdout for message in (
            "Public Try direct smoke passed.", "Public Try Hosting smoke passed.", "Public Try smoke passed:")), (
                "combined smoke must run both checks", log, result.stdout, result.stderr)
        assert "https://runner-test.run.app/execute" in log and "https://iyi-try.web.app/" in log, log
        result, log, _ = run("smoke", public=opened, custom=True, **broken_home)
        assert result.returncode != 0 and "Public Try direct smoke passed." in result.stdout and \
            "Public check try-home failed." in result.stderr, (
                "combined smoke must reject a Hosting redirect", log, result.stdout, result.stderr)

        result, log, state = run("open", custom=True)
        assert result.returncode == 0 and sorted(state["public"]) == sorted(opened) and \
            "Public Try smoke passed:" in result.stdout, (
                "open must still grant and run the combined smoke", log, state, result.stdout, result.stderr)
        result, log, state = run("open", custom=True, **broken_home)
        assert result.returncode != 0 and state["public"] == [] and \
            "Public check try-home failed." in result.stderr and \
            "Open failed or was interrupted; quarantining Try and Guides." in result.stderr, (
                "open must still quarantine both services when Hosting smoke fails", log, state, result.stderr)

        for mode in ("", "unknown"):
            result, log, _ = run(mode, public=opened, custom=True)
            assert result.returncode == 2 and "usage: try-public.sh open|smoke|smoke-direct|smoke-hosting" \
                in result.stderr and not log, ("invalid mode must report usage", mode, log, result.stderr)

    if os.environ.get("IYI_TEST_FOCUS") != "quarantine-uniqueness":
        smoke_split_tests()
        if os.environ.get("IYI_TEST_FOCUS") == "smoke-split":
            raise SystemExit(0)
        redirect_mutation_tests()
        home_contract_tests()

    def assert_contained(result, log, state):
        assert result.returncode != 0, ("the failed open must remain failed", result.stdout, result.stderr)
        assert state["public"] == [], ("both public grants must be removed", state, log, result.stderr)
        assert state["hosting_closed"] == [] and not any(
            line.startswith("npx ") and " deploy " in line for line in log.splitlines()
        ), ("containment must leave Hosting releases unchanged", state, log)
        for url in ("https://iyi-try.web.app/health", "https://iyi-try.web.app/api/v1/limits",
                    "https://iyi-guides.web.app/health", "https://iyi-guides.web.app/installing"):
            assert any(url in line and "--data-urlencode" in line and "--dump-header" in line and
                       "Cache-Control: no-cache" in line for line in log.splitlines()), (
                "containment must check uncached dynamic routes", url, log, result.stderr)
        probe_lines = [line for line in log.splitlines() if line.startswith("curl ") and
                       "Cache-Control: no-cache" in line and "--output /dev/null" in line]
        names = [next((part.split("=", 1)[0] for part in line.split()
                       if part.startswith("_iyi_quarantine_") and part.endswith("=1")), None) for line in probe_lines]
        assert names and None not in names and len(names) == len(set(names)), (
            "every quarantine probe must use a unique query parameter name", log)
        assert "quarantine failed" not in result.stderr, (log, result.stderr)
    if os.environ.get("IYI_TEST_FOCUS") == "quarantine-uniqueness":
        result, log, state = run("open", DRIFT_AFTER_FINAL_GRANT="true")
        assert_contained(result, log, state)
        raise SystemExit(0)


    result, log, _ = run("open", GITHUB_REF="refs/heads/feature")
    assert result.returncode != 0 and log == "", ("a non-main run must refuse before any cloud call", log, result.stderr)
    result, log, _ = run("open", IYI_TRY_PUBLIC="false")
    assert result.returncode != 0 and log == "", ("a closed gate must refuse before any cloud call", log, result.stderr)

    result, log, state = run("open")
    assert result.returncode == 0, ("the open step must succeed", result.stdout, result.stderr)
    lines = log.splitlines()
    grants = [i for i, line in enumerate(lines) if "add-iam-policy-binding" in line]
    assert len(grants) == 2 and "iyi-try " in lines[grants[0]] and "iyi-guides " in lines[grants[1]], (
        "Try must open before Guides", log)
    for index in grants:
        assert lines[index - 1].startswith("gh api ") and "--condition=None" in lines[index], (
            "each unconditional grant must immediately follow a live main check", log)
    assert "add-iam-policy-binding iyi-try-runner" not in log, ("the runner must never gain a binding", log)
    assert sorted(state["public"]) == ["iyi-guides", "iyi-try"] and not state["hosting_closed"], (state, log)
    assert "Public Try smoke passed" in result.stdout, ("open must complete the smoke", result.stdout)

    for runner_member in ("allUsers", "allAuthenticatedUsers"):
        result, log, state = run("open", runner_public=runner_member)
        assert result.returncode != 0 and "add-iam-policy-binding" not in log and state["public"] == [], (
            "a public runner must refuse the open before any binding is added", log, result.stderr)
    expected_runner = "serviceAccount:iyi-try@iyi-lang.iam.gserviceaccount.com"
    for principal in ("domain:example.test", "group:other@example.test", "user:other@example.test",
                      "serviceAccount:other@example.test", "allUsers", "allAuthenticatedUsers"):
        for conditional in (False, True):
            extra = {"role": "roles/run.invoker", "members": [principal]}
            if conditional:
                extra["condition"] = {"title": "limited", "expression": "request.time < timestamp('2099-01-01T00:00:00Z')"}
            policy = {"bindings": [{"role": "roles/run.invoker", "members": [expected_runner]}, extra]}
            result, log, state = run("open", RUNNER_POLICY_JSON=json.dumps(policy))
            assert result.returncode != 0 and "add-iam-policy-binding" not in log and state["public"] == [], (
                "an unexpected runner principal must refuse the open", principal, conditional, log, result.stderr)
    policy = {"bindings": [{"role": "roles/run.invoker", "members": [expected_runner, "domain:example.test"]}]}
    result, log, state = run("open", RUNNER_POLICY_JSON=json.dumps(policy))
    assert result.returncode != 0 and "add-iam-policy-binding" not in log and state["public"] == [], (
        "the reviewer policy must refuse the open", log, result.stderr)
    for policy in (
        {"bindings": []},
        {"bindings": [{"role": "roles/run.invoker", "members": [expected_runner],
                        "condition": {"title": "limited", "expression": "true"}}]},
        {"bindings": [{"role": "roles/run.invoker", "members": [expected_runner]},
                      {"role": "roles/viewer", "members": ["user:other@example.test"]}]},
    ):
        result, log, state = run("open", RUNNER_POLICY_JSON=json.dumps(policy))
        assert result.returncode != 0 and "add-iam-policy-binding" not in log and state["public"] == [], (
            "runner policy must contain only the expected principal with an unconditional invoker grant",
            policy, log, result.stderr)
    result, log, state = run("open", RUNNER_POST_STATUS="200")
    assert result.returncode != 0 and "add-iam-policy-binding" not in log and state["public"] == [], (
        "an anonymously reachable runner must refuse the open before any binding is added", log, result.stderr)
    invalid_runner = {"apiVersion": "serving.knative.dev/v1", "kind": "Service",
                      "metadata": {"name": "iyi-try-runner",
                                   "annotations": {"run.googleapis.com/invoker-iam-disabled": True}}}
    for extra in ({"RUNNER_IAM_DISABLED_AT": "1"}, {"RUNNER_DESC_FAIL_AT": "1"},
                  {"RUNNER_DESC_JSON": "{}"}, {"RUNNER_DESC_JSON": "not JSON"},
                  {"RUNNER_DESC_JSON": json.dumps(invalid_runner)}):
        result, log, state = run("open", **extra)
        assert result.returncode != 0 and "add-iam-policy-binding" not in log and state["public"] == [], (
            "a disabled or unreadable runner IAM check must refuse the open", extra, log, result.stderr)
    result, log, state = run("open", RUNNER_EXPLICIT_FALSE="true")
    assert result.returncode == 0, ("an explicitly enabled IAM check must allow a private runner", log, result.stderr)
    for extra in ({"RUNNER_IAM_DISABLED_AT": "2"}, {"RUNNER_DESC_FAIL_AT": "2"}):
        result, log, state = run("open", **extra)
        assert_contained(result, log, state)
        assert "add-iam-policy-binding iyi-try " in log and "add-iam-policy-binding iyi-guides " not in log, (
            "a runner privacy failure between grants must stop the second grant", extra, log)
    for extra in ({"RUNNER_IAM_DISABLED_AT": "3"}, {"RUNNER_DESC_FAIL_AT": "3"}):
        result, log, state = run("open", **extra)
        assert_contained(result, log, state)
    for extra in ({"FAIL_POLICY_ONCE": "iyi-try-runner"}, {"MALFORMED_RUNNER_POLICY": "true"},
                  {"RUNNER_POLICY_JSON": '{"bindings":false}'},
                  {"RUNNER_POLICY_JSON": "{}" + chr(10) + "not JSON"},
                  {"RUNNER_POLICY_JSON": '{"bindings":[{"role":"roles/run.invoker","members":"allUsers"}]}'}):
        result, log, state = run("open", **extra)
        assert result.returncode != 0 and "add-iam-policy-binding" not in log and state["public"] == [], (
            "an unreadable runner policy must refuse the open", log, result.stderr)

    for extra in ({"GH_STALE_AT": "1"}, {"GH_FAIL_AT": "1"}, {"GH_EMPTY_AT": "1"},
                  {"GH_INVALID_AT": "1"}, {"GITHUB_SHA": ""}, {"GITHUB_SHA": "not-a-sha"}):
        result, log, state = run("open", **extra)
        assert result.returncode != 0 and "add-iam-policy-binding" not in log and state["public"] == [], (
            "a stale, failed, empty, or invalid main read must refuse every grant", extra, log, result.stderr)
    for extra in ({"GH_STALE_AT": "2"}, {"GH_FAIL_AT": "2"}, {"GH_EMPTY_AT": "2"}, {"GH_INVALID_AT": "2"}):
        result, log, state = run("open", **extra)
        assert_contained(result, log, state)
        assert "add-iam-policy-binding iyi-try " in log and "add-iam-policy-binding iyi-guides " not in log, (
            "an invalid main read between grants must close the partial opening", extra, log)

    result, log, state = run("open", DRIFT_AFTER_FINAL_GRANT="true")
    assert_contained(result, log, state)
    assert state["main_checks"] == 3 and "Public Try smoke passed" in result.stdout and \
        "add-iam-policy-binding iyi-try " in log and "add-iam-policy-binding iyi-guides " in log, (
            "main moving after the last grant and smoke must close both fronts", log, result.stdout, result.stderr)
    for extra in ({"GH_FAIL_AT": "3"}, {"GH_EMPTY_AT": "3"}, {"GH_INVALID_AT": "3"}):
        result, log, state = run("open", **extra)
        assert_contained(result, log, state)
        assert state["main_checks"] == 3 and "Public Try smoke passed" in result.stdout, (
            "an unreadable main tip after smoke must close both fronts", extra, log, result.stderr)

    for service in ("iyi-try", "iyi-guides"):
        result, log, state = run("open", FAIL_GRANT_SERVICE=service)
        assert_contained(result, log, state)

    for service, exposed in (("iyi-try", {"iyi-try"}), ("iyi-guides", {"iyi-try", "iyi-guides"})):
        result, log, state = run("open", KILL_GRANT_SERVICE=service)
        assert result.returncode == -signal.SIGKILL and set(state["public"]) == exposed, (
            "a killed open must leave its grants for independent recovery", service, result.returncode, state, log)
        assert "remove-iam-policy-binding" not in log, ("SIGKILL must bypass the EXIT trap", log)
        recovery = subprocess.run(["bash", str(ROOT / "scripts/try-quarantine.sh")], cwd=ROOT, env=base,
                                  capture_output=True, text=True)
        log = calls.read_text(encoding="utf-8")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert recovery.returncode == 0, ("independent quarantine must succeed", log, recovery.stderr)
        assert_contained(result, log, state)
    for signal_name, exit_status in (("SIGHUP", 129), ("SIGINT", 130), ("SIGTERM", 143)):
        result, log, state = run("open", TERM_GRANT_SERVICE="iyi-try", GRANT_SIGNAL=signal_name)
        assert_contained(result, log, state)
        assert result.returncode == exit_status, (
            "the termination status must survive containment", signal_name, result.returncode, result.stderr)
    result, log, state = run("open", FAIL_POLICY_ONCE="iyi-try")
    assert_contained(result, log, state)

    result, log, state = run("open", FAIL_GRANT_SERVICE="iyi-guides", DOMAIN_OWNERSHIP="OWNERSHIP_MISSING",
                             DNS_FAIL_HOST="try.iyi.dev", DNS_FAIL_PERSISTENT="true")
    assert_contained(result, log, state)
    assert "Skipping custom domain try.iyi.dev for iyi-try (OWNERSHIP_MISSING)." in result.stderr
    result, log, state = run("open", FAIL_GRANT_SERVICE="iyi-guides", DOMAIN_OWNERSHIP="OWNERSHIP_ACTIVE",
                             DNS_FAIL_HOST="try.iyi.dev", DNS_FAIL_PERSISTENT="true")
    assert result.returncode != 0 and state["public"] == [] and "quarantine failed" in result.stderr, (
        "an unreachable active domain must fail containment verification", log, result.stderr)

    result, log, _ = run("smoke", public=["iyi-try", "iyi-guides"], DNS_FAIL_HOST="try.iyi.dev",
                         DNS_FAIL_PERSISTENT="true")
    assert result.returncode == 0 and "Public Try smoke passed" in result.stdout, (result.stdout, result.stderr)
    assert "https://guides.iyi.dev/" not in log and "https://try.iyi.dev/" not in log, log
    for url in ("https://iyi-guides.web.app/", "https://iyi-guides.web.app/api/v1/versions",
                "https://iyi-guides.web.app/api/v1/limits", "https://iyi-try.web.app/",
                "https://iyi-try.web.app/health", "https://iyi-try.web.app/openapi.json"):
        assert url in log, ("default smoke must request every Hosting visitor path", url, log)
    for extra, failure in (
        ({"NO_NOINDEX_HOST": "iyi-guides.web.app"}, "guides-home"),
        ({"RUNNER_POST_STATUS": "200"}, "runner-refused"),
        ({"SPOOF_DIRECT": "true"}, "identity-direct-forged"),
        ({"SPOOF_HOSTING": "true"}, "identity-hosting-forged"),
    ):
        result, log, _ = run("smoke", public=["iyi-try", "iyi-guides"], **extra)
        assert result.returncode != 0 and f"Public check {failure} failed." in result.stderr, (
            "a broken default path must fail the smoke", extra, log, result.stderr)
    result, log, _ = run("smoke", public=["iyi-try", "iyi-guides"],
                         TF_VAR_public_base_urls='{"iyi-guides":"https://guides.iyi.dev"}')
    assert result.returncode != 0 and not log, ("invalid origins must refuse before cloud calls", log)

    result, log, _ = run("smoke", public=["iyi-try", "iyi-guides"], custom=True)
    assert result.returncode == 0 and "Public Try smoke passed" in result.stdout, (
        "custom-origin smoke must pass when both fronts are open", result.stdout, result.stderr)
    for url in ("https://try.iyi.dev/", "https://try.iyi.dev/health", "https://try.iyi.dev/openapi.json",
                "https://guides.iyi.dev/", "https://guides.iyi.dev/api/v1/versions", "https://guides.iyi.dev/api/v1/limits"):
        assert url in log, ("the smoke must request the permanent visitor path", url, log)
    assert "-X POST" in log and "https://runner-test.run.app/execute" in log, (
        "the smoke must assert the runner refuses anonymous callers", log)
    assert "/api/v1/run" not in log and "/api/v1/runs" not in log, (
        "the public smoke must not start runner work or spend daily budget", log)

    for extra, failure in (
        ({"RUNNER_POST_STATUS": "200"}, "runner-refused"),
        ({"TRY_HEALTH_STATUS": "503"}, "permanent-try-health"),
        ({"TRY_OPENAPI_STATUS": "503"}, "permanent-try-openapi"),
        ({"GUIDES_DEST_STATUS": "503"}, "permanent-guides-home"),
        ({"GUIDES_VERSIONS_STATUS": "503"}, "permanent-guides-versions"),
        ({"NO_NOINDEX_HOST": "guides.iyi.dev"}, "permanent-guides-home"),
        ({"SPOOF_DIRECT": "true"}, "identity-direct-forged"),
        ({"SPOOF_HOSTING": "true"}, "identity-hosting-forged"),
        ({"SPOOF_PERMANENT": "true"}, "identity-permanent-forged"),
    ):
        result, log, _ = run("smoke", public=["iyi-try", "iyi-guides"], custom=True, **extra)
        assert result.returncode != 0 and f"Public check {failure} failed." in result.stderr, (
            "a bad public path must fail the smoke", extra, log, result.stderr)
    result, log, _ = run("smoke", public=[])
    assert result.returncode != 0 and "Public check front-health failed." in result.stderr, (
        "a closed front must fail the anonymous smoke", result.stderr)

    for extra in ({"DNS_FAIL_HOST": "try.iyi.dev"}, {"DNS_FAIL_HOST": "guides.iyi.dev"},
                  {"GUIDES_DEST_STATUS": "503"}, {"TRY_OPENAPI_STATUS": "503"}):
        result, log, state = run("open", custom=True, **extra)
        assert_contained(result, log, state)

    for extra in ({"DNS_FAIL_HOST": "try.iyi.dev", "DNS_FAIL_PERSISTENT": "true"},
                  {"FAIL_GRANT_SERVICE": "iyi-guides", "CACHE_HIT_HOST": "iyi-guides.web.app"}):
        result, log, state = run("open", custom=True, **extra)
        assert result.returncode != 0 and state["public"] == [] and "quarantine failed" in result.stderr, (
            "unproven or cached refusal must report containment failure", extra, log, result.stderr)

print("Public Try checks main before each grant, contains failures, and verifies default and custom visitor paths.")
