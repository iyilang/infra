#!/usr/bin/env python3
"""Exercise the recovery wrapper with local fake commands."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("try-recover.sh")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "scripts").mkdir()
        (self.root / "deploy").mkdir()
        (self.root / "scripts/try-rollout.py").write_text('''import json, os, pathlib, sys
with open(os.environ["CALLS"], "a") as f: f.write("recover " + " ".join(sys.argv[1:]) + "\\n")
if os.environ.get("VERDICT") != "missing": pathlib.Path(sys.argv[3]).write_text(os.environ["VERDICT"])
sys.exit(int(os.environ.get("RECOVER_EXIT", "0")))
''')
        (self.root / "scripts/main-tip.sh").write_text('echo tip >>"$CALLS"\nexit "${TIP_EXIT:-0}"\n')
        (self.root / "scripts/try-quarantine.sh").write_text('echo quarantine >>"$CALLS"\nexit "${QUARANTINE_EXIT:-0}"\n')
        self.calls = self.root / "calls"
        self.env = {**os.environ, "CALLS": str(self.calls), "RUNNER_TEMP": str(self.root), "GITHUB_SHA": "a" * 40,
                    "VERDICT": json.dumps({"quarantine": False, "reason": "restored", "unverifiable": []})}

    def run_recovery(self, flag='{"zero_downtime":true}', gate='{"public":true}', args=(), **extra):
        (self.root / "deploy/try-release.json").write_text(flag)
        (self.root / "deploy/try-guides.json").write_text(gate)
        self.calls.write_text("")
        result = subprocess.run(["bash", str(SCRIPT), *args], cwd=self.root, env=self.env | extra,
                                capture_output=True, text=True)
        lines = self.calls.read_text().splitlines()
        return result, ["recover" if line.startswith("recover ") else line for line in lines], lines

    def test_own_record_recovery_ignores_stale_main_tip(self):
        result, calls, _ = self.run_recovery(TIP_EXIT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["recover"])

    def test_job_checks_main_tip_before_quarantine(self):
        value = json.dumps({"quarantine": True, "reason": "closed", "unverifiable": []})
        result, calls, raw = self.run_recovery(args=("--job",), VERDICT=value, TIP_EXIT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["recover", "tip"])
        self.assertTrue(raw[0].endswith(" --job"))

    def test_quarantine_verdict_requires_current_main(self):
        value = json.dumps({"quarantine": True, "reason": "closed", "unverifiable": []})
        result, calls, _ = self.run_recovery(VERDICT=value)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["recover", "tip", "quarantine"])

    def test_failed_recovery_keeps_unknown_public_state(self):
        result, calls, _ = self.run_recovery(VERDICT="missing", RECOVER_EXIT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["recover"])

    def test_closed_gate_with_missing_verdict_quarantines_after_tip_check(self):
        result, calls, _ = self.run_recovery(gate='{"public":false}', VERDICT="missing", RECOVER_EXIT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["recover", "tip", "quarantine"])

    def test_invalid_release_flag_refuses_before_any_command(self):
        for flag in ('{}', '{"zero_downtime":false,"other":1}',
                     '{"zero_downtime":false,"zero_downtime":true}', '{"zero_downtime":"false"}'):
            with self.subTest(flag=flag):
                result, calls, _ = self.run_recovery(flag=flag)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])

    def test_unknown_third_revision_does_not_quarantine(self):
        value = json.dumps({"quarantine": False, "reason": "unknown", "unverifiable": ["third revision"]})
        result, calls, _ = self.run_recovery(VERDICT=value, RECOVER_EXIT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["recover"])

    def test_invalid_verdict_does_not_quarantine_public_gate(self):
        result, calls, _ = self.run_recovery(VERDICT='{"quarantine":"true"}')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["recover"])

    def test_quarantine_failure_is_reported(self):
        value = json.dumps({"quarantine": True, "reason": "closed", "unverifiable": []})
        result, calls, _ = self.run_recovery(VERDICT=value, QUARANTINE_EXIT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["recover", "tip", "quarantine"])

    def test_closed_gate_quarantines_even_if_verdict_is_false(self):
        value = json.dumps({"quarantine": False, "reason": "unverifiable", "unverifiable": ["traffic"]})
        result, calls, _ = self.run_recovery(gate='{"public":false}', VERDICT=value, RECOVER_EXIT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["recover", "tip", "quarantine"])

    def test_wrapper_passes_validated_gate_to_recovery_child(self):
        child = self.root / "scripts/try-rollout.py"
        content = child.read_text()
        child.write_text(content.replace(
            'sys.exit(int(os.environ.get("RECOVER_EXIT", "0")))',
            'assert os.environ.get("IYI_TRY_PUBLIC") == os.environ["EXPECTED_GATE"]\n'
            'sys.exit(int(os.environ.get("RECOVER_EXIT", "0")))'))
        for gate_value in ("true", "false"):
            with self.subTest(gate=gate_value):
                result, calls, _ = self.run_recovery(
                    gate='{"public":' + gate_value + '}', EXPECTED_GATE=gate_value, IYI_TRY_PUBLIC="stale")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls[0], "recover")

    def test_nonzero_recovery_still_honors_quarantine_verdict(self):
        value = json.dumps({"quarantine": True, "reason": "rollback incomplete", "unverifiable": ["traffic"]})
        result, calls, _ = self.run_recovery(VERDICT=value, RECOVER_EXIT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["recover", "tip", "quarantine"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
