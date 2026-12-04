#!/usr/bin/env python3
"""Exercise the public Try open and anonymous smoke with local gcloud and curl stubs."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
GATE = json.loads((ROOT / "deploy/try-guides.json").read_text(encoding="utf-8"))
assert GATE == {"public": False}, "the committed public gate must stay closed on this branch"
preview = json.loads((ROOT / "hosting/try.firebase.json").read_text(encoding="utf-8"))
live = json.loads((ROOT / "hosting/try-public.firebase.json").read_text(encoding="utf-8"))
assert live["hosting"].pop("redirects") == [{"source": "/", "destination": "https://guides.iyi.dev/", "type": 302}], (
    "the live Try configuration may add only a root redirect to Guides")
assert live == preview, "the live Try configuration must otherwise match the preview configuration"

GCLOUD = '''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with pathlib.Path(os.environ["CALLS"]).open("a", encoding="utf-8") as log:
    log.write("gcloud " + " ".join(args) + "\\n")
state_path = pathlib.Path(os.environ["STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
urls = {"iyi-try": "https://front-test.run.app", "iyi-guides": "https://guides-test.run.app",
        "iyi-try-runner": "https://runner-test.run.app"}
if args[:3] == ["run", "services", "describe"] and args[3] in urls and "--format=value(status.url)" in args:
    print(urls[args[3]])
    sys.exit(0)
if args[:3] == ["run", "services", "get-iam-policy"] and args[3] in urls:
    if args[3] == "iyi-try-runner":
        members = ["allUsers"] if state.get("runner_public") else []
    else:
        members = ["allUsers"] if args[3] in state["public"] else []
    members.append("serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com")
    print(json.dumps({"bindings": [{"role": "roles/run.invoker", "members": members}], "etag": "stub"}))
    sys.exit(0)
if args[:3] == ["run", "services", "add-iam-policy-binding"] and args[3] in ("iyi-try", "iyi-guides"):
    if "--member=allUsers" in args and "--role=roles/run.invoker" in args:
        if args[3] not in state["public"]:
            state["public"].append(args[3])
        state_path.write_text(json.dumps(state), encoding="utf-8")
        sys.exit(0)
sys.exit(1)
'''

CURL = '''#!/usr/bin/env python3
import json, os, pathlib, sys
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


url = next((arg for arg in args if arg.startswith("https://")), "")
forged = any(arg.startswith(("Fastly-Client-IP:", "X-Forwarded-For:")) for arg in args)
headers = ["HTTP/2 200", "x-robots-tag: noindex, nofollow"]
body = ""
status = 200


def identity(surface):
    spoof = forged and os.environ.get("SPOOF_" + surface.upper()) == "true"
    return json.dumps({"client": {"ip": "192.0.2.1" if spoof else "unknown", "source": "shared"},
                       "global": {"daily_runner_seconds": 36000, "runner_slots": 1}})


if url.startswith("https://runner-test.run.app/"):
    if option("-X") == "POST" and url.endswith("/execute"):
        status = int(os.environ.get("RUNNER_POST_STATUS", "403"))
    else:
        status = 404
elif url.startswith("https://front-test.run.app/"):
    path = url[len("https://front-test.run.app"):]
    if "iyi-try" not in public:
        status = 403
    elif path == "/health":
        body = json.dumps({"status": "ok"})
    elif path == "/api/v1/limits":
        body = identity("direct")
    else:
        status = 404
elif url.startswith("https://guides-test.run.app/health"):
    if "iyi-guides" not in public:
        status = 403
    else:
        body = "ok"
elif url.startswith("https://iyi-guides.web.app/"):
    path = url[len("https://iyi-guides.web.app"):] or "/"
    if "iyi-guides" not in public:
        status = 403
    elif path == "/health":
        body = "ok"
    elif path == "/":
        body = "<!doctype html>"
    elif path == "/api/v1/versions":
        body = json.dumps({"versions": [{"version": "0.22.0"}]})
    elif path == "/api/v1/limits":
        body = identity("hosting")
    else:
        status = 404
elif url.startswith("https://iyi-try.web.app/"):
    path = url[len("https://iyi-try.web.app"):] or "/"
    if path == "/":
        status = 302
        headers = ["HTTP/2 302", "location: " + os.environ.get("REDIRECT_LOCATION", "https://guides.iyi.dev/"),
                   "x-robots-tag: noindex, nofollow"]
    elif "iyi-try" not in public:
        status = 403
    elif path == "/health":
        body = json.dumps({"status": "ok"})
    elif path == "/openapi.json":
        body = json.dumps({"openapi": "3.1.0"})
    else:
        status = 404
else:
    status = 599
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
    (bin_dir / "gcloud").write_text(GCLOUD, encoding="utf-8")
    (bin_dir / "curl").write_text(CURL, encoding="utf-8")
    for command in bin_dir.iterdir():
        command.chmod(0o755)
    state_path = tmp / "state.json"
    calls = tmp / "calls"
    base = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "CALLS": str(calls), "STATE": str(state_path),
        "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang",
        "TF_VAR_try_accounts_ready": "true", "IYI_TRY_PUBLIC": "true",
        "TF_VAR_try_daily_runner_seconds": "36000", "IYI_TRY_PUBLIC_WAIT": "0",
    }

    def run(mode, public=(), runner_public=False, **extra):
        state_path.write_text(json.dumps({"public": list(public), "runner_public": runner_public}), encoding="utf-8")
        calls.write_text("", encoding="utf-8")
        result = subprocess.run(["bash", str(script), mode], cwd=ROOT, env=base | extra,
                                capture_output=True, text=True)
        return result, calls.read_text(encoding="utf-8"), json.loads(state_path.read_text(encoding="utf-8"))

    result, log, _ = run("open", GITHUB_REF="refs/heads/feature")
    assert result.returncode != 0 and log == "", ("a non-main run must refuse before any cloud call", log, result.stderr)

    result, log, _ = run("open", IYI_TRY_PUBLIC="false")
    assert result.returncode != 0 and log == "", ("a closed gate must refuse before any cloud call", log, result.stderr)

    result, log, state = run("open")
    assert result.returncode == 0, ("the open step must succeed", result.stdout, result.stderr)
    first = log.find("add-iam-policy-binding iyi-try ")
    second = log.find("add-iam-policy-binding iyi-guides ")
    assert 0 <= first < second, ("Try must open before Guides", log)
    assert "add-iam-policy-binding iyi-try-runner" not in log, ("the runner must never gain a binding", log)
    assert "--member=allUsers" in log and "--role=roles/run.invoker" in log, ("open must grant only allUsers run.invoker", log)
    assert sorted(state["public"]) == ["iyi-guides", "iyi-try"], ("open must grant exactly the two fronts", state)

    result, log, state = run("open", runner_public=True)
    assert result.returncode != 0 and "add-iam-policy-binding" not in log and state["public"] == [], (
        "a public runner must refuse the open before any binding is added", log, result.stderr)

    result, log, state = run("smoke", public=["iyi-try", "iyi-guides"])
    assert result.returncode == 0 and "Public Try smoke passed" in result.stdout, (
        "the anonymous smoke must pass when both fronts are open", result.stdout, result.stderr)
    assert "POST https://runner-test.run.app/execute" in log or "--request POST" in log or "-X POST" in log, (
        "the smoke must assert the runner refuses anonymous callers", log)
    assert "/api/v1/run" not in log and "/api/v1/runs" not in log, (
        "the public smoke must not start runner work or spend daily budget", log)

    result, log, _ = run("smoke", public=["iyi-try", "iyi-guides"], RUNNER_POST_STATUS="200")
    assert result.returncode != 0 and "Public check runner-refused failed." in result.stderr, (
        "an anonymously accepted runner must fail the smoke", result.stderr)

    result, log, _ = run("smoke", public=["iyi-try", "iyi-guides"], REDIRECT_LOCATION="https://try.iyi.dev/")
    assert result.returncode != 0 and "Public check try-root-redirect failed." in result.stderr, (
        "the Try root must redirect only to Guides", result.stderr)

    result, log, _ = run("smoke", public=["iyi-try", "iyi-guides"], SPOOF_DIRECT="true")
    assert result.returncode != 0 and "Public check identity-direct-forged failed." in result.stderr, (
        "a forged direct address must not change the identity", result.stderr)

    result, log, _ = run("smoke", public=["iyi-try", "iyi-guides"], SPOOF_HOSTING="true")
    assert result.returncode != 0 and "Public check identity-hosting-forged failed." in result.stderr, (
        "a forged Hosting address must not change the identity", result.stderr)

    result, log, _ = run("smoke", public=[])
    assert result.returncode != 0 and "Public check front-health failed." in result.stderr, (
        "a closed front must fail the anonymous smoke", result.stderr)

print("Public Try opens Try before Guides, refuses a public runner, and proves anonymous refusal and shared identity.")
