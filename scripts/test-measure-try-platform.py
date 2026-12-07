#!/usr/bin/env python3
"""Exercise platform measurements against an in-memory Cloud Run API."""
import contextlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import signal
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

spec = importlib.util.spec_from_file_location("measure_try_platform", Path(__file__).with_name("measure-try-platform.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def service(name):
    old = name + "-old"
    return {"name": name, "etag": "1", "uri": f"https://{name}.a.run.app",
            "latestCreatedRevision": old, "latestReadyRevision": old,
            "traffic": [m.latest()], "trafficStatuses": [{"revision": old, "percent": 100}],
            "customAudiences": []}


class FakeCloud:
    def __init__(self):
        self.services = {name: service(name) for name in m.ALLOWED}
        self.calls = []
        self.fail_after_patch = False

    def service(self, name):
        return copy.deepcopy(self.services.get(name))

    def settle(self, name):
        return self.service(name)

    def revisions(self, name):
        return [name + "-old", name + "-older"]

    def patch(self, name, fields, etag):
        self.calls.append((name, copy.deepcopy(fields)))
        item = self.services[name]
        if item["etag"] != etag:
            raise m.rollout.CloudError("stale etag", 409)
        if not getattr(self, "keep_etag", False):
            item["etag"] = str(int(item["etag"]) + 1)
        item.update(copy.deepcopy(fields))
        item["trafficStatuses"] = []
        for entry in item["traffic"]:
            current = item["latestReadyRevision"] if entry["type"] == m.LATEST else entry["revision"]
            status = {"revision": current, "percent": entry.get("percent", 0)}
            if entry.get("tag"):
                status.update(tag=entry["tag"], uri=f"https://{entry['tag']}---{name}.a.run.app")
            item["trafficStatuses"].append(status)
        return "operation"

    def wait_operation(self, operation):
        if self.fail_after_patch:
            self.fail_after_patch = False
            raise RuntimeError("lost operation response")

    def apply_plan(self):
        for name in (m.INTERNAL, m.PUBLIC):
            item = self.services[name]
            old = item["latestCreatedRevision"]
            item["latestCreatedRevision"] = item["latestReadyRevision"] = name + "-new"
            serving = item["latestReadyRevision"] if item["traffic"][0]["type"] == m.LATEST else old
            item["trafficStatuses"] = [{"revision": serving, "percent": 100}]
            item["etag"] = str(int(item["etag"]) + 1)


class PersistentCloud(FakeCloud):
    def __init__(self, path, terminate):
        super().__init__()
        self.path = Path(path)
        self.services = json.loads(self.path.read_text())
        self.terminate = terminate
        self.signaled = False

    def service(self, name):
        self.services = json.loads(self.path.read_text())
        return super().service(name)

    def patch(self, name, fields, etag):
        self.services = json.loads(self.path.read_text())
        if self.signaled and "annotations" in fields and m.OWNER not in fields["annotations"]:
            (self.path.parent / "cleanup-attempt").write_text(name)
            raise m.rollout.CloudError("cleanup unavailable", 503)
        result = super().patch(name, fields, etag)
        self.path.write_text(json.dumps(self.services))
        if self.terminate and not self.signaled:
            self.signaled = True
            os.kill(os.getpid(), signal.SIGTERM)
        return result


def plan(old):
    traffic = [{"type": m.REVISION, "revision": old, "percent": 100}]
    return {"resource_changes": [{"address": 'google_cloud_run_v2_service.services["iyi-probe-internal"]',
                                  "mode": "managed", "type": "google_cloud_run_v2_service",
                                  "name": "services", "index": m.INTERNAL,
                                  "change": {"actions": ["update"],
                                             "before": {"traffic": traffic, "template": [{"epoch": "0"}]},
                                             "after": {"traffic": copy.deepcopy(traffic), "template": [{"epoch": "1"}]},
                                             "after_unknown": {"traffic": [{"revision": False}]}}}]}


class Response:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class MeasureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "deploy").mkdir()
        self.raw_cloud = FakeCloud()
        self.cloud = m.Cloud(self.raw_cloud)
        self.state = self.root / "state.json"
        self.report = self.root / "results.json"
        self.driver = m.Measurement(self.cloud, self.state, self.report)

    def flag(self, text):
        (self.root / "deploy/try-measure.json").write_text(text, encoding="utf-8")

    def assert_restored(self):
        for name in m.PROBES:
            item = self.raw_cloud.service(name)
            self.assertEqual(item["traffic"], [m.latest()], name)
            self.assertEqual(item["customAudiences"], [], name)
            self.assertFalse(any(entry.get("tag") for entry in item["trafficStatuses"]), name)
        proof = self.raw_cloud.service(m.PROOF)
        self.assertFalse(any(entry.get("tag") for entry in proof["trafficStatuses"]))
        self.assertEqual(proof["customAudiences"], [])

    def test_gate_is_strict_and_absence_is_disabled(self):
        self.assertFalse(m.enabled(self.root))
        self.flag('{"run":false}')
        self.assertFalse(m.enabled(self.root))
        self.flag('{"run":true}')
        self.assertTrue(m.enabled(self.root))
        for text in ('', '{}', 'null', '[]', '{"run":"true"}', '{"run":1}',
                     '{"run":true,"other":false}', '{"run":true,"run":true}', '{'):
            with self.subTest(text=text):
                self.flag(text)
                with self.assertRaises(m.MeasurementError):
                    m.enabled(self.root)
        self.assertEqual(self.raw_cloud.calls, [])

    def test_malformed_gate_refuses_every_mutating_phase(self):
        self.flag('{"run":true,"extra":false}')
        with patch.object(m, "ROOT", self.root), patch.object(m, "Cloud") as constructor:
            for phase in ("pin", "perturb", "observe", "measure_internal", "measure_public", "prepare", "measure"):
                with self.subTest(phase=phase), patch.object(m.sys, "argv", ["measure", phase]):
                    with self.assertRaises(m.MeasurementError):
                        m.main()
            constructor.assert_not_called()
        self.assertEqual(self.raw_cloud.calls, [])

    def test_cleanup_survives_gate_corruption_after_a_write(self):
        driver = m.Measurement(self.cloud, self.root / "iyi-try-measure-state.json",
                               self.root / "iyi-try-measure-results.json")
        driver.run("pin")
        self.flag("{")
        with patch.object(m, "ROOT", self.root), patch.object(m, "Cloud", return_value=self.cloud), \
             patch.object(m.sys, "argv", ["measure", "finish"]), \
             patch.dict(os.environ, {"RUNNER_TEMP": str(self.root)}):
            m.main()
        self.assert_restored()

    def test_allowlist_guards_all_service_reads_and_writes(self):
        for name in ("iyi-try", "iyi-guides", "iyi-docs", "iyi-try-runner", "iyi-probe-internal/../iyi-try", ""):
            for action in (lambda: self.cloud.service(name), lambda: self.cloud.settle(name),
                           lambda: self.cloud.patch(name, {"traffic": [m.latest()]}, "1"),
                           lambda: self.cloud.stale_write(name, {"customAudiences": []}, "1")):
                with self.subTest(name=name), self.assertRaises(m.MeasurementError):
                    action()
        self.assertEqual(self.raw_cloud.calls, [])
        with self.assertRaises(m.MeasurementError):
            self.cloud.patch(m.INTERNAL, {"template": {}}, "1")

    def test_stale_etag_async_aborted_is_distinguished_from_other_errors(self):
        class AsyncCloud:
            def __init__(self, code):
                self.code = code

            def patch(self, name, fields, etag):
                return "projects/iyi-lang/locations/us-central1/operations/op"

            def json(self, method, url):
                return {"done": True, "error": {"code": self.code}}, {}

        for code, expected in ((10, True), (7, False)):
            with self.subTest(code=code):
                cloud = m.Cloud(AsyncCloud(code))
                rejected, detail = cloud.stale_write(m.INTERNAL, {"customAudiences": []}, "old")
                self.assertEqual(rejected, expected)
                self.assertIn(str(code), detail)

    def test_restore_after_exception_even_if_write_was_applied(self):
        self.raw_cloud.fail_after_patch = True
        with self.assertRaises(RuntimeError):
            self.driver.run("pin")
        self.assertIn(m.INTERNAL, self.driver.state["touched"])
        self.assert_restored()
        self.assertEqual([name for name, _ in self.raw_cloud.calls], [m.INTERNAL, m.INTERNAL])

    def test_restore_continues_after_one_service_fails(self):
        self.driver.run("pin")
        self.raw_cloud.services[m.PUBLIC]["annotations"] = {m.OWNER: self.driver.owner}
        original = self.cloud.patch
        def refuse_public(name, fields, etag):
            if name == m.PUBLIC:
                raise m.MeasurementError("unavailable")
            return original(name, fields, etag)
        with patch.object(self.cloud, "patch", side_effect=refuse_public):
            errors = self.driver.restore()
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].startswith(m.PUBLIC))
        self.assertEqual(self.raw_cloud.service(m.INTERNAL)["traffic"], [m.latest()])

    def test_bad_or_unknown_plan_restores_pins(self):
        self.driver.run("pin")
        plan_path = self.root / "plan.json"
        value = plan(m.INTERNAL + "-old")
        value["resource_changes"][0]["change"]["after_unknown"]["traffic"] = True
        plan_path.write_text(json.dumps(value), encoding="utf-8")
        self.driver.run("perturb", plan_path)
        self.assertEqual(self.driver.restore(), [])
        self.assert_restored()
        self.assertEqual(json.loads(self.report.read_text())["M1"]["result"], "FAIL")

    def test_full_measurement_restores_and_writes_six_results_without_tokens_in_argv(self):
        self.driver.run("pin")
        plan_path = self.root / "plan.json"
        plan_path.write_text(json.dumps(plan(m.INTERNAL + "-old")), encoding="utf-8")
        self.driver.run("perturb", plan_path)
        self.raw_cloud.apply_plan()
        tag_token = "tag-token-sensitive-canary"
        service_token = "service-token-sensitive-canary"
        seen = []

        class Opener:
            def open(inner, request, timeout):
                url = request.full_url
                auth = request.get_header("Authorization")
                seen.append((url, auth))
                if "/public/_probe/health" in url:
                    current = self.raw_cloud.service(m.PUBLIC)
                    status = 200 if any(entry.get("tag") for entry in current["trafficStatuses"]) else 404
                else:
                    current = self.raw_cloud.service(m.PROOF)
                    if auth is None:
                        status = 403
                    elif auth == "Bearer " + service_token:
                        status = 200
                    elif auth == "Bearer " + tag_token:
                        status = 200 if current["customAudiences"] else 401
                    else:
                        status = 403
                if status != 200:
                    raise HTTPError(url, status, "response", {}, None)
                return Response(status)

        def safe_subprocess(args, *a, **kw):
            self.assertNotIn(tag_token, repr(args), "tag token appeared in argv")
            self.assertNotIn(service_token, repr(args), "service token appeared in argv")
            raise AssertionError("measurement must not launch a process for identity tokens")

        with patch.object(m.urllib.request, "build_opener", return_value=Opener()), \
             patch.object(subprocess, "run", side_effect=safe_subprocess):
            self.driver.run("observe", m.INTERNAL + "-old", m.INTERNAL + "-old", "true", "false")
            self.driver.run("measure_internal")
            self.driver.run("measure_public")
            service_url, tag_url = self.driver.run("prepare")
            self.assertTrue(service_url.endswith(".run.app"))
            self.assertTrue(tag_url.endswith(".run.app"))
            self.driver.run("measure", service_token, tag_token)
        self.assert_restored()
        summary = self.root / "summary.md"
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            self.driver.finish()
        report = json.loads(self.report.read_text())
        for name in ("M1", "M3", "M4", "M5", "M6", "restore"):
            self.assertEqual(report[name]["result"], "PASS", (name, report[name]))
            self.assertIn("| " + name + " | PASS |", summary.read_text())
        self.assertEqual(report["M2"]["result"], "NOT_REPEATED")
        self.assertEqual({name for name, _ in self.raw_cloud.calls}, set(m.ALLOWED))
        tagged_public = [fields["traffic"] for name, fields in self.raw_cloud.calls
                         if name == m.PUBLIC and "traffic" in fields and
                         any(target.get("tag") for target in fields["traffic"])]
        self.assertEqual(len(tagged_public), 1)
        tagged = next(target for target in tagged_public[0] if target.get("tag"))
        self.assertEqual((tagged["revision"], tagged["percent"]), (m.PUBLIC + "-old", 0))
        self.assertTrue(any(auth == "Bearer " + tag_token for _, auth in seen))
        for path in (self.state, self.report, summary):
            self.assertNotIn(tag_token, path.read_text())
            self.assertNotIn(service_token, path.read_text())
        self.assertNotIn(tag_token, repr(__import__("sys").argv))
        self.assertNotIn(service_token, repr(__import__("sys").argv))

    def test_measure_exception_always_restores_proof_tag_and_audience(self):
        self.driver.run("pin")
        plan_path = self.root / "plan.json"
        plan_path.write_text(json.dumps(plan(m.INTERNAL + "-old")), encoding="utf-8")
        self.driver.run("perturb", plan_path)
        self.raw_cloud.apply_plan()
        with patch.object(m, "probe_status", side_effect=[200, 404]):
            self.driver.run("prepare")
        with patch.object(m, "http_status", side_effect=[401, 200, 403, RuntimeError("request failed")]):
            with self.assertRaises(RuntimeError):
                self.driver.run("measure", "service-token", "tag-token")
        self.assert_restored()
        self.assertTrue(any(name == m.PROOF and fields.get("customAudiences")
                            for name, fields in self.raw_cloud.calls))

    def test_missing_identity_token_restores_before_changing_proof_audience(self):
        self.driver.run("pin")
        plan_path = self.root / "plan.json"
        plan_path.write_text(json.dumps(plan(m.INTERNAL + "-old")), encoding="utf-8")
        self.driver.run("perturb", plan_path)
        self.raw_cloud.apply_plan()
        with patch.object(m, "probe_status", side_effect=[200, 404]):
            self.driver.run("prepare")
        with self.assertRaises(m.MeasurementError):
            self.driver.run("measure", "", "tag-token")
        self.assert_restored()
        self.assertFalse(any(name == m.PROOF and fields.get("customAudiences")
                             for name, fields in self.raw_cloud.calls))

    def test_consumed_epoch_refuses_an_unrelated_run(self):
        item = service(m.INTERNAL)
        item["template"] = {"containers": [{"env": [{"name": "IYI_PROBE_EPOCH", "value": "1"}]}]}
        self.assertFalse(m.epoch_needs_measurement(item, "1", "123-1"))
        self.assertTrue(m.epoch_needs_measurement(item, "2", "123-1"))
        item["annotations"] = {"iyilang.dev/try-measure-owner": "999-1"}
        with self.assertRaises(m.MeasurementError):
            m.epoch_needs_measurement(item, "2", "123-1")

    def test_consumed_epoch_makes_no_cloud_writes(self):
        self.flag('{"run":true}')
        (self.root / "terraform").mkdir()
        (self.root / "terraform/locals.tf").write_text(
            'locals {\n  iyi-probe-internal = { env = { IYI_PROBE_EPOCH = "1" } }\n'
            '  iyi-probe-public = { env = { IYI_PROBE_EPOCH = "1" } }\n}\n')
        for name in (m.INTERNAL, m.PUBLIC):
            self.raw_cloud.services[name]["template"] = {
                "containers": [{"env": [{"name": "IYI_PROBE_EPOCH", "value": "1"}]}]}
        with patch.object(m, "ROOT", self.root), patch.object(m, "Cloud", return_value=self.cloud), \
             patch.object(m.sys, "argv", ["measure", "pin"]), \
             patch.dict(os.environ, {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(self.root / "output")}):
            m.main()
        self.assertEqual(self.raw_cloud.calls, [])
        self.assertEqual((self.root / "output").read_text(), "run=false\n")

    def test_foreign_marker_refuses_writes_and_admits_cleanup_verdict(self):
        self.flag('{"run":true}')
        (self.root / "terraform").mkdir()
        (self.root / "terraform/locals.tf").write_text(
            'locals {\n  iyi-probe-internal = { env = { IYI_PROBE_EPOCH = "1" } }\n'
            '  iyi-probe-public = { env = { IYI_PROBE_EPOCH = "1" } }\n}\n')
        self.raw_cloud.services[m.PUBLIC]["annotations"] = {m.OWNER: "999-1"}
        with patch.object(m, "ROOT", self.root), patch.object(m, "Cloud", return_value=self.cloud), \
             patch.object(m.sys, "argv", ["measure", "pin"]), \
             patch.dict(os.environ, {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(self.root / "output")}):
            with self.assertRaises(m.MeasurementError):
                m.main()
        self.assertEqual(self.raw_cloud.calls, [])
        self.assertEqual((self.root / "output").read_text(), "run=true\n")

    def test_m1_requires_a_template_change(self):
        value = plan(m.INTERNAL + "-old")
        change = value["resource_changes"][0]["change"]
        change["after"]["template"] = copy.deepcopy(change["before"]["template"])
        accepted, _ = m.plan_measurement(value, m.INTERNAL + "-old")
        self.assertFalse(accepted)

    def test_m1_rejects_a_revision_that_already_existed_before_apply(self):
        item = service(m.INTERNAL)
        item["latestCreatedRevision"] = item["latestReadyRevision"] = m.INTERNAL + "-new"
        passed, _ = m.observed_new_revision(m.INTERNAL + "-old", m.INTERNAL + "-new", item)
        self.assertFalse(passed)

    def test_plan_rejection_does_not_abort_the_other_measurements(self):
        self.driver.run("pin")
        plan_path = self.root / "bad-plan.json"
        value = plan(m.INTERNAL + "-old")
        value["resource_changes"][0]["change"]["after_unknown"]["traffic"] = True
        plan_path.write_text(json.dumps(value), encoding="utf-8")
        self.driver.run("perturb", plan_path)
        self.assertEqual(json.loads(self.report.read_text())["M1"]["result"], "FAIL")
        self.assertEqual(json.loads(self.report.read_text())["M2"]["result"], "NOT_REPEATED")
        self.raw_cloud.apply_plan()
        self.driver.run("observe", m.INTERNAL + "-old", m.INTERNAL + "-old", "false", "false")
        self.driver.run("measure_internal")
        with patch.object(m, "probe_status", side_effect=[200, 404]):
            self.driver.run("measure_public")
        self.driver.run("prepare")
        with patch.object(m, "http_status", side_effect=[401, 200, 403, 200, 200, 403]):
            self.driver.run("measure", "service-token", "tag-token")
        report = json.loads(self.report.read_text())
        for name in ("M3", "M4", "M5", "M6"):
            self.assertEqual(report[name]["result"], "PASS", (name, report[name]))
        self.assertEqual(report["M1"]["result"], "FAIL")
        self.assertEqual(report["M2"]["result"], "NOT_REPEATED")
        self.assert_restored()


    def test_fresh_runner_restores_without_a_local_journal(self):
        self.driver.run("pin")
        self.state.unlink()
        self.report.unlink()
        fresh = m.Measurement(self.cloud, self.state, self.report)
        self.assertEqual(fresh.restore(), [])
        self.assert_restored()

    def test_fresh_restore_recognizes_its_orphaned_proof_audience(self):
        _, tag_url = self.driver.run("prepare")
        self.driver.update(m.PROOF, {"customAudiences": [tag_url]})
        proof = self.raw_cloud.services[m.PROOF]
        proof["traffic"] = [m.latest()]
        proof["trafficStatuses"] = [{"revision": m.PROOF + "-old", "percent": 100}]
        proof["annotations"].pop(m.OWNER)
        self.state.unlink(missing_ok=True)
        fresh = m.Measurement(self.cloud, self.state, self.report)
        self.assertEqual(fresh.restore(), [])
        self.assertEqual(self.raw_cloud.service(m.PROOF)["customAudiences"], [])

    def test_restore_rechecks_foreign_tag_after_a_conflict(self):
        self.driver.run("pin")
        self.raw_cloud.services[m.PUBLIC]["annotations"] = {m.OWNER: self.driver.owner}
        original = self.raw_cloud.patch
        injected = False

        def race(name, fields, etag):
            nonlocal injected
            if name == m.PUBLIC and not injected:
                injected = True
                item = self.raw_cloud.services[name]
                item["etag"] = str(int(item["etag"]) + 1)
                item["traffic"].append(m.pinned(name + "-older", 0, "foreign"))
                item["trafficStatuses"].append({"revision": name + "-older", "percent": 0, "tag": "foreign"})
                raise m.rollout.CloudError("conflict", 409)
            return original(name, fields, etag)

        with patch.object(self.raw_cloud, "patch", side_effect=race):
            errors = self.driver.restore()
        self.assertTrue(any(m.PUBLIC in error and "foreign tag" in error for error in errors))
        self.assertTrue(any(item.get("tag") == "foreign" for item in self.raw_cloud.service(m.PUBLIC)["traffic"]))

    def test_failed_verdict_names_measurement_and_residual_service(self):
        self.driver.run("pin")
        item = self.raw_cloud.services[m.PUBLIC]
        item["traffic"].append(m.pinned(m.PUBLIC + "-older", 0, "foreign"))
        item["trafficStatuses"].append({"revision": m.PUBLIC + "-older", "percent": 0, "tag": "foreign"})
        self.driver.record("M1", False, "pin changed")
        with self.assertRaises(m.MeasurementError) as result:
            self.driver.finish()
        self.assertIn("M1", str(result.exception))
        self.assertIn(m.PUBLIC + ": foreign tag", str(result.exception))
        self.assertEqual(json.loads(self.report.read_text())["restore"]["result"], "FAIL")

    def test_restore_is_bounded_when_cloud_stalls(self):
        def slow(name):
            time.sleep(1)
            return self.raw_cloud.service(name)

        started = time.monotonic()
        with patch.object(self.cloud, "settle", side_effect=slow):
            errors = self.driver.restore(timeout=0.05)
        self.assertTrue(errors)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_m3_is_inconclusive_when_etag_does_not_rotate(self):
        self.driver.run("pin")
        with patch.object(self.cloud, "stale_write", side_effect=AssertionError("stale write must be skipped")):
            self.raw_cloud.keep_etag = True
            self.driver.measure_internal()
        self.assertEqual(json.loads(self.report.read_text())["M3"]["result"], "INCONCLUSIVE")

    def test_sigterm_then_fresh_process_restores_without_a_journal(self):
        self.flag('{"run":true}')
        (self.root / "terraform").mkdir()
        (self.root / "terraform/locals.tf").write_text(
            'locals {\n  iyi-probe-internal = { env = { IYI_PROBE_EPOCH = "1" } }\n'
            '  iyi-probe-public = { env = { IYI_PROBE_EPOCH = "1" } }\n}\n')
        store = self.root / "cloud.json"
        store.write_text(json.dumps(self.raw_cloud.services))
        env = os.environ | {"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
                            "RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(self.root / "output")}
        child = subprocess.run([sys.executable, __file__, "__child__", "signal-pin", str(self.root)],
                               env=env, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(child.returncode, 0)
        self.assertEqual((self.root / "cleanup-attempt").read_text(), m.INTERNAL)
        stored = json.loads(store.read_text())
        self.assertEqual(stored[m.INTERNAL].get("annotations", {}).get(m.OWNER), "123-1")
        for path in (self.root / "iyi-try-measure-state.json", self.root / "iyi-try-measure-results.json"):
            path.unlink(missing_ok=True)
        fresh = subprocess.run([sys.executable, __file__, "__child__", "restore", str(self.root)],
                               env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(fresh.returncode, 0, fresh.stderr)
        self.raw_cloud.services = json.loads(store.read_text())
        self.assert_restored()
        for item in self.raw_cloud.services.values():
            self.assertNotIn(m.OWNER, item.get("annotations", {}))

    def test_m1_pin_survival_does_not_depend_on_service_latest_ready(self):
        item = service(m.INTERNAL)
        item["latestCreatedRevision"] = m.INTERNAL + "-new"
        item["latestReadyRevision"] = m.INTERNAL + "-old"
        item["traffic"] = [m.pinned(m.INTERNAL + "-old")]
        passed, detail = m.observed_new_revision(m.INTERNAL + "-old", m.INTERNAL + "-old", item)
        self.assertTrue(passed)
        self.assertIn(m.INTERNAL + "-new", detail)
        self.assertIn(m.INTERNAL + "-old", detail)
        self.assertIn("readiness not measured", detail)

    def test_cloud_error_reports_safe_operation_status_and_permission(self):
        secret = "bearer-body-sensitive-canary"
        with patch.object(self.raw_cloud, "settle", side_effect=m.rollout.CloudError(secret, 403)):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                with self.assertRaises(m.rollout.CloudError) as error:
                    self.cloud.settle(m.PUBLIC)
        text = str(error.exception) + stderr.getvalue()
        self.assertIn("GET", text)
        self.assertIn(m.PUBLIC, text)
        self.assertIn("403", text)
        self.assertIn("run.services.get", text)
        self.assertNotIn(secret, text)

    def test_all_cloud_error_paths_redact_response_text(self):
        secret = "response-body-sensitive-canary"
        cases = (
            ("service", lambda: self.cloud.service(m.PUBLIC), "GET service", "run.services.get"),
            ("patch", lambda: self.cloud.patch(m.PUBLIC, {"traffic": [m.latest()]}, "1"), "PATCH service", "run.services.update"),
            ("wait_operation", lambda: self.cloud.wait_operation("operation"), "GET Cloud Run operation", "run.operations.get"),
        )
        for method, invoke, operation, permission in cases:
            with self.subTest(method=method), patch.object(self.raw_cloud, method, side_effect=m.rollout.CloudError(secret, 403)):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), self.assertRaises(m.rollout.CloudError) as result:
                    invoke()
                text = str(result.exception) + stderr.getvalue()
                self.assertIn(operation, text)
                self.assertIn("403", text)
                self.assertIn(permission, text)
                self.assertNotIn(secret, text)

    def test_missing_public_read_permission_is_unmeasured(self):
        self.driver.state = {"public_previous": m.PUBLIC + "-old", "public_latest": m.PUBLIC + "-new"}
        with patch.object(self.raw_cloud, "settle", side_effect=m.rollout.CloudError("opaque", 403)):
            self.driver.measure_public()
        value = json.loads(self.report.read_text())["M6"]
        self.assertEqual(value["result"], "UNMEASURED")
        self.assertIn("run.services.get", value["detail"])
        self.assertIn("403", value["detail"])

    def test_missing_public_write_or_operation_permission_is_unmeasured(self):
        for method, permission in (("patch", "run.services.update"), ("wait_operation", "run.operations.get")):
            with self.subTest(method=method):
                self.driver.state = {"public_previous": m.PUBLIC + "-old", "public_latest": m.PUBLIC + "-old"}
                with patch.object(self.raw_cloud, method, side_effect=m.rollout.CloudError("opaque", 403)):
                    if method == "wait_operation":
                        with self.assertRaises(m.MeasurementError):
                            self.driver.measure_public()
                    else:
                        self.driver.measure_public()
                value = json.loads(self.report.read_text())["M6"]
                self.assertEqual(value["result"], "FAIL" if method == "wait_operation" else "UNMEASURED")
                self.assertIn(permission, value["detail"])
                self.assertIn("403", value["detail"])
                self.assertEqual(self.driver.restore(), [])

    def test_observer_records_missing_internal_permission_before_cleanup(self):
        original = self.raw_cloud.settle
        def restricted(name):
            if name == m.INTERNAL:
                raise m.rollout.CloudError("private-body-canary", 403)
            return original(name)
        with patch.object(self.raw_cloud, "settle", side_effect=restricted):
            with self.assertRaises(m.MeasurementError):
                self.driver.observe(m.INTERNAL + "-old", m.INTERNAL + "-old", "true", "false")
        result = json.loads(self.report.read_text())["M1"]
        self.assertEqual(result["result"], "UNMEASURED")
        self.assertIn("run.services.get", result["detail"])
        self.assertNotIn("private-body-canary", result["detail"])

    def test_observer_refuses_a_foreign_public_owner(self):
        self.driver.run("pin")
        self.raw_cloud.apply_plan()
        self.raw_cloud.services[m.PUBLIC]["annotations"] = {m.OWNER: "999-1"}
        with self.assertRaises(m.MeasurementError):
            self.driver.observe(m.INTERNAL + "-old", m.INTERNAL + "-old", "true", "false")
        result = json.loads(self.report.read_text())["M6"]
        self.assertEqual(result["result"], "UNMEASURED")
        self.assertIn("ownership", result["detail"])

    def test_m6_uses_only_public_service_revision_fields(self):
        self.driver.run("pin")
        self.raw_cloud.apply_plan()
        public = self.raw_cloud.services[m.PUBLIC]
        public["latestCreatedRevision"] = public["latestReadyRevision"] = m.PUBLIC + "-new"
        fresh = m.Measurement(self.cloud, self.root / "new-state.json", self.root / "new-results.json")
        with patch.dict(os.environ, {"IYI_MEASURE_PUBLIC_OLD": m.PUBLIC + "-old"}):
            fresh.run("observe", m.INTERNAL + "-old", m.INTERNAL + "-old", "true", "false")
        with (patch.object(self.raw_cloud, "revisions", side_effect=AssertionError("revision API called")),
              patch.object(m, "probe_status", side_effect=[200, 404])):
            fresh.run("measure_public")
        self.assertEqual(json.loads(fresh.report_path.read_text())["M6"]["result"], "PASS")
        public_tags = [fields["traffic"] for name, fields in self.raw_cloud.calls
                       if name == m.PUBLIC and "traffic" in fields and
                       any(target.get("tag") for target in fields["traffic"])]
        tagged = next(target for target in public_tags[-1] if target.get("tag"))
        self.assertEqual((tagged["revision"], tagged["percent"]), (m.PUBLIC + "-old", 0))
        self.assertEqual(self.raw_cloud.service(m.PUBLIC)["trafficStatuses"][0]["revision"], m.PUBLIC + "-new")

    def test_settled_post_plan_tag_does_not_repeat_a_cloud_write(self):
        self.driver.run("pin")
        plan_path = self.root / "plan.json"
        plan_path.write_text(json.dumps(plan(m.INTERNAL + "-old")), encoding="utf-8")
        previous_calls = len(self.raw_cloud.calls)
        self.driver.run("perturb", plan_path)
        self.assertEqual(len(self.raw_cloud.calls), previous_calls)
        self.assertEqual(self.driver.restore(), [])

    def test_settled_measurements_do_not_repeat_cloud_writes(self):
        workflow = (ROOT / ".github/workflows/terraform.yml").read_text()
        measure = workflow.split("\n  measure:\n", 1)[1].split("\n  recover-failed-apply:\n", 1)[0]
        for name in ("Measure internal probe", "Prepare private proof measurement", "Measure Try proof audiences"):
            self.assertNotIn(name, measure)

    def test_workflow_isolates_measurement_from_release_recovery(self):
        workflow = (ROOT / ".github/workflows/terraform.yml").read_text()
        measure = workflow.split("\n  measure:\n", 1)
        self.assertEqual(len(measure), 2, "measure must be a separate job")
        self.assertIn("needs: [apply]", measure[1])
        self.assertIn("Restore Try platform probes", measure[1])
        self.assertIn("needs.apply.result == 'success' && 'iyi-terraform-apply' || format('iyi-measure-cleanup-{0}', github.run_id)", measure[1])
        self.assertIn("needs.apply.outputs.measure_pin_outcome == 'success'", measure[1])

    def test_tokens_passed_as_arguments_are_refused(self):
        token = "token-argument-canary"
        result = subprocess.run(["python3", str(ROOT / "scripts/measure-try-platform.py"), "measure", token],
                                text=True, capture_output=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(token, result.stdout + result.stderr)

    def test_public_probe_stays_latest_before_and_after_apply_and_tagging(self):
        self.driver.run("pin")
        self.assertEqual(self.raw_cloud.service(m.PUBLIC)["traffic"], [m.latest()])
        self.raw_cloud.apply_plan()
        self.assertEqual(self.raw_cloud.service(m.PUBLIC)["traffic"], [m.latest()])
        self.driver.run("observe", m.INTERNAL + "-old", m.INTERNAL + "-old", "true", "false")
        with patch.object(m, "probe_status", side_effect=[200, 404]):
            self.driver.run("measure_public")
        self.assertEqual(self.raw_cloud.service(m.PUBLIC)["traffic"], [m.latest()])
        for name, fields in self.raw_cloud.calls:
            if name == m.PUBLIC and "traffic" in fields:
                self.assertEqual(fields["traffic"][0], m.latest())

    def test_m1_rejects_latest_and_tagged_targets_even_when_old_gets_all_traffic(self):
        item = service(m.INTERNAL)
        item["latestCreatedRevision"] = m.INTERNAL + "-new"
        for target in (m.latest(), m.pinned(m.INTERNAL + "-old", 100, "foreign")):
            with self.subTest(target=target):
                item["traffic"] = [target]
                self.assertFalse(m.observed_new_revision(m.INTERNAL + "-old", m.INTERNAL + "-old", item)[0])

    def test_partial_consumed_epochs_make_no_writes(self):
        self.flag('{"run":true}')
        (self.root / "terraform").mkdir()
        (self.root / "terraform/locals.tf").write_text(
            'locals {\n  iyi-probe-internal = { env = { IYI_PROBE_EPOCH = "2" } }\n'
            '  iyi-probe-public = { env = { IYI_PROBE_EPOCH = "2" } }\n}\n')
        for internal_epoch, public_epoch in (("1", "2"), ("2", "1")):
            with self.subTest(internal_epoch=internal_epoch, public_epoch=public_epoch):
                (self.root / "output").unlink(missing_ok=True)
                for name, epoch in ((m.INTERNAL, internal_epoch), (m.PUBLIC, public_epoch)):
                    self.raw_cloud.services[name]["template"] = {
                        "containers": [{"env": [{"name": "IYI_PROBE_EPOCH", "value": epoch}]}]}
                stdout = io.StringIO()
                with patch.object(m, "ROOT", self.root), patch.object(m, "Cloud", return_value=self.cloud), \
                     patch.object(m.sys, "argv", ["measure", "pin"]), contextlib.redirect_stdout(stdout), \
                     patch.dict(os.environ, {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(self.root / "output")}):
                    m.main()
                self.assertEqual((self.root / "output").read_text(), "run=false\n")
                self.assertIn("partial", stdout.getvalue().lower())
                self.assertEqual(self.raw_cloud.calls, [])

    def test_m6_tag_removal_failure_is_a_residual_failure_before_return(self):
        item = self.raw_cloud.services[m.PUBLIC]
        item["latestCreatedRevision"] = item["latestReadyRevision"] = m.PUBLIC + "-new"
        item["trafficStatuses"] = [{"revision": m.PUBLIC + "-new", "percent": 100}]
        self.driver.state = {"touched": [], "public_previous": m.PUBLIC + "-old", "public_latest": m.PUBLIC + "-new"}
        original = self.raw_cloud.patch
        def deny_removal(name, fields, etag):
            if (name == m.PUBLIC and "traffic" in fields and
                    any(entry.get("tag") for entry in self.raw_cloud.services[name]["traffic"]) and
                    not any(entry.get("tag") for entry in fields["traffic"])):
                raise m.rollout.CloudError("denied", 403)
            return original(name, fields, etag)
        with patch.object(self.raw_cloud, "patch", side_effect=deny_removal), \
             patch.object(m, "probe_status", return_value=200):
            with self.assertRaises(m.MeasurementError) as error:
                self.driver.measure_public()
        self.assertIn(m.PUBLIC, str(error.exception))
        result = json.loads(self.report.read_text())["M6"]
        self.assertEqual(result["result"], "FAIL")
        self.assertIn(m.PUBLIC, result["detail"])

    def test_m6_requires_successful_tagged_and_removed_requests(self):
        self.driver.run("pin")
        self.raw_cloud.apply_plan()
        self.driver.run("observe", m.INTERNAL + "-old", m.INTERNAL + "-old", "true", "false")
        with patch.object(m, "probe_status", side_effect=[403, 404]) as request:
            self.driver.run("measure_public")
        self.assertEqual(request.call_count, 2)
        self.assertEqual(json.loads(self.report.read_text())["M6"]["result"], "FAIL")

    def test_perturb_rejects_a_non_probe_resource_with_probe_address(self):
        candidate = plan(m.INTERNAL + "-old")
        candidate["resource_changes"][0]["type"] = "google_cloud_run_v2_job"
        self.assertFalse(m.plan_measurement(candidate, m.INTERNAL + "-old")[0])

    def test_restore_verifies_own_tag_was_removed(self):
        item = self.raw_cloud.services[m.PUBLIC]
        item["traffic"].append(m.pinned(m.PUBLIC + "-old", 0, self.driver.tag))
        item["trafficStatuses"].append({"revision": m.PUBLIC + "-old", "percent": 0, "tag": self.driver.tag})
        original = self.raw_cloud.patch
        def ignore_removal(name, fields, etag):
            if name == m.PUBLIC and "traffic" in fields:
                self.raw_cloud.calls.append((name, copy.deepcopy(fields)))
                return "operation"
            return original(name, fields, etag)
        with patch.object(self.raw_cloud, "patch", side_effect=ignore_removal):
            errors = self.driver.restore()
        self.assertTrue(any(m.PUBLIC in error for error in errors))

    def test_mismatched_probe_target_epochs_refuse_before_any_write(self):
        self.flag('{"run":true}')
        (self.root / "terraform").mkdir()
        (self.root / "terraform/locals.tf").write_text(
            'locals {\n  iyi-probe-internal = { env = { IYI_PROBE_EPOCH = "2" } }\n'
            '  iyi-probe-public = { env = { IYI_PROBE_EPOCH = "1" } }\n}\n')
        with patch.object(m, "ROOT", self.root), patch.object(m, "Cloud", return_value=self.cloud), \
             patch.object(m.sys, "argv", ["measure", "pin"]), \
             patch.dict(os.environ, {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(self.root / "output")}):
            with self.assertRaisesRegex(m.MeasurementError, "epochs do not match"):
                m.main()
        self.assertEqual(self.raw_cloud.calls, [])

    def test_restore_removes_own_public_tag_without_owner_marker(self):
        item = self.raw_cloud.services[m.PUBLIC]
        item["traffic"].append(m.pinned(m.PUBLIC + "-old", 0, self.driver.tag))
        item["trafficStatuses"].append({"revision": m.PUBLIC + "-old", "percent": 0, "tag": self.driver.tag})
        self.assertEqual(self.driver.restore(), [])
        self.assertEqual(self.raw_cloud.service(m.PUBLIC)["traffic"], [m.latest()])
        self.assertFalse(any(entry.get("tag") for entry in self.raw_cloud.service(m.PUBLIC)["trafficStatuses"]))


RUN_URL = m.rollout.RUN_BASE + "/"
OP_NAME = f"projects/{m.rollout.PROJECT}/locations/{m.rollout.REGION}/operations/op-1"
OP_URL = "https://run.googleapis.com/v2/" + OP_NAME
PATCH_ANNOTATIONS = RUN_URL + m.INTERNAL + "?updateMask=annotations"
PATCH_AUDIENCES = RUN_URL + m.INTERNAL + "?updateMask=customAudiences"


class FakeHTTPResponse:
    def __init__(self, payload):
        self.payload = payload
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        return self.payload if size < 0 else self.payload[:size]


class FakeHTTP:
    """The opener under rollout.Cloud: records each request and answers only the routes it was given."""
    def __init__(self):
        self.routes = {}
        self.requests = []
        self.errors = []

    def open(self, request, timeout=None):
        key = (request.get_method(), request.full_url)
        body = json.loads(request.data) if request.data is not None else None
        self.requests.append((*key, body, {name.lower(): value for name, value in request.header_items()}))
        if key not in self.routes:
            raise AssertionError(f"unexpected cloud request: {key[0]} {key[1]}")
        status, reply = self.routes[key]
        if callable(reply):
            reply = reply(body)
        payload = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        if status >= 400:
            error = HTTPError(request.full_url, status, "fake", {}, io.BytesIO(payload))
            self.errors.append(error)
            raise error
        return FakeHTTPResponse(payload)

    def close(self):
        for error in self.errors:
            error.close()


class ProbeCloudTests(unittest.TestCase):
    """The adapter's default network is rollout.Cloud's real HTTP layer, with urllib and the token faked."""

    def setUp(self):
        self.http = FakeHTTP()
        self.addCleanup(self.http.close)
        for mocked in (patch.object(m.rollout.urllib.request, "build_opener", return_value=self.http),
                       patch.object(m.rollout.Cloud, "access_token", return_value="fake-token")):
            mocked.start()
            self.addCleanup(mocked.stop)
        self.cloud = m.Cloud()

    def test_probe_annotation_patch_reaches_cloud_run_through_the_real_transport(self):
        self.http.routes[("PATCH", PATCH_ANNOTATIONS)] = (200, {"name": OP_NAME})
        self.assertEqual(self.cloud.patch(m.INTERNAL, {"annotations": {m.OWNER: "123-1"}}, "etag-1"), OP_NAME)
        self.assertEqual(len(self.http.requests), 1)
        method, url, body, headers = self.http.requests[0]
        self.assertEqual((method, url), ("PATCH", PATCH_ANNOTATIONS))
        self.assertEqual(body, {"etag": "etag-1", "annotations": {m.OWNER: "123-1"}})
        self.assertEqual(headers["authorization"], "Bearer fake-token")
        self.assertEqual(headers["x-goog-user-project"], m.rollout.PROJECT)

    def test_stale_etag_write_sends_the_stale_etag_and_reads_the_operation_error(self):
        self.http.routes[("PATCH", PATCH_AUDIENCES)] = (200, {"name": OP_NAME})
        self.http.routes[("GET", OP_URL)] = (200, {"done": True, "error": {"code": 10}})
        self.assertEqual(self.cloud.stale_write(m.INTERNAL, {"customAudiences": []}, "stale-etag"),
                         (True, "stale etag operation error code: 10"))
        self.assertEqual([(method, url, body) for method, url, body, _ in self.http.requests], [
            ("PATCH", PATCH_AUDIENCES, {"etag": "stale-etag", "customAudiences": []}),
            ("GET", OP_URL, None),
        ])

    def test_stale_etag_success_is_reported_as_accepted(self):
        self.http.routes[("PATCH", PATCH_AUDIENCES)] = (200, {"name": OP_NAME})
        self.http.routes[("GET", OP_URL)] = (200, {"done": True, "response": {}})
        self.assertEqual(self.cloud.stale_write(m.INTERNAL, {"customAudiences": []}, "stale-etag"),
                         (False, "stale etag write was accepted"))
        self.assertEqual(self.http.requests[0][2], {"etag": "stale-etag", "customAudiences": []})

    def test_stale_etag_http_conflict_is_a_rejection(self):
        self.http.routes[("PATCH", PATCH_AUDIENCES)] = (409, b"conflict")
        self.assertEqual(self.cloud.stale_write(m.INTERNAL, {"customAudiences": []}, "stale-etag"),
                         (True, "stale etag HTTP status: 409"))

    def test_out_of_scope_services_and_fields_are_refused_before_any_request(self):
        for name in ("iyi-try", "iyi-guides", "iyi-docs", "iyi-try-runner", "", m.INTERNAL + "/../iyi-try"):
            for mask in ("traffic", "customAudiences"):
                self.http.routes[("PATCH", RUN_URL + name + "?updateMask=" + mask)] = (200, {"name": OP_NAME})
            with self.subTest(name=name):
                with self.assertRaises(m.MeasurementError):
                    self.cloud.patch(name, {"traffic": [m.latest()]}, "1")
                with self.assertRaises(m.MeasurementError):
                    self.cloud.stale_write(name, {"customAudiences": []}, "1")
        for name, fields in (
            (m.INTERNAL, {"template": {}}),
            (m.PROOF, {"template": {}}),
            (m.PUBLIC, {"env": []}),
            (m.INTERNAL, {}),
            (m.INTERNAL, {"traffic": [m.latest()], "template": {}}),
        ):
            with self.subTest(name=name, fields=fields), self.assertRaises(m.MeasurementError):
                self.cloud.patch(name, fields, "1")
        with self.assertRaises(m.MeasurementError):
            self.cloud.patch(m.INTERNAL, {"annotations": {}}, "")
        self.assertEqual(self.http.requests, [])

    def test_operation_outside_the_probe_project_is_refused(self):
        other = "projects/other/locations/us-central1/operations/op-1"
        self.http.routes[("PATCH", PATCH_ANNOTATIONS)] = (200, {"name": other})
        with self.assertRaises(m.MeasurementError) as error:
            self.cloud.patch(m.INTERNAL, {"annotations": {m.OWNER: "123-1"}}, "etag-1")
        self.assertEqual(str(error.exception), "invalid Cloud Run operation")
        self.assertEqual(len(self.http.requests), 1)

    def test_cloud_error_on_the_probe_patch_is_redacted(self):
        canary = "response-body-canary"
        self.http.routes[("PATCH", PATCH_ANNOTATIONS)] = (403, canary.encode())
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(m.rollout.CloudError) as error:
            self.cloud.patch(m.INTERNAL, {"annotations": {m.OWNER: "123-1"}}, "etag-1")
        text = str(error.exception) + stderr.getvalue()
        for expected in ("PATCH service " + m.INTERNAL, "403", "run.services.update"):
            self.assertIn(expected, text)
        self.assertNotIn(canary, text)

    def test_claim_and_restore_across_jobs_through_real_http(self):
        backend = FakeCloud()
        for item in backend.services.values():
            item.update(generation="1", observedGeneration="1", annotations={"example": "preserve"})

        def write_service(name, body):
            fields = {key: value for key, value in body.items() if key != "etag"}
            backend.patch(name, fields, body["etag"])
            return {"name": OP_NAME}

        masks = (("annotations",), ("traffic",), ("customAudiences",),
                 ("traffic", "annotations"), ("traffic", "customAudiences", "annotations"))
        for name in m.ALLOWED:
            self.http.routes[("GET", RUN_URL + name)] = (200, lambda _, name=name: backend.service(name))
            for mask in masks:
                query = m.urllib.parse.urlencode({"updateMask": ",".join(mask)})
                self.http.routes[("PATCH", RUN_URL + name + "?" + query)] = (
                    200, lambda body, name=name: write_service(name, body))
        self.http.routes[("GET", OP_URL)] = (200, {"done": True})

        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {"GITHUB_RUN_ID": "90210", "GITHUB_RUN_ATTEMPT": "1"}):
            root = Path(directory)
            driver = m.Measurement(self.cloud, root / "apply-state.json", root / "apply-results.json")
            driver.run("pin")
            driver.claim(m.PUBLIC)
            driver.update(m.PUBLIC, {"traffic": [m.latest(), m.pinned(m.PUBLIC + "-old", 0, driver.tag)]})
            _, tag_url = driver.prepare()
            driver.update(m.PROOF, {"customAudiences": [tag_url]})

            # The separate measurement job has no apply-job state file.
            resumed = m.Measurement(self.cloud, root / "measure-state.json", root / "measure-results.json")
            self.assertIsNone(resumed.state)
            self.assertEqual(resumed.restore(), [])
            for name in m.ALLOWED:
                item = backend.service(name)
                self.assertEqual(item["annotations"], {"example": "preserve"})
                self.assertEqual(item["traffic"], [m.latest()])
                self.assertEqual(item["customAudiences"], [])
                self.assertFalse(any(entry.get("tag") for entry in item["trafficStatuses"]))

            patches = [(url, body) for method, url, body, _ in self.http.requests if method == "PATCH"]
            claim_url = RUN_URL + m.INTERNAL + "?updateMask=annotations"
            self.assertEqual(patches[0], (claim_url, {"etag": "1",
                             "annotations": {"example": "preserve", m.OWNER: "90210-1"}}))
            restore_url = RUN_URL + m.PROOF + "?updateMask=traffic%2CcustomAudiences%2Cannotations"
            self.assertIn((restore_url, {"etag": "4", "traffic": [m.latest()], "customAudiences": [],
                                        "annotations": {"example": "preserve"}}), patches)
            self.assertEqual(len(patches), 10)

            public = backend.services[m.PUBLIC]
            public["latestCreatedRevision"] = public["latestReadyRevision"] = m.PUBLIC + "-new"
            public["trafficStatuses"] = [{"revision": m.PUBLIC + "-new", "percent": 100}]
            resumed.state = {"touched": [], "public_previous": m.PUBLIC + "-old", "public_latest": m.PUBLIC + "-new"}
            with patch.object(m, "probe_status", side_effect=[200, 404]) as probe:
                resumed.run("measure_public")
            public_url = f"https://{resumed.tag}---{m.PUBLIC}.a.run.app"
            self.assertEqual([call.args[0] for call in probe.call_args_list], [public_url, public_url])
            self.assertEqual(resumed.report["M6"]["result"], "PASS")
            self.assertEqual(public["annotations"], {"example": "preserve"})
            self.assertEqual(public["traffic"], [m.latest()])
            self.assertEqual(len([request for request in self.http.requests if request[0] == "PATCH"]), 14)

    def test_release_writer_still_rejects_probe_and_annotation_writes(self):
        writer = m.rollout.Cloud()
        for name, fields in ((m.INTERNAL, {"traffic": [m.latest()]}),
                             (m.PUBLIC, {"traffic": [m.latest()]}),
                             (m.PROOF, {"annotations": {m.OWNER: "90210-1"}})):
            with self.subTest(name=name), self.assertRaises(m.rollout.Refused):
                writer.patch(name, fields, "1")
        self.assertEqual(self.http.requests, [])


ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "__child__":
        _, _, mode, directory = sys.argv
        m.ROOT = Path(directory)
        wrapper = m.Cloud
        m.Cloud = lambda: wrapper(PersistentCloud(m.ROOT / "cloud.json", mode == "signal-pin"))
        sys.argv = ["measurement", "pin" if mode == "signal-pin" else "restore"]
        try:
            m.main()
        except Exception as error:
            print(type(error).__name__, file=sys.stderr)
            raise SystemExit(3)
    else:
        unittest.main()
