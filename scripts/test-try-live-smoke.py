#!/usr/bin/env python3
"""Exercise live promotion smokes with fake curl and service-only gcloud reads."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/try-live-smoke.sh"
FRONT = "https://iyi-try-test-uc.a.run.app"
RUNNER = "https://iyi-try-runner-test-uc.a.run.app"
GUIDES = "https://iyi-guides-test-uc.a.run.app"
TAG = "https://t" + "a" * 24 + "---iyi-try-runner-test-uc.a.run.app"

GCLOUD = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
p = pathlib.Path(os.environ["GCLOUD_CALLS"])
record = json.loads(p.read_text()); record.append(args); p.write_text(json.dumps(record))
if args[:3] != ["run", "services", "describe"]: sys.exit(8)
name = args[3]
if "--format=json" in args:
    value = os.environ["BAD_RUNNER"] if os.environ.get("BAD_RUNNER") else os.environ["CANONICAL_RUNNER"]
    print(json.dumps({"spec": {"template": {"spec": {"containers": [{"env": [{"name": "RUNNER_URL", "value": value}]}]}}}}))
else:
    print({"iyi-try": os.environ["CANONICAL_FRONT"], "iyi-try-runner": os.environ["CANONICAL_RUNNER"],
           "iyi-guides": os.environ["CANONICAL_GUIDES"]}[name])
'''

CURL = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
url = args[-1]
method = args[args.index("--request") + 1]
log = pathlib.Path(os.environ["CALLS"])
calls = json.loads(log.read_text())
key = method + " " + url
n = sum(call["key"] == key for call in calls)
calls.append({"key": key, "args": args, "authorization": any("authorization" in a.lower() for a in args),
              "secret_in_env": any("secret-proof-token" in v for v in os.environ.values())})
log.write_text(json.dumps(calls))
if url.endswith("/execute"):
    status, body = os.environ.get("RUNNER_STATUS", "403"), ""
elif url.endswith("/api/v1/run"):
    status, body = "200", json.dumps({"phase": "run", "exit_code": 0, "stdout": "hello, iyi\n"})
elif url.endswith("/api/v1/limits"):
    forged = "Fastly-Client-IP: 192.0.2.1" in args
    ip = "192.0.2.1" if forged and os.environ.get("BAD_IDENTITY") == "1" else "unknown"
    status, body = "200", json.dumps({"client": {"ip": ip, "source": "shared"}, "global": {"daily_runner_seconds": 36000, "runner_slots": 1}})
elif url.endswith("/api/v1/versions"):
    status, body = "200", json.dumps({"versions": [{"version": "0.22.0"}]})
elif url.endswith("/openapi.json"):
    status, body = "200", '{"openapi":"3.1.0"}'
elif url.endswith("/guides.json"):
    status, body = "200", json.dumps({"commit": "0" * 40 if os.environ.get("BAD_COMMIT") == "1" else os.environ["GUIDES_COMMIT"]})
elif "iyi-guides-" in url:
    status, body = "200", "ok" if url.endswith("/health") else "<html>Guides</html>"
else:
    status, body = "200", '{"status":"ok"}'
if os.environ.get("FAIL_KEY") == key:
    planned = os.environ.get("FAIL_STATUSES", "503").split(",")
    status = planned[min(n, len(planned) - 1)]
pathlib.Path(args[args.index("--output") + 1]).write_text(body)
print(status, end="")
if os.environ.get("FAIL_KEY") == key and n == 0 and os.environ.get("FAIL_RC"):
    sys.exit(int(os.environ["FAIL_RC"]))
'''


class LiveSmokeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        (self.path / "deploy").mkdir()
        self.images = json.loads((ROOT / "deploy/images.json").read_text())
        self.images_path = self.path / "deploy/images.json"
        self.images_path.write_text(json.dumps(self.images))
        for name, script in (("curl", CURL), ("gcloud", GCLOUD)):
            p = self.path / name
            p.write_text(script)
            p.chmod(0o755)
        self.calls = self.path / "calls"
        self.gcloud_calls = self.path / "gcloud-calls"
        self.env = os.environ | {
            "PATH": str(self.path) + os.pathsep + os.environ["PATH"],
            "CALLS": str(self.calls), "GCLOUD_CALLS": str(self.gcloud_calls),
            "CANONICAL_FRONT": FRONT, "CANONICAL_RUNNER": RUNNER, "CANONICAL_GUIDES": GUIDES,
            "GUIDES_COMMIT": self.images["guides"]["commit"],
            "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang", "IYI_TRY_PROOF_INTERVAL": "0",
            "TF_VAR_try_daily_runner_seconds": "36000",
            "IYI_TRY_DIRECT_URL": FRONT, "IYI_TRY_RUNNER_URL": RUNNER, "IYI_GUIDES_API_URL": FRONT,
            "IYI_GUIDES_DIRECT_URL": GUIDES, "IYI_TRY_COMPAT_TOKEN": "secret-proof-token",
        }

    def run_smoke(self, service, remove=(), **extra):
        self.calls.write_text("[]")
        self.gcloud_calls.write_text("[]")
        env = self.env | extra
        for name in remove:
            env.pop(name, None)
        result = subprocess.run(["bash", str(SCRIPT), service], cwd=self.path, env=env,
                                capture_output=True, text=True)
        calls = json.loads(self.calls.read_text())
        gcloud = json.loads(self.gcloud_calls.read_text())
        self.assertTrue(all(not c["authorization"] and not c["secret_in_env"] for c in calls))
        self.assertTrue(all(c[:3] == ["run", "services", "describe"] for c in gcloud))
        return result, calls, gcloud

    def test_each_promotion_denies_runner_and_executes_hello(self):
        for service in ("iyi-try-runner", "iyi-try", "iyi-guides"):
            with self.subTest(service=service):
                result, calls, _ = self.run_smoke(service)
                self.assertEqual(result.returncode, 0, result.stderr)
                keys = [call["key"] for call in calls]
                self.assertEqual(keys[0], "POST " + RUNNER + "/execute")
                self.assertEqual(keys.count("POST " + FRONT + "/api/v1/run"), 1)
                self.assertIn("GET " + FRONT + "/api/v1/versions", keys)
                self.assertNotIn("GET " + GUIDES + "/api/v1/versions", keys)

    def test_service_urls_fall_back_to_service_describe(self):
        names = ("IYI_TRY_DIRECT_URL", "IYI_TRY_RUNNER_URL", "IYI_GUIDES_API_URL", "IYI_GUIDES_DIRECT_URL")
        result, _, gcloud = self.run_smoke("iyi-guides", remove=names)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call[3] for call in gcloud], ["iyi-try", "iyi-try-runner", "iyi-guides"])

    def test_anonymous_runner_must_refuse(self):
        result, calls, _ = self.run_smoke("iyi-try-runner", RUNNER_STATUS="200")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 1)

    def test_promoted_try_template_must_name_canonical_runner(self):
        result, calls, _ = self.run_smoke("iyi-try", BAD_RUNNER=TAG)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])

    def test_identity_and_guides_commit_fail_closed(self):
        for service, extra in (("iyi-try", {"BAD_IDENTITY": "1"}), ("iyi-guides", {"BAD_COMMIT": "1"})):
            with self.subTest(service=service):
                result, calls, _ = self.run_smoke(service, **extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("POST " + FRONT + "/api/v1/run", [c["key"] for c in calls])

    def test_post_is_not_retried_on_http_or_transport_failure(self):
        key = "POST " + FRONT + "/api/v1/run"
        for extra in ({"FAIL_STATUSES": "503,200"}, {"FAIL_STATUSES": "200", "FAIL_RC": "7"}):
            with self.subTest(extra=extra):
                result, calls, _ = self.run_smoke("iyi-try-runner", FAIL_KEY=key, **extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(sum(c["key"] == key for c in calls), 1)

    def test_get_retry_is_bounded(self):
        key = "GET " + FRONT + "/health"
        result, calls, _ = self.run_smoke("iyi-try-runner", FAIL_KEY=key, FAIL_STATUSES="503,200")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sum(c["key"] == key for c in calls), 2)
        result, calls, _ = self.run_smoke("iyi-try-runner", FAIL_KEY=key, FAIL_STATUSES="503")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(sum(c["key"] == key for c in calls), 3)

    def test_invalid_env_or_image_pin_fails_before_http(self):
        for extra in ({"IYI_TRY_RUNNER_URL": TAG}, {"IYI_TRY_DIRECT_URL": ""},
                      {"IYI_GUIDES_API_URL": GUIDES}, {"IYI_GUIDES_DIRECT_URL": GUIDES + "/bad"},
                      {"TF_VAR_try_daily_runner_seconds": "1+2"}, {"TF_VAR_try_daily_runner_seconds": "0"},
                      {"TF_VAR_try_daily_runner_seconds": "2147483648"}, {"GITHUB_REF": "refs/heads/other"}):
            with self.subTest(extra=extra):
                result, calls, _ = self.run_smoke("iyi-guides", **extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])
        self.images["guides"]["commit"] = "bad"
        self.images_path.write_text(json.dumps(self.images))
        result, calls, _ = self.run_smoke("iyi-guides")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
