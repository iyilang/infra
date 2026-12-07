#!/usr/bin/env python3
"""Exercise the recovery wrapper with local fake commands.

Closed context: IYI_TRY_MODE=closed, or a release or public flag that is false,
missing, malformed, wrong-typed or duplicate-keyed. It never calls GCS or the
driver. In-job it quarantines without a main-tip check, as the baseline's direct
quarantine step does. Under --job it checks main first and refuses a stale
revision before any write.

Zero-downtime context: any other mode with both flags true. The own record rolls
back without a main-tip check. A quarantine verdict quarantines without a tip
check in-job and with one under --job. An absent or invalid verdict never
quarantines.
"""
import collections
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("try-recover.sh")
Run = collections.namedtuple("Run", "rc stderr calls raw")
IN_JOB = ()
JOB = ("--job",)
OPEN_FLAG = '{"zero_downtime":true}'
OPEN_GATE = '{"public":true}'
# (release flag, public gate, kind). None means the file does not exist.
FLAG_SETS = (
    (OPEN_FLAG, OPEN_GATE, "open"),
    ('{"zero_downtime":false}', OPEN_GATE, "closed"),
    (OPEN_FLAG, '{"public":false}', "closed"),
    (None, OPEN_GATE, "invalid"),
    ("{", OPEN_GATE, "invalid"),
    ('{"zero_downtime":"false"}', OPEN_GATE, "invalid"),
    ('{"zero_downtime":false,"zero_downtime":true}', OPEN_GATE, "invalid"),
    (OPEN_FLAG, None, "invalid"),
    (OPEN_FLAG, "not-json", "invalid"),
    (OPEN_FLAG, '{"public":"true"}', "invalid"),
    (OPEN_FLAG, '{"public":false,"public":true}', "invalid"),
)
NOT_OPEN_FLAGS = tuple((flag, gate) for flag, gate, kind in FLAG_SETS if kind != "open")
# Closed by mode, or by a closed, missing or invalid flag. None may reach the driver.
CONTAINING_CASES = (
    ("closed", (OPEN_FLAG, OPEN_GATE)),
    (None, ('{"zero_downtime":false}', OPEN_GATE)),
    (None, (OPEN_FLAG, '{"public":false}')),
    ("zero-downtime", (OPEN_FLAG, '{"public":false}')),
    (None, (None, OPEN_GATE)),
)
VERDICT_QUARANTINE = json.dumps({"quarantine": True, "reason": "closed", "unverifiable": []})
VERDICT_RESTORED = json.dumps({"quarantine": False, "reason": "restored", "unverifiable": []})
ROLLOUT_FAKE = '''import json, os, pathlib, sys
with open(os.environ["CALLS"], "a") as f: f.write("recover " + " ".join(sys.argv[1:]) + "\\n")
if os.environ.get("GCS_STATUS") == "503":
    print("GCS: HTTP 503 Service Unavailable", file=sys.stderr)
    pathlib.Path(sys.argv[3]).write_text(json.dumps({
        "quarantine": False, "reason": "state unknown", "unverifiable": ["recovery failed"]
    }))
    sys.exit(1)
if os.environ.get("VERDICT") != "missing": pathlib.Path(sys.argv[3]).write_text(os.environ["VERDICT"])
sys.exit(int(os.environ.get("RECOVER_EXIT", "0")))
'''
MAIN_TIP_FAKE = ('echo tip >>"$CALLS"\n'
                 '[[ $# == 2 && $1 == --require && $2 == "$GITHUB_SHA" ]] || exit 97\n'
                 'if ! grep -qx auth "$CALLS"; then exit "${TIP_PRE_EXIT:-${TIP_EXIT:-0}}"; fi\n'
                 'exit "${TIP_EXIT:-0}"\n')
