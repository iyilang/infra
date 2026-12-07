#!/usr/bin/env python3
"""Exercise compatibility proof against fake Cloud Run and fixture responses."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/try-compat-proof.sh"
TOKEN = "secret-proof-token"
PROOF = "https://iyi-try-proof-test-uc.a.run.app"
TAG = "https://t" + "a" * 24 + "---iyi-try-runner-test-uc.a.run.app"

CURL = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
url = args[-1]
method = args[args.index("--request") + 1]
auth = "--config" in args
stdin = sys.stdin.read() if auth else ""
log = pathlib.Path(os.environ["CALLS"])
calls = json.loads(log.read_text())
calls.append({"url": url, "method": method, "args": args,
              "auth_ok": stdin == 'header = "Authorization: Bearer secret-proof-token"\n',
              "token_in_env": any("secret-proof-token" in value for value in os.environ.values())})
log.write_text(json.dumps(calls))
status, body = "200", ""
if "iyi-try-runner" in url:
    status = os.environ.get("RUNNER_STATUS", "403")
elif "raw.githubusercontent.com" in url:
    body = pathlib.Path(os.environ["MANIFEST"]).read_text() if url.endswith("expect-confined.txt") else "puts 1\n"
elif url.endswith("/health") and not auth:
    status = os.environ.get("PROOF_ANON_STATUS", "403")
elif url.endswith("/health"):
    body = json.dumps({"status": "ok"})
elif url.endswith("/versions"):
    body = json.dumps({"versions": [{"version": "0.22.0"}]})
elif url.endswith("/limits"):
    body = json.dumps({"client": {"ip": "unknown", "source": "shared"}, "global": {"daily_runner_seconds": 36000, "runner_slots": 1}})
elif url.endswith("/run"):
    hostile = any("hostile-request.json" in arg for arg in args)
    if hostile:
        stdout = pathlib.Path(os.environ["HOSTILE"]).read_text()
        if os.environ.get("BAD_HOSTILE") == "1": stdout = stdout.replace("runtime-net: REFUSED", "runtime-net: LEAK")
        body = json.dumps({"phase": "run", "exit_code": 0, "timed_out": False, "stdout_truncated": False, "stdout": stdout})
    else:
        body = json.dumps({"phase": "run", "exit_code": 0, "stdout": "hello, iyi\n"})
        status = os.environ.get("HELLO_STATUS", "200")
pathlib.Path(args[args.index("--output") + 1]).write_text(body)
print(status, end="")
if url.endswith("/run") and os.environ.get("POST_RC"):
    sys.exit(int(os.environ["POST_RC"]))
'''


class CompatProofTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        (self.path / "deploy").mkdir()
        self.images = json.loads((ROOT / "deploy/images.json").read_text())
        self.images_path = self.path / "deploy/images.json"
        self.images_path.write_text(json.dumps(self.images))
        spec = importlib.util.spec_from_file_location("probe_validator", ROOT / "scripts/check-try-probes.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        entries = [f"{name}: {verdict}" for name, verdict in module.REQUIRED.items()]
        (self.path / "manifest").write_text("\n".join(entries) + "\n")
        (self.path / "hostile").write_text("\n".join("PROBE " + entry for entry in entries) + "\nLESSON_OK sum=20\n")
        curl = self.path / "curl"
        curl.write_text(CURL)
        curl.chmod(0o755)
        self.calls = self.path / "calls.json"
        self.calls.write_text("[]")
        self.env = os.environ | {
            "PATH": str(self.path) + os.pathsep + os.environ["PATH"], "CALLS": str(self.calls),
            "MANIFEST": str(self.path / "manifest"), "HOSTILE": str(self.path / "hostile"),
            "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang", "IYI_TRY_PROOF_INTERVAL": "0",
            "TF_VAR_try_daily_runner_seconds": "36000",
            "IYI_TRY_COMPAT_TOKEN": TOKEN, "IYI_TRY_PROOF_SERVICE_URL": PROOF, "IYI_TRY_RUNNER_TAG_URL": TAG,
        }

    def run_proof(self, **extra):
        self.calls.write_text("[]")
        result = subprocess.run(["bash", str(SCRIPT)], cwd=self.path, env=self.env | extra,
                                capture_output=True, text=True)
        calls = json.loads(self.calls.read_text())
        self.assertNotIn(TOKEN, result.stdout + result.stderr + json.dumps(calls))
        self.assertNotIn(TAG, result.stdout + result.stderr)
        self.assertTrue(all(not call["token_in_env"] for call in calls))
        return result, calls

    def test_old_front_proves_tagged_runner_and_pinned_hostile_fixture(self):
        result, calls = self.run_proof()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((calls[0]["method"], calls[0]["url"]), ("POST", TAG + "/execute"))
        self.assertEqual((calls[1]["method"], calls[1]["url"]), ("GET", PROOF + "/health"))
        self.assertFalse(calls[0]["auth_ok"] or calls[1]["auth_ok"])
        authenticated = [call for call in calls if "--config" in call["args"]]
        self.assertEqual(len(authenticated), 5)
        self.assertTrue(all(call["auth_ok"] and call["url"].startswith(PROOF + "/") for call in authenticated))
        fixtures = [call["url"] for call in calls if "raw.githubusercontent.com" in call["url"]]
        self.assertEqual(len(fixtures), 2)
        self.assertTrue(all(self.images["try-runner"]["commit"] in url for url in fixtures))
        self.assertEqual(sum(call["method"] == "POST" and call["url"] == PROOF + "/api/v1/run" for call in calls), 2)

    def test_runner_or_proof_service_open_to_anonymous_is_rejected(self):
        for extra in ({"RUNNER_STATUS": "200"}, {"RUNNER_STATUS": "401"}, {"PROOF_ANON_STATUS": "200"}):
            with self.subTest(extra=extra):
                result, calls = self.run_proof(**extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any("--config" in call["args"] for call in calls))

    def test_failed_hello_post_is_never_retried(self):
        for extra in ({"HELLO_STATUS": "503"}, {"POST_RC": "7"}):
            with self.subTest(extra=extra):
                result, calls = self.run_proof(**extra)
                self.assertNotEqual(result.returncode, 0)
                posts = [c for c in calls if c["url"] == PROOF + "/api/v1/run"]
                self.assertEqual(len(posts), 1)

    def test_bad_hostile_result_is_rejected(self):
        result, _ = self.run_proof(BAD_HOSTILE="1")
        self.assertNotEqual(result.returncode, 0)

    def test_malformed_fixture_pin_fails_before_http(self):
        self.images["try-runner"]["commit"] = "refs/heads/main"
        self.images_path.write_text(json.dumps(self.images))
        result, calls = self.run_proof()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])

    def test_invalid_inputs_fail_before_http(self):
        for extra in ({"IYI_TRY_PROOF_SERVICE_URL": PROOF + "/health"},
                      {"IYI_TRY_PROOF_SERVICE_URL": PROOF + ".evil.test"},
                      {"IYI_TRY_RUNNER_TAG_URL": "https://iyi-try-runner-test.run.app"},
                      {"IYI_TRY_COMPAT_TOKEN": 'x"\nheader = "other: bad'},
                      {"TF_VAR_try_daily_runner_seconds": "1+2"}, {"TF_VAR_try_daily_runner_seconds": "0"},
                      {"TF_VAR_try_daily_runner_seconds": "2147483648"},
                      {"GITHUB_REF": "refs/heads/other"}):
            with self.subTest(extra=extra):
                result, calls = self.run_proof(**extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
