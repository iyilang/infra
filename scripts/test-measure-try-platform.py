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
import tempfile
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
        item = self.services[m.INTERNAL]
        old = item["latestCreatedRevision"]
        item["latestCreatedRevision"] = item["latestReadyRevision"] = m.INTERNAL + "-new"
        item["traffic"] = [m.pinned(old)]
        item["trafficStatuses"] = [{"revision": old, "percent": 100}]
        item["etag"] = str(int(item["etag"]) + 1)


def plan(old):
    traffic = [{"type": m.REVISION, "revision": old, "percent": 100}]
    return {"resource_changes": [{"address": 'google_cloud_run_v2_service.services["iyi-probe-internal"]',
                                  "change": {"actions": ["update"], "before": {"traffic": traffic},
                                             "after": {"traffic": copy.deepcopy(traffic)},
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
            for phase in ("pin", "perturb", "prepare", "measure"):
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
        for name in ("iyi-try", "iyi-guides", "iyi-try-runner", "iyi-probe-internal/../iyi-try", ""):
            for action in (lambda: self.cloud.service(name), lambda: self.cloud.settle(name),
                           lambda: self.cloud.revisions(name),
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
        with self.assertRaises(m.MeasurementError):
            self.driver.run("perturb", plan_path)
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
            service_url, tag_url = self.driver.run("prepare")
            self.assertTrue(service_url.endswith(".run.app"))
            self.assertTrue(tag_url.endswith(".run.app"))
            self.driver.run("measure", service_token, tag_token)
        self.assert_restored()
        summary = self.root / "summary.md"
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            self.driver.finish()
        report = json.loads(self.report.read_text())
        for name in ("M1", "M2", "M3", "M4", "M5", "M6", "restore"):
            self.assertEqual(report[name]["result"], "PASS", (name, report[name]))
            self.assertIn("| " + name + " | PASS |", summary.read_text())
        self.assertEqual({name for name, _ in self.raw_cloud.calls}, set(m.ALLOWED))
        tagged_public = [fields["traffic"] for name, fields in self.raw_cloud.calls
                         if name == m.PUBLIC and "traffic" in fields and
                         any(target.get("tag") for target in fields["traffic"])]
        self.assertEqual(len(tagged_public), 1)
        tagged = next(target for target in tagged_public[0] if target.get("tag"))
        self.assertEqual((tagged["revision"], tagged["percent"]), (m.PUBLIC + "-older", 0))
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

    def test_tokens_passed_as_arguments_are_refused(self):
        token = "token-argument-canary"
        result = subprocess.run(["python3", str(ROOT / "scripts/measure-try-platform.py"), "measure", token],
                                text=True, capture_output=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(token, result.stdout + result.stderr)


ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    unittest.main()