QUARANTINE_FAKE = 'echo quarantine >>"$CALLS"\nexit "${QUARANTINE_EXIT:-0}"\n'


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "scripts").mkdir()
        (self.root / "deploy").mkdir()
        (self.root / "scripts/try-rollout.py").write_text(ROLLOUT_FAKE)
        (self.root / "scripts/main-tip.sh").write_text(MAIN_TIP_FAKE)
        (self.root / "scripts/try-quarantine.sh").write_text(QUARANTINE_FAKE)
        (self.root / "scripts/try-recover.sh").symlink_to(SCRIPT.resolve())
        self.calls = self.root / "calls"
        self.env = {"PATH": os.environ.get("PATH", ""), "CALLS": str(self.calls),
                    "RUNNER_TEMP": str(self.root), "GITHUB_SHA": "a" * 40,
                    "VERDICT": VERDICT_RESTORED}

    def case_env(self, mode, flags, extra):
        for name, content in zip(("try-release.json", "try-guides.json"), flags):
            path = self.root / "deploy" / name
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(content)
        env = {**self.env, **extra}
        if mode is not None:
            env["IYI_TRY_MODE"] = mode
        self.calls.write_text("")
        return env

    def result(self, rc, stderr):
        raw = self.calls.read_text().splitlines()
        calls = ["recover" if line.startswith("recover ") else line for line in raw]
        return Run(rc, stderr, calls, raw)

    def run_recovery(self, mode=None, flags=(OPEN_FLAG, OPEN_GATE), args=(), **extra):
        env = self.case_env(mode, flags, extra)
        done = subprocess.run(["bash", str(SCRIPT), *args], cwd=self.root, env=env,
                              capture_output=True, text=True)
        return self.result(done.returncode, done.stderr)

    def run_baseline(self, args=(), **extra):
        """Replay the main workflow's checkout, admission, setup and quarantine order."""
        tip = 'bash scripts/main-tip.sh --require "$GITHUB_SHA"'
        steps = ["bash scripts/try-quarantine.sh"]
        if args:
            steps = ['echo checkout >> "$CALLS"', tip, 'echo auth >> "$CALLS"',
                     '[[ "${AUTH_EXIT:-0}" == 0 ]]', 'echo cloud-setup >> "$CALLS"',
                     'echo node-setup >> "$CALLS"', tip, *steps]
        self.calls.write_text("")
        done = subprocess.run(["bash", "-e", "-c", "\n".join(steps)], cwd=self.root,
                              env={**self.env, **extra}, capture_output=True, text=True)
        return self.result(done.returncode, done.stderr)

    def run_standalone(self, mode=None, flags=(OPEN_FLAG, OPEN_GATE), **extra):
        """Replay the actual parsed standalone steps, replacing only Actions with local markers."""
        workflow = SCRIPT.resolve().parents[1] / ".github/workflows/terraform.yml"
        parsed = subprocess.check_output(
            ["ruby", "-rjson", "-ryaml", "-e",
             "puts JSON.generate(YAML.safe_load_file(ARGV.fetch(0)))", str(workflow)], text=True)
        steps = json.loads(parsed)["jobs"]["recover-failed-apply"]["steps"]
        actions = {"actions/checkout": "checkout", "google-github-actions/auth": "auth",
                   "google-github-actions/setup-gcloud": "cloud-setup",
                   "actions/setup-node": "node-setup"}
        env = self.case_env(mode, flags, extra)
        for item in steps:
            self.assertNotIn("if", item)
            self.assertIs(item.get("continue-on-error", False), False)
            if "uses" in item:
                marker = actions[item["uses"].split("@", 1)[0]]
                with self.calls.open("a") as log:
                    log.write(marker + "\n")
                if marker == "auth" and env.get("AUTH_EXIT", "0") != "0":
                    return self.result(int(env["AUTH_EXIT"]), "authentication failed")
            else:
                self.assertNotIn("shell", item)
                done = subprocess.run(["bash", "-e", "-c", item["run"]], cwd=self.root,
                                      env=env, capture_output=True, text=True)
                if done.returncode:
                    return self.result(done.returncode, done.stderr)
        return self.result(0, "")

    def assert_contained(self, run, job, stale):
        if job and stale:
            self.assertNotEqual(run.rc, 0, run.stderr)
            self.assertEqual(run.calls, ["tip"])
            return
        self.assertEqual(run.rc, 0, run.stderr)
        self.assertEqual(run.calls, ["tip", "quarantine"] if job else ["quarantine"])

    def test_explicit_closed_mode_contains_for_every_flag_state(self):
        for flag, gate, _ in FLAG_SETS:
            for args in (IN_JOB, JOB):
                for stale in (False, True):
                    with self.subTest(flag=flag, gate=gate, args=args, stale=stale):
                        run = self.run_recovery(mode="closed", flags=(flag, gate), args=args,
                                                GCS_STATUS="503", TIP_EXIT="1" if stale else "0")
                        self.assert_contained(run, bool(args), stale)

    def test_closed_or_invalid_flags_contain_without_a_closed_mode(self):
        # Each closed or invalid flag set runs once, under an unclassified or a zero-downtime mode.
        for index, (flag, gate) in enumerate(NOT_OPEN_FLAGS):
            mode = ("", "zero-downtime")[index % 2]
            for args in (IN_JOB, JOB):
                for stale in (False, True):
                    with self.subTest(mode=mode, flag=flag, gate=gate, args=args, stale=stale):
                        run = self.run_recovery(mode=mode, flags=(flag, gate), args=args,
                                                GCS_STATUS="503", TIP_EXIT="1" if stale else "0")
                        self.assert_contained(run, bool(args), stale)

    def test_open_flags_with_a_non_closed_mode_run_the_driver_without_main_tip(self):
        for mode in ("", "zero-downtime", "disabled", "Closed"):
            for args in (IN_JOB, JOB):
                for gcs_failed in (False, True):
                    with self.subTest(mode=mode, args=args, gcs_failed=gcs_failed):
                        extra = {"GCS_STATUS": "503"} if gcs_failed else {}
                        run = self.run_recovery(mode=mode, args=args, TIP_EXIT="1", **extra)
                        self.assertEqual(run.calls, ["recover"])
                        self.assertEqual(run.raw[0].endswith(" --job"), bool(args))
                        self.assertEqual(run.rc != 0, gcs_failed, run.stderr)

    def test_in_job_closed_containment_on_stale_main_makes_no_tip_or_gcs_call(self):
        # Main moved after Open, so the tip is stale. In-job still quarantines both fronts.
        for mode, flags in CONTAINING_CASES:
            with self.subTest(mode=mode, flags=flags):
                run = self.run_recovery(mode=mode, flags=flags, TIP_EXIT="1", GCS_STATUS="503")
                self.assertEqual(run.rc, 0, run.stderr)
                self.assertEqual(run.calls, ["quarantine"])

    def test_job_closed_containment_refuses_stale_main_before_quarantine(self):
        for mode, flags in CONTAINING_CASES:
            with self.subTest(mode=mode, flags=flags):
                run = self.run_recovery(mode=mode, flags=flags, args=JOB, TIP_EXIT="1",
                                        GCS_STATUS="503")
                self.assertNotEqual(run.rc, 0)
                self.assertEqual(run.calls, ["tip"])
                self.assertIn("Refusing quarantine for a stale or unknown main revision.", run.stderr)

    def test_closed_containment_matches_baseline_direct_steps(self):
        for args in (IN_JOB, JOB):
            for stale in (False, True):
                for quarantine_exit in ("0", "1"):
                    for mode, flags in CONTAINING_CASES[:3]:
                        with self.subTest(args=args, stale=stale, quarantine_exit=quarantine_exit,
                                          mode=mode, flags=flags):
                            extra = {"TIP_EXIT": "1" if stale else "0",
                                     "QUARANTINE_EXIT": quarantine_exit}
                            baseline = self.run_baseline(args, **extra)
                            runner = self.run_standalone if args else self.run_recovery
                            wrapper = runner(mode=mode, flags=flags, GCS_STATUS="503", **extra)
                            self.assertEqual(wrapper.calls, baseline.calls)
                            self.assertEqual(wrapper.rc == 0, baseline.rc == 0, wrapper.stderr)

    def test_closed_standalone_admission_matches_baseline_on_tip_transitions(self):
        # Refusal at admission must remain fatal even if main is current after setup.
        for before, after, auth in (("1", "0", "0"), ("19", "0", "0"),
                                    ("0", "1", "0"), ("0", "19", "0"),
                                    ("0", "0", "19"), ("0", "0", "0")):
            with self.subTest(before=before, after=after, auth=auth):
                extra = {"TIP_PRE_EXIT": before, "TIP_EXIT": after, "AUTH_EXIT": auth}
                baseline = self.run_baseline(JOB, **extra)
                candidate = self.run_standalone(mode="closed", GCS_STATUS="503", **extra)
                self.assertEqual(candidate.calls, baseline.calls)
                self.assertEqual(candidate.rc == 0, baseline.rc == 0)
                if before != "0":
                    self.assertEqual(candidate.calls, ["checkout", "tip"])
                    self.assertNotEqual(candidate.rc, 0)

    def test_standalone_owned_rollback_runs_on_stale_main(self):
        run = self.run_standalone(mode="zero-downtime", TIP_PRE_EXIT="1", TIP_EXIT="1")
        self.assertEqual(run.rc, 0, run.stderr)
        self.assertEqual(run.calls, ["checkout", "auth", "cloud-setup", "node-setup", "recover"])

    def test_closed_containment_reports_quarantine_failure(self):
        for args, calls in ((IN_JOB, ["quarantine"]), (JOB, ["tip", "quarantine"])):
            with self.subTest(args=args):
                run = self.run_recovery(mode="closed", args=args, QUARANTINE_EXIT="1")
                self.assertNotEqual(run.rc, 0)
                self.assertEqual(run.calls, calls)
                self.assertIn("Try quarantine failed after recovery.", run.stderr)

    def test_own_record_recovery_ignores_stale_main_tip(self):
        for args in (IN_JOB, JOB):
            with self.subTest(args=args):
                run = self.run_recovery(mode="zero-downtime", args=args, TIP_EXIT="1")
                self.assertEqual(run.rc, 0, run.stderr)
                self.assertEqual(run.calls, ["recover"])
                self.assertEqual(run.raw[0].endswith(" --job"), bool(args))

    def test_in_job_quarantine_verdict_skips_main_tip(self):
        for tip_exit in ("0", "1"):
            with self.subTest(tip_exit=tip_exit):
                run = self.run_recovery(mode="zero-downtime", VERDICT=VERDICT_QUARANTINE,
                                        TIP_EXIT=tip_exit)
                self.assertEqual(run.rc, 0, run.stderr)
                self.assertEqual(run.calls, ["recover", "quarantine"])

    def test_job_quarantine_verdict_requires_current_main(self):
        stale = self.run_recovery(mode="zero-downtime", args=JOB, VERDICT=VERDICT_QUARANTINE,
                                  TIP_EXIT="1")
        self.assertNotEqual(stale.rc, 0)
        self.assertEqual(stale.calls, ["recover", "tip"])
        current = self.run_recovery(mode="zero-downtime", args=JOB, VERDICT=VERDICT_QUARANTINE,
                                    TIP_EXIT="0")
        self.assertEqual(current.rc, 0, current.stderr)
        self.assertEqual(current.calls, ["recover", "tip", "quarantine"])

    def test_quarantine_failure_is_reported(self):
        for args, calls in ((IN_JOB, ["recover", "quarantine"]),
                            (JOB, ["recover", "tip", "quarantine"])):
            with self.subTest(args=args):
                run = self.run_recovery(mode="zero-downtime", args=args, VERDICT=VERDICT_QUARANTINE,
                                        QUARANTINE_EXIT="1")
                self.assertNotEqual(run.rc, 0)
                self.assertEqual(run.calls, calls)

    def test_nonzero_recovery_still_honors_quarantine_verdict(self):
        value = json.dumps({"quarantine": True, "reason": "rollback incomplete",
                            "unverifiable": ["traffic"]})
        run = self.run_recovery(mode="zero-downtime", VERDICT=value, RECOVER_EXIT="1")
        self.assertNotEqual(run.rc, 0)
        self.assertEqual(run.calls, ["recover", "quarantine"])

    def test_failed_recovery_keeps_unknown_public_state(self):
        # Open flags and an empty mode take the driver path. No verdict means no quarantine.
        for mode in (None, ""):
            for gcs_failed in (False, True):
                with self.subTest(mode=mode, gcs_failed=gcs_failed):
                    extra = {"GCS_STATUS": "503"} if gcs_failed else {}
                    run = self.run_recovery(mode=mode, VERDICT="missing", RECOVER_EXIT="1", **extra)
                    self.assertNotEqual(run.rc, 0)
                    self.assertEqual(run.calls, ["recover"])

    def test_unknown_third_revision_does_not_quarantine(self):
        value = json.dumps({"quarantine": False, "reason": "unknown", "unverifiable": ["third revision"]})
        run = self.run_recovery(mode="zero-downtime", VERDICT=value, RECOVER_EXIT="1")
        self.assertNotEqual(run.rc, 0)
        self.assertEqual(run.calls, ["recover"])

    def test_invalid_verdict_does_not_quarantine_public_gate(self):
        run = self.run_recovery(mode="zero-downtime", VERDICT='{"quarantine":"true"}')
        self.assertNotEqual(run.rc, 0)
        self.assertEqual(run.calls, ["recover"])

    def test_wrapper_passes_validated_gate_to_recovery_child(self):
        child = self.root / "scripts/try-rollout.py"
        child.write_text(ROLLOUT_FAKE.replace(
            'sys.exit(int(os.environ.get("RECOVER_EXIT", "0")))',
            'assert os.environ.get("IYI_TRY_PUBLIC") == os.environ["EXPECTED_GATE"]\n'
            'sys.exit(int(os.environ.get("RECOVER_EXIT", "0")))'))
        run = self.run_recovery(mode=None, flags=(OPEN_FLAG, OPEN_GATE),
                                EXPECTED_GATE="true", IYI_TRY_PUBLIC="stale")
        self.assertEqual(run.rc, 0, run.stderr)
        self.assertEqual(run.calls, ["recover"])
        closed = self.run_recovery(mode=None, flags=(OPEN_FLAG, '{"public":false}'),
                                   EXPECTED_GATE="false", IYI_TRY_PUBLIC="stale")
        self.assertEqual(closed.rc, 0, closed.stderr)
        self.assertEqual(closed.calls, ["quarantine"])

    def test_closed_gate_quarantines_even_if_verdict_is_false(self):
        value = json.dumps({"quarantine": False, "reason": "unverifiable", "unverifiable": ["traffic"]})
        for args, calls in ((IN_JOB, ["quarantine"]), (JOB, ["tip", "quarantine"])):
            with self.subTest(args=args):
                run = self.run_recovery(mode="zero-downtime", flags=(OPEN_FLAG, '{"public":false}'),
                                        args=args, VERDICT=value, RECOVER_EXIT="1")
                self.assertEqual(run.rc, 0, run.stderr)
                self.assertEqual(run.calls, calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
