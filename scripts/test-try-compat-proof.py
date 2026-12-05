#!/usr/bin/env python3
"""Prove both compatibility targets and hostile refusal using fake HTTP."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("probes", ROOT / "scripts/check-try-probes.py")
probes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probes)
entries = [f"{name}: {verdict}" for name, verdict in probes.REQUIRED.items()]
manifest = "\n".join(entries) + "\n"
hostile = "\n".join("PROBE " + item for item in entries) + "\nLESSON_OK sum=20\n"

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    for name in ("scripts", "deploy", "bin"):
        (tmp / name).mkdir()
    (tmp / "scripts/check-try-probes.py").symlink_to(ROOT / "scripts/check-try-probes.py")
    (tmp / "scripts/try-rollout.py").write_text('''import os, sys
with open(os.environ["CALLS"], "a") as f: f.write("driver " + " ".join(sys.argv[1:]) + "\\n")
''')
    images = json.loads((ROOT / "deploy/images.json").read_text())
    (tmp / "deploy/images.json").write_text(json.dumps(images))
    (tmp / "manifest").write_text(manifest)
    (tmp / "hostile").write_text(hostile)
    tag = "a" * 24
    stage = {"tx": "42-1", "mode": "zero-downtime", "fixtures_commit": images["try-runner"]["commit"],
             "front": {"candidate": True, "revision": "front-new", "live_revision": "front-old"},
             "guides": {"candidate": True, "revision": "guides-new", "live_revision": "guides-old"},
             "runner": {"candidate": True, "revision": "runner-new", "live_revision": "runner-old"},
             "proof": {"old_url": f"https://t{tag}o---iyi-try-proof-test.run.app",
                       "new_url": f"https://t{tag}n---iyi-try-proof-test.run.app",
                       "old_revision": "proof-old", "new_revision": "proof-new"}}
    (tmp / "iyi-try-stage.json").write_text(json.dumps(stage))
    curl = tmp / "bin/curl"
    curl.write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with open(os.environ["CALLS"], "a") as f: f.write("curl " + json.dumps(args) + "\\n")
url = next(x for x in args if x.startswith("https://"))
def arg(name): return args[args.index(name)+1] if name in args else None
if "--config" in args:
    assert "secret-token" in sys.stdin.read()
    if url.endswith("/health"): body = json.dumps({"status":"ok"}); phase = "health"
    elif url.endswith("/versions"): body = json.dumps({"versions":[{"version":"0.22.0"}]}); phase = "versions"
    elif url.endswith("/limits"): body = json.dumps({"client":{"ip":"unknown","source":"shared"},"global":{"daily_runner_seconds":36000,"runner_slots":1}}); phase = "limits"
    elif any("hostile-request.json" in x for x in args):
        stdout = pathlib.Path(os.environ["HOSTILE"]).read_text()
        if os.environ.get("BAD_HOSTILE") == "1": stdout = stdout.replace("runtime-net: REFUSED errno=97", "runtime-net: LEAK")
        body = json.dumps({"phase":"run","exit_code":0,"timed_out":False,"stdout_truncated":False,"stdout":stdout}); phase = "hostile"
    else: body = json.dumps({"phase":"run","exit_code":0,"stdout":"hello, iyi\\n"}); phase = "hello"
    status = "503" if os.environ.get("FAIL_PHASE") == phase else "200"
else:
    status = "200"
    body = pathlib.Path(os.environ["MANIFEST"]).read_text() if url.endswith("expect-confined.txt") else "puts 1\\n"
output = arg("--output") or arg("-o")
if output: pathlib.Path(output).write_text(body)
else: sys.stdout.write(body)
if arg("--write-out"): sys.stdout.write(status)
''')
    curl.chmod(0o755)
    calls = tmp / "calls"
    evidence = tmp / "iyi-try-evidence.jsonl"
    env = os.environ | {"PATH": str(tmp / "bin") + os.pathsep + os.environ["PATH"], "CALLS": str(calls),
                        "HOSTILE": str(tmp / "hostile"), "MANIFEST": str(tmp / "manifest"), "RUNNER_TEMP": str(tmp),
                        "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
                        "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang", "IYI_TRY_COMPAT_TOKEN": "secret-token"}

    def run(kind, **extra):
        calls.write_text("")
        evidence.unlink(missing_ok=True)
        result = subprocess.run(["bash", str(ROOT / "scripts/try-compat-proof.sh"), kind], cwd=tmp,
                                env=env | extra, capture_output=True, text=True)
        log = calls.read_text()
        assert "secret-token" not in log + result.stdout + result.stderr
        assert tag not in result.stdout + result.stderr
        return result, log, [json.loads(line) for line in evidence.read_text().splitlines()] if evidence.exists() else []

    for kind in ("old", "new"):
        result, log, records = run(kind)
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert f"driver evidence compat-{kind}" in log and len(records) == 1
        record = records[0]
        assert record["bound"]["proof"] == f"proof-{kind}" and record["bound"]["runner"] == "runner-new"
        assert record["bound"]["front"] == ("front-old" if kind == "old" else "front-new")
        assert record["observations"] == dict.fromkeys(("health", "versions", "limits", "hello", "hostile"), 200)
        assert evidence.stat().st_mode & 0o777 == 0o600
    for extra in ({"FAIL_PHASE": "health"}, {"FAIL_PHASE": "hello"}, {"BAD_HOSTILE": "1"}):
        result, log, records = run("new", **extra)
        assert result.returncode != 0 and not records and "driver evidence" not in log, (extra, result.stderr)
    stage["proof"]["old_url"] = stage["proof"]["new_url"]
    (tmp / "iyi-try-stage.json").write_text(json.dumps(stage))
    result, log, records = run("old")
    assert result.returncode != 0 and not records and "curl " not in log
print("Compatibility proofs bind both revisions and reject unsafe or incomplete runs.")
