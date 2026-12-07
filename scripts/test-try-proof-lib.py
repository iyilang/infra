#!/usr/bin/env python3
"""Run the shell proof primitives against a recording curl executable."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

LIB = Path(__file__).resolve().with_name("try-proof-lib.sh")
TOKEN = "secret-proof-token"

CURL = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
p = pathlib.Path(os.environ["CALLS"])
calls = json.loads(p.read_text())
stdin = sys.stdin.read() if "--config" in args else ""
calls.append({"args": args, "auth_on_stdin": stdin == 'header = "Authorization: Bearer secret-proof-token"\n',
              "auth_in_env": any("secret-proof-token" in value for value in os.environ.values())})
p.write_text(json.dumps(calls))
n = len(calls) - 1
statuses = os.environ.get("STATUSES", "200").split(",")
status = statuses[min(n, len(statuses) - 1)]
pathlib.Path(args[args.index("--output") + 1]).write_text("response")
print(status, end="")
if n == 0 and os.environ.get("FIRST_RC"):
    sys.exit(int(os.environ["FIRST_RC"]))
'''


class ProofLibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        curl = self.path / "curl"
        curl.write_text(CURL)
        curl.chmod(0o755)
        clock = self.path / "date"
        clock.write_text("#!/bin/sh\nprintf '1000000\\n'\n")
        clock.chmod(0o755)
        self.calls = self.path / "calls.json"
        self.calls.write_text("[]")
        self.env = os.environ | {
            "PATH": str(self.path) + os.pathsep + os.environ["PATH"],
            "CALLS": str(self.calls),
            "IYI_TRY_COMPAT_TOKEN": TOKEN, "IYI_TRY_PROOF_INTERVAL": "0",
        }

    def request(self, method, statuses, first_rc="", auth="compat", options=()):
        command = ('set -euo pipefail; source "$1"; export -n IYI_TRY_COMPAT_TOKEN; '
                   'try_proof_init; try_request "$2" "$3" https://proof.invalid/health 200 "$4" "${@:5}"')
        result = subprocess.run(["bash", "-c", command, "test", str(LIB), auth, method,
                                 str(self.path / "body"), *options], env=self.env | {
                                     "STATUSES": statuses, "FIRST_RC": first_rc,
                                 }, capture_output=True, text=True)
        calls = json.loads(self.calls.read_text())
        self.assertNotIn(TOKEN, result.stdout + result.stderr + json.dumps(calls))
        return result, calls

    def test_get_retries_transient_status(self):
        result, calls = self.request("GET", "503,200")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertTrue(call["auth_on_stdin"])
            self.assertFalse(call["auth_in_env"])
            self.assertEqual(call["args"][0], "--disable")

    def test_get_retries_transport_and_stops_at_three(self):
        result, calls = self.request("GET", "200", first_rc="7")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 2)
        self.calls.write_text("[]")
        result, calls = self.request("GET", "503")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 3)

    def test_post_never_retries(self):
        for status, rc in (("503,200", ""), ("200", "7"), ("403,200", "")):
            with self.subTest(status=status, rc=rc):
                self.calls.write_text("[]")
                result, calls = self.request("POST", status, first_rc=rc)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(calls), 1)

    def test_public_request_has_no_authorization(self):
        result, calls = self.request("GET", "200", auth="public")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("--config", calls[0]["args"])
        self.assertFalse(calls[0]["auth_in_env"])

    def test_timeouts_obey_remaining_deadline(self):
        self.env["IYI_TRY_PROOF_DEADLINE"] = "1000003"
        result, calls = self.request("GET", "200", auth="public")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = calls[0]["args"]
        self.assertLessEqual(int(args[args.index("--connect-timeout") + 1]), 3)
        self.assertLessEqual(int(args[args.index("--max-time") + 1]), 3)

    def test_unsafe_request_options_are_refused_before_curl(self):
        for option in ("--insecure", "-k", "-kL", "--location", "--retry=2"):
            with self.subTest(option=option):
                self.calls.write_text("[]")
                result, calls = self.request("POST", "200", auth="public", options=(option,))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])

    def test_service_and_tag_origins_are_strict(self):
        command = 'source "$1"; try_valid_run_url "$2" "$3" "$4"'
        tag = "t" + "a" * 24
        cases = [
            ("https://iyi-try-proof-abcd-uc.a.run.app", "iyi-try-proof", "service", True),
            (f"https://{tag}---iyi-try-runner-abcd-uc.a.run.app", "iyi-try-runner", "tag", True),
            ("https://iyi-try-proof-abcd.run.app/x", "iyi-try-proof", "service", False),
            ("https://iyi-try-proof-abcd.run.app.evil.test", "iyi-try-proof", "service", False),
            ("https://iyi-try-proof-abcd.run.app@evil.test", "iyi-try-proof", "service", False),
            ("https://iyi-try-proof-abcd.run.app:443", "iyi-try-proof", "service", False),
            ("https://iyi-try-proof-abcd..run.app", "iyi-try-proof", "service", False),
            (f"https://{tag}---iyi-try-proof-abcd.run.app", "iyi-try-proof", "service", False),
            ("https://iyi-try-runner-abcd.run.app", "iyi-try", "service", False),
            ("https://iyi-try-proof-abcd.run.app", "iyi-try", "service", False),
            ("https://iyi-try-runner-abcd.run.app", "iyi-try-runner", "tag", False),
            (f"https://{tag}---iyi-try-abcd.run.app", "iyi-try-runner", "tag", False),
            (f"https://{tag}---iyi-try-runner-abcd.run.app", "iyi-try", "tag", False),
            (f"https://{tag}---iyi-try-proof-abcd.run.app", "iyi-try", "tag", False),
        ]
        for url, service, kind, valid in cases:
            with self.subTest(url=url):
                result = subprocess.run(["bash", "-c", command, "test", str(LIB), url, service, kind],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, valid)

    def test_invalid_deadline_and_interval_refused(self):
        command = 'source "$1"; try_proof_init'
        for name, value in (("IYI_TRY_PROOF_DEADLINE", "1+2"), ("IYI_TRY_PROOF_INTERVAL", "31")):
            result = subprocess.run(["bash", "-c", command, "test", str(LIB)],
                                    env=self.env | {name: value}, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
