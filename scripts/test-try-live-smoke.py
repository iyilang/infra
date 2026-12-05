#!/usr/bin/env python3
"""Exercise bounded promotion smokes with fake Cloud Run and HTTP."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    for name in ("deploy", "bin"):
        (tmp / name).mkdir()
    images = json.loads((ROOT / "deploy/images.json").read_text())
    (tmp / "deploy/images.json").write_text(json.dumps(images))
    (tmp / "bin/gcloud").write_text('''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
name = args[3]
if "--format=json" in args:
    value = "https://candidate-tag.run.app" if os.environ.get("BAD_RUNNER_URL") == "1" else "https://iyi-try-runner-test.run.app"
    print(json.dumps({"spec":{"template":{"spec":{"containers":[{"env":[{"name":"RUNNER_URL","value":value}]}]}}}}))
else: print("https://" + name + "-test.run.app")
''')
    (tmp / "bin/date").write_text('''#!/usr/bin/env python3
import os, pathlib
print(pathlib.Path(os.environ["CLOCK"]).read_text())
''')
    (tmp / "bin/sleep").write_text('''#!/usr/bin/env python3
import os, pathlib, sys
p=pathlib.Path(os.environ["CLOCK"]); p.write_text(str(int(p.read_text()) + int(sys.argv[1])))
''')
    (tmp / "bin/curl").write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
url = next(x for x in args if x.startswith("https://"))
method = args[args.index("--request")+1]
key = method + " " + url.split("?", 1)[0]
p = pathlib.Path(os.environ["COUNTS"]); counts = json.loads(p.read_text()); n = counts.get(key, 0); counts[key] = n + 1; p.write_text(json.dumps(counts))
if url.endswith("/execute"): status, body = "403", ""
elif url.endswith("/api/v1/run"): status, body = "200", json.dumps({"phase":"run","exit_code":0,"stdout":"hello, iyi\\n"})
elif url.endswith("/api/v1/limits"):
    bad = os.environ.get("BAD_IDENTITY") == "1" and "Fastly-Client-IP: 192.0.2.1" in args
    status, body = "200", json.dumps({"client":{"ip":"192.0.2.1" if bad else "unknown","source":"shared"},"global":{"daily_runner_seconds":36000,"runner_slots":1}})
elif url.endswith("/openapi.json"): status, body = "200", '{"openapi":"3.1.0"}'
elif "/guides.json?" in url:
    stale = os.environ.get("STALE_GUIDES") == "always" or (os.environ.get("STALE_GUIDES") == "once" and n == 0)
    status, body = "200", json.dumps({"commit":"0" * 40 if stale else os.environ["GUIDES_COMMIT"]})
elif "iyi-guides" in url: status, body = "200", "ok"
else: status, body = "200", '{"status":"ok"}'
if os.environ.get("FAIL_KEY") == key:
    planned = os.environ.get("FAIL_STATUSES", "503").split(",")
    status = planned[min(n, len(planned)-1)]
pathlib.Path(args[args.index("--output")+1]).write_text(body)
sys.stdout.write(status)
if os.environ.get("FAIL_KEY") == key and n == 0 and os.environ.get("FAIL_RC"):
    sys.exit(int(os.environ["FAIL_RC"]))
''')
    for command in (tmp / "bin").iterdir(): command.chmod(0o755)
    clock, counts = tmp / "clock", tmp / "counts"
    env = os.environ | {"PATH": str(tmp / "bin") + os.pathsep + os.environ["PATH"], "CLOCK": str(clock),
                        "COUNTS": str(counts), "GUIDES_COMMIT": images["guides"]["commit"],
                        "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
                        "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang"}

    def run(service, **extra):
        clock.write_text("1000000")
        counts.write_text("{}")
        result = subprocess.run(["bash", str(ROOT / "scripts/try-live-smoke.sh"), service], cwd=tmp,
                                env=env | extra, capture_output=True, text=True)
        return result, json.loads(counts.read_text()), int(clock.read_text()) - 1000000

    for service in ("iyi-try-runner", "iyi-try", "iyi-guides"):
        result, seen, _ = run(service)
        assert result.returncode == 0, (service, result.stdout, result.stderr, seen)
    hello = "POST https://iyi-try-test.run.app/api/v1/run"
    result, seen, _ = run("iyi-try", BAD_RUNNER_URL="1")
    assert result.returncode != 0 and not seen, "a tagged runner URL must never survive promotion"
    result, seen, _ = run("iyi-try", BAD_IDENTITY="1")
    assert result.returncode != 0 and hello not in seen, "forged identity failure must stop before a run"
    result, seen, elapsed = run("iyi-try-runner", FAIL_KEY=hello, FAIL_STATUSES="503,200")
    assert result.returncode == 0 and seen[hello] == 2 and elapsed == 5
    result, seen, elapsed = run("iyi-try-runner", FAIL_KEY=hello, FAIL_STATUSES="403,200")
    assert result.returncode != 0 and seen[hello] == 1 and elapsed == 0, "a POST 403 must not retry"
    result, seen, elapsed = run("iyi-try-runner", FAIL_KEY=hello, FAIL_STATUSES="200", FAIL_RC="7")
    assert result.returncode == 0 and seen[hello] == 2 and elapsed == 5
    result, seen, elapsed = run("iyi-try-runner", FAIL_KEY=hello, FAIL_STATUSES="200", FAIL_RC="60")
    assert result.returncode != 0 and seen[hello] == 1 and elapsed == 0, "certificate errors must not retry a POST"
    result, seen, elapsed = run("iyi-guides", STALE_GUIDES="once")
    assert result.returncode == 0 and seen["GET https://iyi-guides-test.run.app/guides.json"] == 2 and elapsed == 5
    result, seen, elapsed = run("iyi-guides", STALE_GUIDES="always")
    assert result.returncode != 0 and elapsed < 180 and seen["GET https://iyi-guides-test.run.app/guides.json"] <= 36
print("Promotion smokes enforce runner identity, safe POST retries, and a shared deadline.")
