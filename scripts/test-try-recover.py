#!/usr/bin/env python3
"""Exercise the recovery wrapper with local fake commands.

Closed context: IYI_TRY_MODE=closed, or a release or public flag that is false,
missing, malformed, wrong-typed or duplicate-keyed. It never calls GCS or the
driver. In-job it quarantines without a main-tip check, as the baseline does.
Under --job it checks main first and refuses a stale revision before any write.

With both flags true, an empty mode is a no-op in-job, because this run started no
transaction there. Under --job the driver decides: an owned record rolls back, and a
missing record is a no-op. Zero-downtime recovery uses the driver. The mode disabled,
which classify writes while Try accounts are not ready, takes the closed path. Any
other mode refuses.
"""
import collections
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("try-recover.sh")
Run = collections.namedtuple("Run", "rc stderr calls raw stdout")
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
ROLLOUT_FAKE = '''import json, os, pathlib, runpy, sys
with open(os.environ["CALLS"], "a") as f: f.write("recover " + " ".join(sys.argv[1:]) + "\\n")
if os.environ.get("FORBID_DRIVER") == "1": sys.exit(98)
if os.environ.get("REAL_RECOVERY") == "1":
    fixture = runpy.run_path(os.environ["ROLLOUT_FIXTURE"])
    r = fixture["r"]
    class LoggedCloud(fixture["FakeCloud"]):
        def get_object(self, name):
            with open(os.environ["CALLS"], "a") as f: f.write("gcs-read " + name + "\\n")
            return super().get_object(name)
    cloud = LoggedCloud()
    record = os.environ.get("RECORD", "none")
    if record in ("own", "foreign"):
        tx = "123-1" if record == "own" else "999-1"
        cloud.objects[r.ACTIVE] = (fixture["handwritten_record"](tx=tx), 1)
        cloud.next_generation = 2
    if record == "promoted":
        body = fixture["handwritten_record"](tx="123-1", state="releasing")
        for i, name in enumerate(r.SERVICES):
            letter = "abcdef"[i]
            candidate = {"revision": name + "-new", "image": fixture["template"](letter)["containers"][0]["image"],
                         "template": fixture["template"](letter), "tag": None, "tag_uri": None}
            body["services"][name]["candidate"] = candidate
            live = cloud.services[name]
            live["latestCreatedRevision"] = live["latestReadyRevision"] = candidate["revision"]
            live["traffic"] = [r.revision_target(candidate["revision"])]
            live["trafficStatuses"] = [{"revision": candidate["revision"], "percent": 100}]
        cloud.objects[r.ACTIVE] = (body, 1)
        cloud.next_generation = 2
    if record == "malformed":
        cloud.objects[r.ACTIVE] = ({"tx": "123-1"}, 1)
        cloud.next_generation = 2
    if record == "malformed-nested":
        body = fixture["handwritten_record"](tx="123-1", state="staged")
        del body["services"][r.SERVICES[1]]["previous"]
        cloud.objects[r.ACTIVE] = (body, 1)
        cloud.next_generation = 2
    if record == "malformed-tag":
        body = fixture["handwritten_record"](tx="123-1", state="staged")
        name = r.SERVICES[1]
        saved_tag, live_tag = "t" + "a" * 24, "t" + "b" * 24
        uri = "https://" + live_tag + "---" + name + "-hash-uc.a.run.app"
        candidate = {"revision": name + "-new", "image": fixture["template"]("a")["containers"][0]["image"],
                     "template": fixture["template"]("a"), "tag": saved_tag, "tag_uri": uri}
        body["services"][name].update(candidate=candidate, status="staged")
        live = cloud.services[name]
        live["latestCreatedRevision"] = candidate["revision"]
        live["traffic"] = [r.revision_target(name + "-old"), r.revision_target(candidate["revision"], 0, live_tag)]
        live["trafficStatuses"] = [{"revision": name + "-old", "percent": 100},
                                   {"revision": candidate["revision"], "percent": 0, "tag": live_tag, "uri": uri}]
        cloud.objects[r.ACTIVE] = (body, 1)
        cloud.next_generation = 2
    if record == "unreadable":
        cloud.fail_read.add(r.ACTIVE)
    rc = r.main(sys.argv[1:], cloud=cloud, env=os.environ, root=pathlib.Path.cwd())
    with open(os.environ["CALLS"], "a") as f:
        for call in cloud.calls: f.write("cloud-" + call[0] + " " + call[1] + "\\n")
        f.write("verdict " + pathlib.Path(sys.argv[3]).read_text().strip() + "\\n")
    sys.exit(rc)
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
        (self.root / "bin").mkdir()
        for tool in ("gcloud", "gsutil", "curl"):
            command = self.root / "bin" / tool
            command.write_text('#!/bin/bash\necho "forbidden-cloud:$0 $*" >>"$CALLS"\nexit 97\n')
            command.chmod(0o755)
        (self.root / "scripts/try-rollout.py").write_text(ROLLOUT_FAKE)
        (self.root / "scripts/main-tip.sh").write_text(MAIN_TIP_FAKE)
        (self.root / "scripts/try-quarantine.sh").write_text(QUARANTINE_FAKE)
        (self.root / "scripts/try-recover.sh").symlink_to(SCRIPT.resolve())
        self.calls = self.root / "calls"
        self.env = {
            "PATH": str(self.root / "bin") + os.pathsep + os.environ.get("PATH", ""),
            "CALLS": str(self.calls), "RUNNER_TEMP": str(self.root), "GITHUB_SHA": "a" * 40,
            "VERDICT": VERDICT_RESTORED, "ROLLOUT_FIXTURE": str(SCRIPT.with_name("test-try-rollout.py")),
            "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra",
            "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main",
            "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
            "IYI_PROJECT_ID": "iyi-lang", "TF_VAR_try_accounts_ready": "true",
        }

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

    def result(self, rc, stderr, stdout=""):
        raw = self.calls.read_text().splitlines()
        calls = ["recover" if line.startswith("recover ") else line for line in raw]
        return Run(rc, stderr, calls, raw, stdout)

    def run_recovery(self, mode=None, flags=(OPEN_FLAG, OPEN_GATE), args=(), **extra):
        env = self.case_env(mode, flags, extra)
        done = subprocess.run(["bash", "scripts/try-recover.sh", *args], cwd=self.root, env=env,
                              capture_output=True, text=True)
        return self.result(done.returncode, done.stderr, done.stdout)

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
        stdout = ""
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
                stdout += done.stdout
                if done.returncode:
                    return self.result(done.returncode, done.stderr, stdout)
        return self.result(0, "", stdout)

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

    def test_empty_mode_in_job_with_open_flags_is_a_gcs_free_noop(self):
        expected = {"quarantine": False, "reason": "no transaction started by this run", "unverifiable": []}
        for record in ("none", "own", "promoted", "foreign", "malformed", "unreadable"):
            for mode in (None, ""):
                for tip in ("0", "1"):
                    with self.subTest(record=record, mode=mode, tip=tip):
                        run = self.run_recovery(mode=mode, REAL_RECOVERY="1", RECORD=record, FORBID_DRIVER="1",
                                                TIP_EXIT=tip, TIP_PRE_EXIT=tip, QUARANTINE_EXIT="19",
                                                GCS_STATUS="503")
                        self.assertEqual(run.rc, 0, run.stderr)
                        self.assertEqual(run.calls, [])
                        self.assertEqual(json.loads(run.stdout), expected)

    def test_empty_mode_under_job_follows_the_owned_record(self):
        for record in ("none", "own", "promoted", "foreign", "malformed", "unreadable"):
            for tip in ("0", "1"):
                with self.subTest(record=record, tip=tip):
                    run = self.run_standalone(mode="", REAL_RECOVERY="1", RECORD=record,
                                              TIP_EXIT=tip, TIP_PRE_EXIT=tip, QUARANTINE_EXIT="19")
                    writes = [line for line in run.calls
                              if line.startswith(("cloud-put ", "cloud-delete ", "cloud-patch "))]
                    self.assertIn("recover", run.calls)
                    self.assertNotIn("quarantine", run.calls)
                    self.assertNotIn("tip", run.calls)
                    if record in ("foreign", "malformed", "unreadable"):
                        self.assertNotEqual(run.rc, 0, run.stderr)
                        self.assertEqual(writes, [])
                        continue
                    self.assertEqual(run.rc, 0, run.stderr)
                    self.assertIn("gcs-read try-release/active.json", run.calls)
                    verdict = json.loads(next(line[8:] for line in run.raw if line.startswith("verdict ")))
                    reason = {"none": "no active release", "own": "rollback completed",
                              "promoted": "rollback completed"}[record]
                    self.assertEqual(verdict["reason"], reason)
                    if record == "none":
                        self.assertEqual(writes, [])
                    else:
                        self.assertIn("cloud-delete try-release/active.json", writes)
                    if record == "promoted":
                        self.assertTrue(any(line.startswith("cloud-patch ") for line in writes))

    def test_lost_output_nested_malformed_record_refuses_without_writes(self):
        for record in ("malformed-nested", "malformed-tag"):
            for tip in ("0", "1"):
                with self.subTest(record=record, tip=tip):
                    run = self.run_standalone(mode="", REAL_RECOVERY="1", RECORD=record,
                                              TIP_EXIT=tip, TIP_PRE_EXIT=tip)
                    self.assertNotEqual(run.rc, 0)
                    self.assertFalse(any(line.startswith(("cloud-put ", "cloud-delete ", "cloud-patch "))
                                         for line in run.calls), run.raw)
                    self.assertNotIn("quarantine", run.calls)
                    verdict = json.loads(next(line[8:] for line in run.raw if line.startswith("verdict ")))
                    self.assertEqual(verdict["reason"], "state unknown")
                    self.assertFalse(verdict["quarantine"])
                    self.assertTrue(verdict["unverifiable"])

    def test_unknown_mode_refuses_before_any_write_for_all_flag_states(self):
        for flag, gate, _ in FLAG_SETS:
            for mode in ("bogus", "Closed", "zero-downtime-typo"):
                for standalone in (False, True):
                    with self.subTest(flag=flag, gate=gate, mode=mode, standalone=standalone):
                        runner = self.run_standalone if standalone else self.run_recovery
                        run = runner(mode=mode, flags=(flag, gate), FORBID_DRIVER="1")
                        self.assertNotEqual(run.rc, 0)
                        self.assertEqual(run.calls, ["checkout"] if standalone else [])
                        self.assertIn("Unknown Try release mode", run.stderr)

    def test_disabled_mode_takes_the_closed_path(self):
        # classify writes disabled while Try accounts are not ready. Main contains it as closed.
        for flag, gate in NOT_OPEN_FLAGS:
            for args in (IN_JOB, JOB):
                for stale in (False, True):
                    with self.subTest(flag=flag, gate=gate, args=args, stale=stale):
                        run = self.run_recovery(mode="disabled", flags=(flag, gate), args=args,
                                                GCS_STATUS="503", TIP_EXIT="1" if stale else "0")
                        self.assert_contained(run, bool(args), stale)

    def test_open_flags_with_zero_downtime_or_disabled_use_the_driver_without_main_tip(self):
        for standalone in (False, True):
            for mode in ("zero-downtime", "disabled"):
                for reason in ("rollback completed", "no active release"):
                    for gcs_failed in (False, True):
                        with self.subTest(standalone=standalone, mode=mode, reason=reason,
                                          gcs_failed=gcs_failed):
                            value = json.dumps({"quarantine": False, "reason": reason, "unverifiable": []})
                            extra = {"GCS_STATUS": "503"} if gcs_failed else {}
                            runner = self.run_standalone if standalone else self.run_recovery
                            run = runner(mode=mode, TIP_EXIT="1", TIP_PRE_EXIT="1", VERDICT=value, **extra)
                            prefix = ["checkout", "auth", "cloud-setup", "node-setup"] if standalone else []
                            self.assertEqual(run.calls, prefix + ["recover"])
                            self.assertEqual(run.raw[-1].endswith(" --job"), standalone)
                            self.assertEqual(run.rc != 0, gcs_failed, run.stderr)

    def test_zero_downtime_real_driver_owns_records(self):
        for standalone in (False, True):
            for record in ("none", "own", "foreign"):
                for tip in ("0", "1"):
                    with self.subTest(standalone=standalone, record=record, tip=tip):
                        runner = self.run_standalone if standalone else self.run_recovery
                        run = runner(mode="zero-downtime", REAL_RECOVERY="1", RECORD=record,
                                     TIP_EXIT=tip, TIP_PRE_EXIT=tip)
                        self.assertEqual(run.rc != 0, record == "foreign", run.stderr)
                        self.assertIn("recover", run.calls)
                        self.assertIn("gcs-read try-release/active.json", run.calls)
                        self.assertNotIn("tip", run.calls)
                        self.assertNotIn("quarantine", run.calls)
                        verdict = json.loads(next(line[8:] for line in run.calls if line.startswith("verdict ")))
                        expected = {"none": "no active release", "own": "rollback completed",
                                    "foreign": "state unknown"}
                        self.assertEqual(verdict["reason"], expected[record])
                        if record == "own":
                            self.assertIn("cloud-delete try-release/active.json", run.calls)
                        else:
                            self.assertFalse(any(line.startswith(("cloud-put ", "cloud-delete ", "cloud-patch "))
                                                 for line in run.calls))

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
        for args in (IN_JOB, JOB):
            for gcs_failed in (False, True):
                with self.subTest(args=args, gcs_failed=gcs_failed):
                    extra = {"GCS_STATUS": "503"} if gcs_failed else {}
                    run = self.run_recovery(mode="zero-downtime", args=args,
                                            VERDICT="missing", RECOVER_EXIT="1", **extra)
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
        run = self.run_recovery(mode="zero-downtime", flags=(OPEN_FLAG, OPEN_GATE),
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

    def test_recovery_contract_rejects_mutants(self):
        """Each mutant must break the contract of every entry point it can reach."""
        noop = {"quarantine": False, "reason": "no transaction started by this run", "unverifiable": []}

        def in_job_noop(run, standalone):
            try:
                payload = json.loads(run.stdout)
            except ValueError:
                payload = None
            return run.rc == 0 and run.calls == [] and payload == noop

        def standalone_driver(run, standalone):
            return run.rc == 0 and run.calls == ["checkout", "auth", "cloud-setup", "node-setup", "recover"]

        def refused_holds(run, standalone):
            prefix = ["checkout"] if standalone else []
            return run.rc != 0 and run.calls == prefix and "Unknown Try release mode" in run.stderr

        def closed_holds(run, standalone):
            return run.rc == 0 and "quarantine" in run.calls

        source = SCRIPT.read_text()
        in_job_empty = 'if [[ -z "$mode" && ${#job[@]} -eq 0 ]]; then\n'
        unknown = "  *) echo 'Unknown Try release mode; refusing recovery.' >&2; exit 1 ;;\n"
        closed = '  quarantine\n}\n\nif [[ "$closed_context" == true ]]; then'
        verdict = ("  printf '%s\\n' '{\"quarantine\":false,\"reason\":\"no transaction started by this run\","
                   "\"unverifiable\":[]}'\n")
        mutants = (
            ("in-job empty mode reads GCS", in_job_empty,
             in_job_empty + "  gcloud storage cat gs://fake/active.json\n", "", (False,), in_job_noop),
            ("in-job empty mode quarantines", in_job_empty,
             in_job_empty + "  quarantine\n", "", (False,), in_job_noop),
            ("in-job empty mode calls the driver", in_job_empty,
             in_job_empty + 'python3 scripts/try-rollout.py recover --verdict "$RUNNER_TEMP/verdict.json"\n',
             "", (False,), in_job_noop),
            ("in-job verdict missing", verdict, "  :\n", "", (False,), in_job_noop),
            ("standalone empty mode is a no-op (the e3f8605 defect)", in_job_empty,
             'if [[ -z "$mode" ]]; then\n', "", (True,), standalone_driver),
            ("unknown mode accepted", unknown, "  *) : ;;\n", "surprise", (False, True), refused_holds),
            ("closed behaviour changed", closed,
             '  :\n}\n\nif [[ "$closed_context" == true ]]; then', "closed", (False, True), closed_holds),
        )
        script = self.root / "scripts/try-recover.sh"
        for label, old, new, mode, entries, holds in mutants:
            self.assertEqual(source.count(old), 1, label)
            for standalone in entries:
                runner = self.run_standalone if standalone else self.run_recovery
                # Only standalone recovery may reach the driver; every other entry must not.
                extra = {} if holds is standalone_driver else {"FORBID_DRIVER": "1"}
                with self.subTest(mutant=label, standalone=standalone):
                    script.unlink()
                    script.symlink_to(SCRIPT.resolve())
                    real = runner(mode=mode, **extra)
                    self.assertTrue(holds(real, standalone), real)
                    script.unlink()
                    script.write_text(source.replace(old, new, 1))
                    mutant = runner(mode=mode, **extra)
                    self.assertFalse(holds(mutant, standalone), (label, mutant))


if __name__ == "__main__":
    unittest.main(verbosity=2)
