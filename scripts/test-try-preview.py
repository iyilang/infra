#!/usr/bin/env python3
"""Exercise private preview admission and cleanup with local stubs."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    scripts = tmp / "scripts"
    scripts.mkdir()
    (scripts / "try-preview-smoke.sh").symlink_to(root / "scripts/try-preview-smoke.sh")
    (scripts / "smoke.sh").write_text('''#!/bin/bash
printf 'smoke %s %s %s\\n' "$IYI_TRY_PROOF_URL" "$IYI_GUIDES_PROOF_URL" "$IYI_TRY_PROOF_MODE" >> "$CALLS"
exit "$SMOKE_EXIT"
''', encoding="utf-8")
    (scripts / "try-release.sh").write_text('''#!/bin/bash
printf 'release %s\\n' "$IYI_TRY_PROOF_PASSED" >> "$CALLS"
''', encoding="utf-8")
    (scripts / "try-rollout.py").write_text(
        'import os,sys\nwith open(os.environ["CALLS"], "a") as f: f.write(" ".join(sys.argv[1:]) + "\\n")\n',
        encoding="utf-8")
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    (bin_dir / "npx").write_text('''#!/bin/bash
printf 'npx %s\\n' "$*" >> "$CALLS"
if [[ "$*" == *hosting:channel:deploy* ]]; then
  if [[ "$*" == *hosting/try.firebase.json* ]]; then site=iyi-try; else site=iyi-guides; fi
  printf '{"status":"success","result":{"%s":{"site":"%s","url":"https://%s--proof-42-1-x.web.app"}}}\\n' "$site" "$site" "$site"
fi
''', encoding="utf-8")
    (bin_dir / "gcloud").write_text('#!/bin/bash\nprintf "%s\\n" cleanup-fake\n', encoding="utf-8")
    (bin_dir / "curl").write_text('''#!/bin/bash
printf 'curl %s\\n' "$*" >> "$CALLS"
if [[ "$*" == *'--request DELETE'* ]]; then cat >/dev/null; printf 404; else printf '%s server=stub cache-control= age= x-cache= x-served-by=' "$HTTP_STATUS"; fi
''', encoding="utf-8")
    for command in bin_dir.iterdir():
        command.chmod(0o755)
    log = tmp / "calls"
    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "CALLS": str(log),
        "IYI_TRY_MODE": "closed",
        "TF_VAR_try_accounts_ready": "true", "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra",
        "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang",
        "GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "1", "IYI_TRY_PROOF_TOKEN": "front-secret",
        "IYI_GUIDES_PROOF_TOKEN": "guides-secret", "HTTP_STATUS": "403",
        "TF_VAR_service_images": json.dumps({"iyi-try": "front", "iyi-try-runner": "runner", "iyi-guides": "guides"}),
    }
    entry = root / "scripts/try-private-proof.sh"
    failed = subprocess.run(["bash", str(entry)], cwd=tmp, env=env | {"SMOKE_EXIT": "1"}, capture_output=True, text=True)
    calls = log.read_text()
    assert failed.returncode != 0 and "smoke https://iyi-try--" in calls and "release " not in calls, (calls, failed.stderr)
    assert "front-secret" not in calls and "guides-secret" not in calls, "proof tokens must not appear in CLI arguments"
    log.write_text("")
    passed = subprocess.run(["bash", str(entry)], cwd=tmp, env=env | {"SMOKE_EXIT": "0"}, capture_output=True, text=True)
    calls = log.read_text()
    assert passed.returncode == 0 and "smoke https://iyi-try--" in calls and "release " not in calls, (calls, passed.stderr)
    log.write_text("")
    public = subprocess.run(["bash", str(entry)], cwd=tmp, env=env | {"SMOKE_EXIT": "0", "HTTP_STATUS": "200"}, capture_output=True, text=True)
    calls = log.read_text()
    assert public.returncode != 0 and "smoke " not in calls and "release " not in calls, (calls, public.stderr)
print("Private Try previews reject anonymous access and never invoke public release.")

# Exercise propagation and cleanup using a fake clock, never live Hosting.
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    scripts = tmp / "scripts"
    scripts.mkdir()
    (scripts / "try-preview-smoke.sh").symlink_to(root / "scripts/try-preview-smoke.sh")
    (scripts / "smoke.sh").write_text('#!/bin/bash\necho smoke >> "$CALLS"\nexit "${SMOKE_EXIT:-0}"\n', encoding="utf-8")
    (scripts / "try-release.sh").write_text('#!/bin/bash\necho release >> "$CALLS"\n', encoding="utf-8")
    (scripts / "try-rollout.py").write_text(
        'import os,sys\nwith open(os.environ["CALLS"], "a") as f: f.write(" ".join(sys.argv[1:]) + "\\n")\n',
        encoding="utf-8")
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    (bin_dir / "npx").write_text('''#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
site = "iyi-try" if "hosting/try.firebase.json" in args else "iyi-guides"
if "hosting:channel:deploy" in args:
    print(json.dumps({"status": "success", "result": {site: {"site": site, "url": f"https://{site}--proof-42-1-x.web.app"}}}))
''', encoding="utf-8")
    (bin_dir / "gcloud").write_text(
        '#!/bin/sh\n[ "${GCLOUD_FAIL:-false}" != true ] || exit 1\nprintf "%s\\n" cleanup-secret\n',
        encoding="utf-8")
    (bin_dir / "date").write_text('''#!/usr/bin/env python3
import os
from pathlib import Path
print(Path(os.environ["CLOCK"]).read_text())
''', encoding="utf-8")
    (bin_dir / "sleep").write_text('''#!/usr/bin/env python3
import os, sys
from pathlib import Path
p = Path(os.environ["CLOCK"])
p.write_text(str(int(p.read_text()) + int(sys.argv[1])))
''', encoding="utf-8")
    (bin_dir / "curl").write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if "--config" in args:
    assert "cleanup-secret" in sys.stdin.read()
url = next((x for x in args if x.startswith("https://")), "")
calls = Path(os.environ["CALLS"])
if "DELETE" in args:
    calls.open("a").write(f"DELETE {url}\\n")
    print(os.environ.get("DELETE_STATUS", "200"), end="")
else:
    site = "try" if "iyi-try--" in url else "guides"
    no_cache = any(args[i] == "-H" and i + 1 < len(args) and args[i + 1].lower() == "cache-control: no-cache"
                   for i in range(len(args)))
    calls.open("a").write(f"GET {site} {url} no-cache={no_cache}\\n")
    counts = Path(os.environ["COUNTS"])
    data = json.loads(counts.read_text())
    index = data.get(site, 0)
    data[site] = index + 1
    counts.write_text(json.dumps(data))
    statuses = os.environ[site.upper() + "_STATUSES"].split(",")
    status = statuses[min(index, len(statuses) - 1)]
    ages = os.environ.get(site.upper() + "_AGES", "").split(",")
    caches = os.environ.get(site.upper() + "_CACHES", "").split("|")
    age = ages[min(index, len(ages) - 1)]
    cache = caches[min(index, len(caches) - 1)]
    print(status + f" server=stub cache-control= age={age} x-cache={cache} x-served-by=", end="")
    if os.environ.get("CURL_FAIL_WITH_STATUS") == "true":
        sys.exit(7)
''', encoding="utf-8")
    for command in bin_dir.iterdir():
        command.chmod(0o755)
    calls = tmp / "calls"
    counts = tmp / "counts"
    clock = tmp / "clock"
    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "CALLS": str(calls), "COUNTS": str(counts), "CLOCK": str(clock),
        "IYI_TRY_MODE": "closed",
        "TF_VAR_try_accounts_ready": "true", "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang",
        "GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "1",
        "IYI_TRY_PROOF_TOKEN": "front-secret", "IYI_GUIDES_PROOF_TOKEN": "guides-secret",
        "TF_VAR_service_images": json.dumps({"iyi-try": "front", "iyi-try-runner": "runner", "iyi-guides": "guides"}),
    }

    def probe(try_statuses, guides_statuses="403", **extra):
        calls.write_text("")
        counts.write_text("{}")
        clock.write_text("1000000")
        result = subprocess.run(["bash", str(root / "scripts/try-private-proof.sh")], cwd=tmp,
                                env=env | {"TRY_STATUSES": try_statuses, "GUIDES_STATUSES": guides_statuses} | extra,
                                capture_output=True, text=True)
        return result, json.loads(counts.read_text()), calls.read_text(), int(clock.read_text()) - 1000000

    result, counts_seen, log, elapsed = probe("404,403")
    assert result.returncode == 0 and counts_seen == {"try": 2, "guides": 1} and elapsed == 5, (
        "a propagated preview must reach the proof", result.stdout, result.stderr, counts_seen, elapsed)
    assert "smoke" in log and "release" not in log
    requests = [line.split() for line in log.splitlines() if line.startswith("GET ")]
    try_urls = [parts[2] for parts in requests if parts[1] == "try"]
    assert len(try_urls) == 2 and len(set(try_urls)) == 2, ("each retry needs a unique URL", try_urls)
    assert all("/health?proof-attempt=" in parts[2] and parts[3] == "no-cache=True"
               for parts in requests), ("anonymous probes must bypass cached 404s", requests)
    for site, channel in (("iyi-try", "proof-42-1"), ("iyi-guides", "proof-42-1"),
                          ("iyi-try", "proof-46963280770-1")):
        assert f"/sites/{site}/channels/{channel}" in log, ("cleanup target missing", site, channel)
    assert all(secret not in result.stdout + result.stderr + log for secret in (
        "front-secret", "guides-secret", "cleanup-secret"))

    result, counts_seen, log, elapsed = probe("403", TRY_AGES="12", TRY_CACHES="HIT")
    assert result.returncode != 0 and 1 < counts_seen["try"] <= 25 and elapsed <= 120, (
        "a cached 403 must fail within the shared deadline", result.stdout, counts_seen, elapsed)
    assert "smoke" not in log and "release" not in log, "a cached 403 must never reach smoke"
    for age, cache in (("0", "hit"), ("12", "MISS"), ("0", "MISS, HIT")):
        result, counts_seen, log, elapsed = probe("403,200", TRY_AGES=age, TRY_CACHES=cache)
        assert result.returncode != 0 and counts_seen["try"] == 2 and elapsed == 5 and "smoke" not in log, (
            "each stale cache signal must reject a 403", age, cache, result.stdout, counts_seen)
    result, counts_seen, log, elapsed = probe("401,403", TRY_AGES="12,0", TRY_CACHES="HIT|MISS")
    assert result.returncode == 0 and counts_seen == {"try": 2, "guides": 1} and elapsed == 5 and "smoke" in log, (
        "a fresh denial after a cached denial must reach smoke", result.stdout, counts_seen, elapsed)

    result, counts_seen, log, elapsed = probe("404")
    assert result.returncode != 0 and "HTTP 404" in result.stderr and 1 < counts_seen["try"] <= 25, (
        "permanent 404 must fail after bounded retries", result.stderr, counts_seen)
    assert elapsed <= 120 and "release" not in log
    result, counts_seen, _, elapsed = probe(",".join(["404"] * 20 + ["403"]), "503")
    assert result.returncode != 0 and counts_seen == {"try": 21, "guides": 4} and elapsed == 115, (
        "both preview channels must share one retry budget", counts_seen, elapsed)
    result, counts_seen, _, elapsed = probe("404,200")
    assert result.returncode != 0 and "HTTP 200" in result.stderr and counts_seen["try"] == 2 and elapsed == 5
    result, counts_seen, _, elapsed = probe("200")
    assert result.returncode != 0 and counts_seen["try"] == 1 and elapsed == 0
    result, counts_seen, log, _ = probe("403", CURL_FAIL_WITH_STATUS="true")
    assert result.returncode != 0 and counts_seen["try"] == 1 and "release" not in log, (
        "a transport error must not turn a 403 into proof", result.stdout, result.stderr)
    result, _, _, _ = probe("403", DELETE_STATUS="403")
    assert result.returncode == 0 and "::warning::" in result.stdout + result.stderr, (
        "cleanup failures must warn without failing the proof", result.stdout, result.stderr)
    result, _, _, _ = probe("403", DELETE_STATUS="404")
    assert result.returncode == 0 and "::warning::" not in result.stdout + result.stderr, (
        "already-absent channels must not warn", result.stdout, result.stderr)
    result, _, log, _ = probe("403", GCLOUD_FAIL="true")
    assert result.returncode == 0 and "::warning::" in result.stderr and "DELETE " not in log, (
        "a missing cleanup credential must warn without attempting deletion", result.stderr, log)
print("Preview propagation retries are bounded and cleanup failures remain visible.")
