#!/usr/bin/env python3
"""Exercise staged releases and crash recovery against a stateful fake Cloud Run."""
import contextlib
import copy
import importlib.util
import json
import os
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("rollout_safety_tests", HERE / "test-try-rollout.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
r = base.r

FAKE_CURL = r'''#!/usr/bin/env python3
import json, os, pathlib, re, sys
args = sys.argv[1:]
url = next((value for value in args if value.startswith("https://")), "")
assert url, "missing URL"
assert not any("authorization:" in value.lower() for value in args), "credential in argv"
assert "IYI_TRY_COMPAT_TOKEN" not in os.environ, "credential inherited by curl"
authenticated = "--config" in args
if authenticated:
    assert sys.stdin.read() == 'header = "Authorization: Bearer fake-token"\n'
calls_path = pathlib.Path(os.environ["FAKE_CALLS"])
calls = json.loads(calls_path.read_text())
calls.append({"url": url, "authenticated": authenticated})
calls_path.write_text(json.dumps(calls))
def option(name):
    return args[args.index(name) + 1] if name in args else None
status = "200"
headers = "HTTP/2 200\r\nX-Robots-Tag: noindex\r\n\r\n"
if "iyi-try-runner" in url or ("iyi-try-proof" in url and not authenticated):
    status, body = "403", ""
elif url.endswith("/hostile.iyi"):
    body = "puts 1\n"
elif url.endswith("/expect-confined.txt"):
    body = pathlib.Path(os.environ["FAKE_MANIFEST"]).read_text()
elif "iyi-guides" in url:
    if url.endswith("/health"): body = "ok"
    elif url.endswith("/installing.md") or (url.endswith("/installing") and "Accept: text/markdown" in args):
        body = "# Installing\n"
    elif url.endswith("/installing"):
        body = '<!doctype html><link href="/assets/site.0123456789ab.css">'
        headers = "HTTP/2 200\r\nCache-Control: public, max-age=300, s-maxage=600\r\n\r\n"
    elif url.endswith(".css"):
        body = "body{}"
        headers = "HTTP/2 200\r\nCache-Control: public, max-age=31536000, immutable\r\n\r\n"
    elif url.endswith("/guides.json"):
        body = json.dumps({"commit": os.environ["FAKE_GUIDES_COMMIT"],
                           "parts": [{"chapters": [{"slug": "installing"}]}]})
    elif url.endswith("/search?q=install"):
        headers = "HTTP/2 200\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        body = "<!doctype html>\n<title>Search: install guides</title>"
    else: body = "<html>guides</html>"
elif url.endswith("/health"):
    body = json.dumps({"status": "ok"})
elif url.endswith("/api/v1/versions"):
    body = json.dumps({"versions": [{"version": "0.22.0"}]})
elif url.endswith("/openapi.json"):
    body = json.dumps({"openapi": "3.0.0"})
elif url.endswith("/api/v1/limits"):
    body = json.dumps({"client": {"ip": "unknown", "source": "shared"},
                       "global": {"daily_runner_seconds": 36000, "runner_slots": 1}})
elif url.endswith("/api/v1/run"):
    hostile = any("hostile-request.json" in value for value in args)
    output = pathlib.Path(os.environ["FAKE_HOSTILE"]).read_text() if hostile else "hello, iyi\n"
    body = json.dumps({"phase": "run", "exit_code": 0, "timed_out": False,
                       "stdout_truncated": False, "stdout": output})
else:
    headers = "HTTP/2 200\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
    body = '<!doctype html><html><head><title>iyi try</title><script src="/assets/app.js" defer></script></head><body><main><textarea id="source"></textarea><button type="button" id="run">Run</button><p id="status"></p><pre id="out"></pre></main></body></html>'
if option("--dump-header"):
    pathlib.Path(option("--dump-header")).write_text(headers)
output = option("--output") or option("-o")
if output:
    pathlib.Path(output).write_text(body)
else:
    sys.stdout.write(body)
writeout = option("--write-out") or option("-w")
if writeout:
    match = re.search(r"%output\{([^}]+)\}", writeout)
    if match: pathlib.Path(match.group(1)).write_text(status)
    else: sys.stdout.write(status)
if "--fail" in args and int(status) >= 400:
    sys.exit(22)
'''

FAKE_GCLOUD = r'''#!/usr/bin/env python3
import json, os, sys
assert sys.argv[1:4] == ["run", "services", "describe"]
assert sys.argv[4] == "iyi-try"
print(json.dumps({"template": {"containers": [{"env": [
    {"name": "RUNNER_URL", "value": os.environ["FAKE_RUNNER_URL"]}]}]}}))
'''


def environment():
    return {"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "a" * 40,
            "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang", "IYI_TRY_PUBLIC": "true",
            "TF_VAR_try_accounts_ready": "true", "TF_VAR_try_daily_runner_seconds": "36000",
            "IYI_TRY_COMPAT_TOKEN": "fake-token"}


def dump_cloud(cloud, path):
    path.write_text(json.dumps({"objects": cloud.objects, "services": cloud.services, "policies": cloud.policies,
                                "next_generation": cloud.next_generation}))


def load_cloud(path):
    state = json.loads(path.read_text())
    cloud = base.FakeCloud()
    cloud.objects = {name: (item[0], item[1]) for name, item in state["objects"].items()}
    cloud.services, cloud.policies = state["services"], state["policies"]
    cloud.next_generation = state["next_generation"]
    return cloud


def recover_in_fresh_process(cloud, root):
    path = root / "cloud-state.json"
    dump_cloud(cloud, path)
    result = subprocess.run([sys.executable, __file__, "--recover", str(root), str(path)],
                            text=True, capture_output=True, check=True, timeout=15)
    return load_cloud(path), json.loads(result.stdout)


def run_recovery_child():
    root, path = Path(sys.argv[2]), Path(sys.argv[3])
    cloud = load_cloud(path)
    result = r.Rollout(cloud, environment(), root).recover()
    dump_cloud(cloud, path)
    print(json.dumps(result))


def run_terminated_child():
    root, path, stop = Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4])
    cloud = load_cloud(path)
    env = environment()
    env["TF_VAR_service_images"] = json.dumps(
        {name: r.image_of(r.template_of(cloud.services[name])) for name in r.SERVICES})
    driver = r.Rollout(cloud, env, root)
    count = [0]
    def checkpoint():
        count[0] += 1
        dump_cloud(cloud, path)
        if count[0] == stop:
            os._exit(86)
    def wrap(method):
        def call(*args, **kwargs):
            result = method(*args, **kwargs)
            checkpoint()
            return result
        return call
    for method in ("put_object", "delete_object", "patch"):
        setattr(cloud, method, wrap(getattr(cloud, method)))
    driver.run_helper = lambda *args: checkpoint()
    driver.stage()
    for name in r.SERVICES:
        driver.release(name)
    driver.commit()


class Crash(BaseException):
    pass


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "deploy").mkdir()
        (self.root / "deploy/try-release.json").write_text('{"zero_downtime": true}')
        self.cloud = base.FakeCloud()
        self.env = environment()
        self.driver = r.Rollout(self.cloud, self.env, self.root)
        self.driver.begin()
        self.original_policies = copy.deepcopy(self.cloud.policies)
        self.images = {}
        for index, name in enumerate(r.SERVICES):
            svc = self.cloud.services[name]
            svc["template"] = base.template("abc"[index])
            svc["latestCreatedRevision"] = name + "-new"
            # U1: latestReady remains the old serving revision while new is 0%.
            svc["latestReadyRevision"] = name + "-old"
            generation = str(int(svc["generation"]) + 1)
            svc.update(generation=generation, observedGeneration=generation, etag="e" + generation)
            self.images[name] = svc["template"]["containers"][0]["image"]
        self.env["TF_VAR_service_images"] = json.dumps(self.images)
        self.driver.env.update(self.env)
        self.helpers = []
        self.cloud.calls.clear()
        self.driver.run_helper = self.helper

    def helper(self, script, args, extra, timeout):
        self.helpers.append((script, args, copy.deepcopy(extra)))

    def run_all(self):
        self.driver.stage()
        for name in r.SERVICES:
            self.driver.release(name)
        self.driver.commit()

    def assert_clean(self, cloud, committed):
        self.assertIsNone(cloud.get_object(r.ACTIVE)[0])
        current = cloud.get_object(r.CURRENT)[0]
        self.assertEqual(current["kind"], "committed" if committed else "adopted")
        for name in r.SERVICES:
            svc = cloud.services[name]
            self.assertEqual(r.serving(svc), name + ("-new" if committed else "-old"))
            self.assertFalse(any(tag for _, _, tag in r.signature(svc)))
        self.assertEqual(cloud.services[r.SERVICES[0]]["customAudiences"], [])
        self.assertEqual(cloud.policies, self.original_policies)
        self.assertFalse(any(tag for _, _, tag in r.signature(cloud.services[r.PROOF])))

    def test_all_candidate_and_rollback_boundaries_round_trip(self):
        states = set()
        boundaries = 0
        active_boundaries = 0
        promoted = None

        def trace(cloud, evolve):
            def capture():
                nonlocal boundaries, active_boundaries
                boundaries += 1
                active = cloud.get_object(r.ACTIVE)[0]
                if active is not None:
                    record = json.loads(json.dumps(active))
                    self.assertEqual(record, active)
                    r.validate_active_record(record)
                    states.add(record["state"])
                    active_boundaries += 1

            def wrap(method):
                def call(*args, **kwargs):
                    result = method(*args, **kwargs)
                    capture()
                    return result
                return call

            with contextlib.ExitStack() as stack:
                for method in ("put_object", "delete_object", "patch"):
                    stack.enter_context(patch.object(cloud, method, wrap(getattr(cloud, method))))
                stack.enter_context(patch.object(r.Rollout, "run_helper", lambda *args: capture()))
                evolve(capture)

        for mask in range(8):
            with self.subTest(mask=mask):
                cloud = base.FakeCloud()
                def trajectory(capture):
                    nonlocal promoted
                    env = dict(self.env)
                    r.Rollout(cloud, env, self.root).begin()
                    for index, name in enumerate(r.SERVICES):
                        service = cloud.services[name]
                        if mask & (1 << index):
                            service["template"] = base.template("abc"[index])
                            service["latestCreatedRevision"] = name + "-new"
                        elif mask in (0, 1, 3):
                            service["latestCreatedRevision"] = name + "-incidental"
                        generation = str(int(service["generation"]) + 1)
                        service.update(generation=generation, observedGeneration=generation, etag="e" + generation)
                    env["TF_VAR_service_images"] = json.dumps({
                        name: r.image_of(r.template_of(cloud.services[name])) for name in r.SERVICES})
                    capture()
                    r.Rollout(cloud, env, self.root).stage()
                    for name in r.SERVICES:
                        r.Rollout(cloud, env, self.root).release(name)
                    if mask == 7:
                        promoted = base.FakeCloud()
                        promoted.objects = copy.deepcopy(cloud.objects)
                        promoted.services = copy.deepcopy(cloud.services)
                        promoted.policies = copy.deepcopy(cloud.policies)
                        promoted.next_generation = cloud.next_generation
                    r.Rollout(cloud, env, self.root).commit()
                trace(cloud, trajectory)
        self.assertIsNotNone(promoted)
        trace(promoted, lambda _: r.Rollout(promoted, self.env, self.root).recover())
        self.assertTrue({"planned", "staged", "releasing", "rolling-back", "committed"} <= states)
        self.assertGreater(boundaries, 0)
        self.assertGreater(active_boundaries, 0)
        print(f"validated {active_boundaries} active records across {boundaries} lifecycle boundaries")

    def test_writer_records_round_trip_at_every_write(self):
        original = self.cloud.put_object
        states = set()
        snapshots = []
        def checked_write(name, value, generation):
            if name == r.ACTIVE:
                record = json.loads(json.dumps(value))
                self.assertEqual(record, value)
                r.validate_active_record(record)
                states.add(record["state"])
                snapshots.append(record)
            return original(name, value, generation)
        self.cloud.put_object = checked_write
        self.run_all()
        self.assertTrue({"planned", "staged", "releasing", "committed"} <= states)
        self.assertGreater(len(snapshots), 20)

    def test_stage_refuses_invalid_saved_environment_before_writes(self):
        record, generation = self.cloud.objects[r.ACTIVE]
        record["services"]["iyi-try"]["previous"]["template"]["containers"][0]["env"] = [None]
        self.cloud.objects[r.ACTIVE] = (record, generation)
        self.cloud.calls.clear()
        with self.assertRaises(r.Refused):
            self.driver.stage()
        self.assertEqual(self.cloud.calls, [])

    def test_stage_never_persists_invalid_candidate_environment(self):
        self.cloud.services["iyi-try"]["template"]["containers"][0]["env"] = [None]
        self.cloud.calls.clear()
        with self.assertRaises(r.Refused):
            self.driver.stage()
        record = self.cloud.get_object(r.ACTIVE)[0]
        r.validate_active_record(record)
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_full_release_uses_old_front_proof_and_promotes_in_dependency_order(self):
        self.driver.stage()
        record = self.cloud.get_object(r.ACTIVE)[0]
        self.assertEqual(record["proof"]["image"], base.template("2")["containers"][0]["image"])
        self.assertNotEqual(record["proof"]["image"], self.images["iyi-try"])
        self.assertEqual(self.cloud.services[r.SERVICES[0]]["latestReadyRevision"], r.SERVICES[0] + "-old")
        for name in r.SERVICES:
            candidate = record["services"][name]["candidate"]
            self.assertRegex(candidate["tag"], r"^t[0-9a-f]{24}$")
            self.assertTrue(candidate["tag_uri"].startswith("https://" + candidate["tag"] + "---"))
        for name in r.SERVICES:
            self.driver.release(name)
        self.assertEqual([x[0] for x in self.helpers], ["try-compat-proof.sh", "try-live-smoke.sh", "smoke.sh",
                                                       "try-live-smoke.sh", "smoke.sh", "try-live-smoke.sh"])
        self.assertEqual(self.helpers[2][2]["IYI_TRY_PROOF_MODE"], "direct")
        self.assertEqual(self.helpers[2][2]["IYI_TRY_DIRECT_URL"], self.helpers[2][2]["IYI_TRY_PROOF_URL"])
        self.assertEqual(self.helpers[4][2]["IYI_TRY_SMOKE_SECTIONS"], "guides")
        self.driver.commit()
        self.assert_clean(self.cloud, True)
        promotions = [call[1] for call in self.cloud.calls if call[0] == "patch" and call[1] in r.SERVICES and
                      call[2].get("traffic") == [r.revision_target(call[1] + "-new")]]
        self.assertEqual(promotions, list(r.SERVICES))

    def test_cli_runs_stage_release_and_commit_against_fake_cloud(self):
        with patch.object(r.Rollout, "run_helper", side_effect=self.helper):
            for args in (["stage"], *[["release", name] for name in r.SERVICES], ["commit"]):
                with self.subTest(args=args):
                    self.assertEqual(r.main(args, cloud=self.cloud, env=self.env, root=self.root), 0)
        self.assert_clean(self.cloud, True)

    def test_cli_release_runs_real_helpers_against_fake_cloud_and_http(self):
        (self.root / "scripts").symlink_to(HERE, target_is_directory=True)
        images = json.loads((HERE.parent / "deploy/images.json").read_text())
        (self.root / "deploy/images.json").write_text(json.dumps(images))
        probe_spec = importlib.util.spec_from_file_location("probe_validation", HERE / "check-try-probes.py")
        probes = importlib.util.module_from_spec(probe_spec)
        probe_spec.loader.exec_module(probes)
        entries = [f"{name}: {value}" for name, value in probes.REQUIRED.items()]
        manifest, hostile = self.root / "manifest", self.root / "hostile"
        manifest.write_text("\n".join(entries) + "\n")
        hostile.write_text("\n".join("PROBE " + entry for entry in entries) + "\nLESSON_OK sum=20\n")
        commands = self.root / "bin"
        commands.mkdir()
        for name, content in (("curl", FAKE_CURL), ("gcloud", FAKE_GCLOUD)):
            path = commands / name
            path.write_text(content)
            path.chmod(0o755)
        calls = self.root / "http-calls.json"
        calls.write_text("[]")
        for name in r.SERVICES + (r.PROOF,):
            self.cloud.services[name]["uri"] = f"https://{name}-test-uc.a.run.app"
        self.env.update({
            "PATH": str(commands) + os.pathsep + os.environ["PATH"],
            "FAKE_CALLS": str(calls), "FAKE_MANIFEST": str(manifest), "FAKE_HOSTILE": str(hostile),
            "FAKE_GUIDES_COMMIT": images["guides"]["commit"],
            "FAKE_RUNNER_URL": self.cloud.services[r.SERVICES[0]]["uri"],
            "IYI_TRY_PROOF_INTERVAL": "0",
        })
        for args in (["stage"], *[["release", name] for name in r.SERVICES], ["commit"]):
            with self.subTest(args=args):
                self.assertEqual(r.main(args, cloud=self.cloud, env=self.env, root=self.root), 0)
        self.assert_clean(self.cloud, True)
        requests = json.loads(calls.read_text())
        self.assertTrue(any("iyi-try-proof" in call["url"] and call["authenticated"] for call in requests))
        self.assertTrue(any("---iyi-try-hash-" in call["url"] for call in requests))
        self.assertTrue(any("---iyi-guides-hash-" in call["url"] for call in requests))
        self.assertFalse(any("iyi-guides" in call["url"] and "/api/" in call["url"] for call in requests))
        self.assertTrue(all(not call["authenticated"] or "iyi-try-proof" in call["url"] for call in requests))

    def test_apply_moved_candidate_is_recorded_before_refusal_and_rolled_back(self):
        service = self.cloud.services["iyi-try"]
        service["traffic"] = [r.revision_target("iyi-try-new")]
        service["trafficStatuses"] = [{"revision": "iyi-try-new", "percent": 100}]
        with self.assertRaisesRegex(r.Refused, "serving revision changed"):
            self.driver.stage()
        record = self.cloud.get_object(r.ACTIVE)[0]
        self.assertTrue(record["services"]["iyi-try"]["observed"]["moved_by_apply"])
        self.assertEqual(record["services"]["iyi-try"]["candidate"]["revision"], "iyi-try-new")
        cloud, result = recover_in_fresh_process(self.cloud, self.root)
        self.assertEqual(result["reason"], "rollback completed")
        self.assert_clean(cloud, False)

    def test_bad_image_map_still_records_all_apply_moves_before_refusal(self):
        service = self.cloud.services["iyi-try"]
        service["traffic"] = [r.revision_target("iyi-try-new")]
        service["trafficStatuses"] = [{"revision": "iyi-try-new", "percent": 100}]
        self.driver.env["TF_VAR_service_images"] = "{bad"
        with self.assertRaisesRegex(r.Refused, "image map"):
            self.driver.stage()
        record = self.cloud.get_object(r.ACTIVE)[0]
        for name in r.SERVICES:
            self.assertEqual(record["services"][name]["candidate"]["revision"], name + "-new")
        recovered, result = recover_in_fresh_process(self.cloud, self.root)
        self.assertFalse(result["unverifiable"], result)
        self.assert_clean(recovered, False)

    def test_new_revision_with_unchanged_template_is_not_a_candidate(self):
        for index, name in enumerate(r.SERVICES):
            self.cloud.services[name]["template"] = base.template(str(index + 1))
            self.images[name] = self.cloud.services[name]["template"]["containers"][0]["image"]
        self.driver.env["TF_VAR_service_images"] = json.dumps(self.images)
        self.driver.stage()
        record = self.cloud.get_object(r.ACTIVE)[0]
        for name in r.SERVICES:
            self.assertIsNone(record["services"][name]["candidate"])
            self.assertEqual(record["services"][name]["status"], "skipped")
        self.driver.commit()
        self.assertIsNone(self.cloud.get_object(r.ACTIVE)[0])
        self.assertEqual(self.cloud.get_object(r.CURRENT)[0]["services"]["iyi-try"]["revision"], "iyi-try-old")
        self.assertEqual(self.helpers, [])

    def test_release_rejects_out_of_order_even_when_overall_state_is_releasing(self):
        self.driver.stage()
        record = self.cloud.get_object(r.ACTIVE)[0]
        record["state"] = "releasing"
        _, generation = self.cloud.get_object(r.ACTIVE)
        self.cloud.put_object(r.ACTIVE, record, generation)
        with self.assertRaisesRegex(r.Refused, "out of order"):
            self.driver.release("iyi-try")

    def test_rechecks_runner_tag_and_proof_binding_after_compatibility(self):
        self.driver.stage()
        original = self.driver.run_helper
        def change_proof(script, args, extra, timeout):
            original(script, args, extra, timeout)
            if script == "try-compat-proof.sh":
                env = self.cloud.services[r.PROOF]["template"]["containers"][0]["env"]
                next(x for x in env if x["name"] == "RUNNER_URL")["value"] = "https://other.run.app"
        self.driver.run_helper = change_proof
        with self.assertRaisesRegex(r.Refused, "not bound"):
            self.driver.release(r.SERVICES[0])
        self.assertEqual(r.serving(self.cloud.services[r.SERVICES[0]]), r.SERVICES[0] + "-old")

    def test_commit_refuses_unfinished_and_foreign_state(self):
        self.driver.stage()
        with self.assertRaises(r.Refused):
            self.driver.commit()
        for name in r.SERVICES:
            self.driver.release(name)
        self.cloud.services[r.SERVICES[0]]["customAudiences"] = ["https://foreign.run.app"]
        with self.assertRaises(r.Refused):
            self.driver.commit()
        self.assertNotEqual(self.cloud.get_object(r.ACTIVE)[0]["state"], "committed")

    def test_commit_refuses_a_leftover_tag_or_split_traffic(self):
        self.driver.stage()
        for name in r.SERVICES:
            self.driver.release(name)
        original = copy.deepcopy(self.cloud.services["iyi-try"])
        tag = "t" + "a" * 24
        self.cloud.services["iyi-try"]["traffic"].append(r.revision_target("iyi-try-old", 0, tag))
        self.cloud.services["iyi-try"]["trafficStatuses"].append(
            {"revision": "iyi-try-old", "percent": 0, "tag": tag})
        with self.assertRaises(r.Refused):
            self.driver.commit()
        self.cloud.services["iyi-try"] = copy.deepcopy(original)
        self.cloud.services["iyi-try"]["trafficStatuses"] = [
            {"revision": "iyi-try-new", "percent": 50}, {"revision": "iyi-try-old", "percent": 50}]
        with self.assertRaises(r.Refused):
            self.driver.commit()
        self.assertNotEqual(self.cloud.get_object(r.ACTIVE)[0]["state"], "committed")

    def test_tag_is_rechecked_after_candidate_proof(self):
        self.driver.stage()
        self.driver.release(r.SERVICES[0])
        original = self.driver.run_helper
        def redirect_tag(script, args, extra, timeout):
            original(script, args, extra, timeout)
            if script == "smoke.sh":
                entries = self.cloud.services["iyi-try"]["trafficStatuses"]
                next(entry for entry in entries if entry.get("tag"))["uri"] = "https://other.run.app"
        self.driver.run_helper = redirect_tag
        with self.assertRaises(r.Refused):
            self.driver.release("iyi-try")
        self.assertEqual(r.serving(self.cloud.services["iyi-try"]), "iyi-try-old")
        recovered, result = recover_in_fresh_process(self.cloud, self.root)
        self.assertFalse(result["unverifiable"])
        self.assert_clean(recovered, False)

    def test_every_helper_failure_and_termination_rolls_back_in_a_fresh_process(self):
        initial = self.root / "before-helpers.json"
        dump_cloud(self.cloud, initial)
        for fault in ("failure", "termination"):
            for fail_at in range(1, 7):
                with self.subTest(fault=fault, helper=fail_at):
                    cloud = load_cloud(initial)
                    driver = r.Rollout(cloud, self.env, self.root)
                    calls = [0]
                    def fail(script, args, extra, timeout):
                        calls[0] += 1
                        if calls[0] == fail_at:
                            if fault == "failure":
                                raise r.Refused("injected proof failure")
                            raise Crash()
                    driver.run_helper = fail
                    try:
                        driver.stage()
                        for name in r.SERVICES:
                            driver.release(name)
                        driver.commit()
                    except (r.Refused, Crash):
                        pass
                    self.assertEqual(calls[0], fail_at)
                    recovered, result = recover_in_fresh_process(cloud, self.root)
                    self.assertFalse(result["unverifiable"], result)
                    self.assert_clean(recovered, False)

    def test_unknown_service_write_is_refused_before_cloud_call(self):
        cloud = r.Cloud()
        calls = []
        cloud.json = lambda *args: calls.append(args)
        with self.assertRaises(r.Refused):
            cloud.patch("somebody-elses-service", {"traffic": [r.latest_target()]}, "etag")
        self.assertEqual(calls, [])

    def test_iam_change_after_intent_refuses_the_patch(self):
        original = self.cloud.put_object
        def change_policy(name, value, generation):
            result = original(name, value, generation)
            if (name == r.ACTIVE and value.get("events") and
                    value["events"][-1].get("step") == "tag" and
                    value["events"][-1].get("status") == "intent"):
                self.cloud.policies[r.SERVICES[0]] = base.policy("allUsers")
            return result
        self.cloud.put_object = change_policy
        with self.assertRaisesRegex(r.Contention, "IAM changed"):
            self.driver.stage()
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_service_change_with_same_etag_after_intent_refuses_the_patch(self):
        original = self.cloud.put_object
        def change_service(name, value, generation):
            result = original(name, value, generation)
            if (name == r.ACTIVE and value.get("events") and
                    value["events"][-1].get("step") == "tag" and
                    value["events"][-1].get("status") == "intent"):
                service = self.cloud.services[r.SERVICES[0]]
                service["traffic"] = [r.revision_target(r.SERVICES[0] + "-foreign")]
                service["trafficStatuses"] = [{"revision": r.SERVICES[0] + "-foreign", "percent": 100}]
            return result
        self.cloud.put_object = change_service
        with self.assertRaisesRegex(r.Contention, "changed after mutation intent"):
            self.driver.stage()
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_lost_patch_response_converges_without_a_second_write(self):
        self.cloud.lost_patch = True
        self.driver.stage()
        runner_patches = [call for call in self.cloud.calls if call[0] == "patch" and call[1] == r.SERVICES[0]
                          and "traffic" in call[2] and len(call[2]["traffic"]) == 2]
        self.assertEqual(len(runner_patches), 1)
        self.assertEqual(self.cloud.get_object(r.ACTIVE)[0]["services"][r.SERVICES[0]]["status"], "staged")

    def test_every_write_failure_and_termination_recovers_in_a_fresh_process(self):
        # Count actual write boundaries in a complete run, then inject each fault
        # before or after that exact boundary, including the durable commit point.
        initial = self.root / "initial.json"
        dump_cloud(self.cloud, initial)
        self.run_all()
        count = sum(call[0] in ("put", "delete", "patch") for call in self.cloud.calls)
        self.assertGreater(count, 20)
        for fault in ("failure", "termination"):
            for index in range(1, count + 1):
                with self.subTest(fault=fault, write=index):
                    cloud = load_cloud(initial)
                    driver = r.Rollout(cloud, self.env, self.root)
                    driver.run_helper = self.helper
                    counter = [0]
                    originals = {name: getattr(cloud, name) for name in ("put_object", "delete_object", "patch")}
                    def wrap(method):
                        def call(*args, **kwargs):
                            counter[0] += 1
                            if fault == "failure" and counter[0] == index:
                                raise r.CloudError("injected write failure", 503)
                            result = method(*args, **kwargs)
                            if fault == "termination" and counter[0] == index:
                                raise Crash()
                            return result
                        return call
                    for method, original in originals.items():
                        setattr(cloud, method, wrap(original))
                    try:
                        driver.stage()
                        for name in r.SERVICES:
                            driver.release(name)
                        driver.commit()
                    except (r.Refused, Crash):
                        pass
                    for method, original in originals.items():
                        setattr(cloud, method, original)
                    self.assertGreaterEqual(counter[0], index)
                    state = cloud.get_object(r.ACTIVE)[0]
                    if state is not None:
                        round_trip = json.loads(json.dumps(state))
                        self.assertEqual(round_trip, state)
                        r.validate_active_record(round_trip)
                    history = cloud.get_object("try-release/history/123-1.json")[0]
                    committed = bool((state and state.get("state") == "committed") or
                                     (history and history.get("outcome") == "committed"))
                    recovered, result = recover_in_fresh_process(cloud, self.root)
                    self.assertFalse(result["unverifiable"], result)
                    self.assert_clean(recovered, committed)


    def test_abrupt_process_termination_at_each_boundary_recovers_fresh(self):
        initial = self.root / "termination-initial.json"
        dump_cloud(self.cloud, initial)
        self.run_all()
        count = sum(call[0] in ("put", "delete", "patch") for call in self.cloud.calls) + len(self.helpers)
        self.assertGreater(count, 20)
        path = self.root / "termination-state.json"
        for index in range(1, count + 1):
            with self.subTest(boundary=index):
                path.write_text(initial.read_text())
                child = subprocess.run([sys.executable, __file__, "--terminate", str(self.root), str(path), str(index)],
                                       capture_output=True, text=True, timeout=15)
                self.assertEqual(child.returncode, 86, child.stderr)
                cloud = load_cloud(path)
                state = cloud.get_object(r.ACTIVE)[0]
                if state is not None:
                    round_trip = json.loads(json.dumps(state))
                    self.assertEqual(round_trip, state)
                    r.validate_active_record(round_trip)
                history = cloud.get_object("try-release/history/123-1.json")[0]
                committed = bool((state and state.get("state") == "committed") or
                                 (history and history.get("outcome") == "committed"))
                recovered, result = recover_in_fresh_process(cloud, self.root)
                self.assertFalse(result["unverifiable"], result)
                self.assert_clean(recovered, committed)


    def test_first_stage_record_contains_all_apply_candidates_before_crash(self):
        guides = self.cloud.services["iyi-guides"]
        guides["traffic"] = [r.revision_target("iyi-guides-new")]
        guides["trafficStatuses"] = [{"revision": "iyi-guides-new", "percent": 100}]
        original = self.cloud.put_object
        def terminate(name, value, generation):
            result = original(name, value, generation)
            if name == r.ACTIVE:
                raise Crash()
            return result
        self.cloud.put_object = terminate
        with self.assertRaises(Crash):
            self.driver.stage()
        self.cloud.put_object = original
        record, _ = self.cloud.get_object(r.ACTIVE)
        self.assertEqual([record["services"][name]["candidate"]["revision"] for name in r.SERVICES],
                         [name + "-new" for name in r.SERVICES])
        recovered, result = recover_in_fresh_process(self.cloud, self.root)
        self.assertFalse(result["unverifiable"], result)
        self.assert_clean(recovered, False)

    def test_failed_stage_capture_writes_no_partial_snapshot_and_recovers_pinned_traffic(self):
        original = self.cloud.service
        def fail_last(name):
            if name == r.SERVICES[-1]:
                raise r.CloudError("capture interrupted")
            return original(name)
        self.cloud.service = fail_last
        with self.assertRaises(r.CloudError):
            self.driver.stage()
        self.cloud.service = original
        record, _ = self.cloud.get_object(r.ACTIVE)
        self.assertTrue(all(record["services"][name]["candidate"] is None for name in r.SERVICES))
        self.assertFalse(any(call[0] in ("put", "patch") for call in self.cloud.calls))
        recovered, result = recover_in_fresh_process(self.cloud, self.root)
        self.assertFalse(result["unverifiable"], result)
        self.assert_clean(recovered, False)

    def test_recovery_reconstructs_apply_moved_revision_before_first_stage_record(self):
        guides = self.cloud.services["iyi-guides"]
        guides["traffic"] = [r.revision_target("iyi-guides-new")]
        guides["trafficStatuses"] = [{"revision": "iyi-guides-new", "percent": 100}]
        recovered, result = recover_in_fresh_process(self.cloud, self.root)
        self.assertFalse(result["unverifiable"], result)
        self.assert_clean(recovered, False)

    def test_staged_retry_refuses_incomplete_durable_candidate(self):
        self.driver.stage()
        record, generation = self.cloud.get_object(r.ACTIVE)
        record["services"]["iyi-try"]["candidate"]["tag_uri"] = None
        self.cloud.put_object(r.ACTIVE, record, generation)
        with self.assertRaises(r.Refused):
            self.driver.stage()

    def test_runner_traffic_change_before_audience_is_refused(self):
        original = self.cloud.put_object
        def change_traffic(name, value, generation):
            result = original(name, value, generation)
            audience = value.get("runner_audience") if name == r.ACTIVE else None
            if isinstance(audience, dict) and audience.get("status") == "intent":
                svc = self.cloud.services[r.SERVICES[0]]
                svc["traffic"] = [r.revision_target("foreign")]
                svc["trafficStatuses"] = [{"revision": "foreign", "percent": 100}]
            return result
        self.cloud.put_object = change_traffic
        with self.assertRaises(r.Refused):
            self.driver.stage()
        self.assertFalse(any(call[0] == "patch" and "customAudiences" in call[2] for call in self.cloud.calls))

    def test_iam_change_during_candidate_proof_blocks_promotion(self):
        self.driver.stage()
        def change_policy(script, args, extra, timeout):
            if script == "try-compat-proof.sh":
                self.cloud.policies[r.SERVICES[0]] = base.policy("allUsers")
        self.driver.run_helper = change_policy
        with self.assertRaises(r.Refused):
            self.driver.release(r.SERVICES[0])
        self.assertEqual(r.serving(self.cloud.services[r.SERVICES[0]]), r.SERVICES[0] + "-old")

    def test_frontend_iam_must_equal_policy_admitted_at_begin(self):
        self.driver.stage()
        for name in r.SERVICES:
            self.driver.release(name)
        self.cloud.policies["iyi-try"]["bindings"][0]["members"].append("user:unexpected@example.com")
        with self.assertRaises(r.Refused):
            self.driver.commit()
        self.assertNotEqual(self.cloud.get_object(r.ACTIVE)[0]["state"], "committed")

    def test_frontend_iam_change_during_commit_blocks_irreversible_record(self):
        self.driver.stage()
        for name in r.SERVICES:
            self.driver.release(name)
        settle = self.cloud.settle
        changed = [False]
        def mutate_after_read(name):
            service = settle(name)
            if name == r.SERVICES[-1] and not changed[0]:
                self.cloud.policies["iyi-try"]["bindings"][0]["members"].append("user:unexpected@example.com")
                changed[0] = True
            return service
        self.cloud.settle = mutate_after_read
        with self.assertRaises(r.Refused):
            self.driver.commit()
        self.assertNotEqual(self.cloud.get_object(r.ACTIVE)[0]["state"], "committed")

    def test_dependency_change_during_candidate_proof_blocks_promotion(self):
        self.driver.stage()
        self.driver.release(r.SERVICES[0])
        def change_runner(script, args, extra, timeout):
            if script == "smoke.sh":
                svc = self.cloud.services[r.SERVICES[0]]
                svc["traffic"] = [r.revision_target(r.SERVICES[0] + "-old")]
                svc["trafficStatuses"] = [{"revision": r.SERVICES[0] + "-old", "percent": 100}]
        self.driver.run_helper = change_runner
        with self.assertRaises(r.Refused):
            self.driver.release("iyi-try")
        self.assertEqual(r.serving(self.cloud.services["iyi-try"]), "iyi-try-old")

    def test_unknown_later_front_blocks_first_promotion(self):
        self.driver.stage()
        svc = self.cloud.services["iyi-guides"]
        svc["traffic"] = [r.revision_target("foreign")]
        svc["trafficStatuses"] = [{"revision": "foreign", "percent": 100}]
        with self.assertRaises(r.Refused):
            self.driver.release(r.SERVICES[0])
        self.assertEqual(r.serving(self.cloud.services[r.SERVICES[0]]), r.SERVICES[0] + "-old")

    def test_completed_stage_and_commit_are_idempotent_for_same_transaction(self):
        self.driver.stage()
        self.cloud.calls.clear()
        self.driver.stage()
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))
        for name in r.SERVICES:
            self.driver.release(name)
        self.driver.commit()
        self.cloud.calls.clear()
        self.driver.commit()
        self.assertEqual(self.cloud.calls, [])
        current, gen = self.cloud.get_object(r.CURRENT)
        current["tx"] = "999-1"
        self.cloud.put_object(r.CURRENT, current, gen)
        with self.assertRaises(r.Refused):
            self.driver.commit()

    def test_failed_proof_revision_restores_saved_template(self):
        initial = copy.deepcopy(self.cloud.services[r.PROOF])
        patch_service = self.cloud.patch
        def fail_new_proof(name, fields, etag):
            result = patch_service(name, fields, etag)
            if name == r.PROOF and "template" in fields:
                svc = self.cloud.services[name]
                if fields["template"] != initial["template"]:
                    svc["latestReadyRevision"] = initial["latestReadyRevision"]
                    svc["traffic"] = copy.deepcopy(initial["traffic"])
                    svc["trafficStatuses"] = copy.deepcopy(initial["trafficStatuses"])
                    svc["terminalCondition"] = {"state": "CONDITION_FAILED"}
                else:
                    svc["terminalCondition"] = {"state": "CONDITION_SUCCEEDED"}
            return result
        self.cloud.patch = fail_new_proof
        with self.assertRaises(r.Refused):
            self.driver.stage()
        self.assertEqual(self.cloud.services[r.PROOF]["traffic"], initial["traffic"])
        self.assertEqual(self.cloud.services[r.PROOF]["trafficStatuses"], initial["trafficStatuses"])
        result = r.Rollout(self.cloud, self.env, self.root).recover()
        self.assertFalse(result["unverifiable"], result)
        self.assertEqual(r.template_of(self.cloud.services[r.PROOF]), r.template_of(initial))
        self.assertTrue(r.ready(self.cloud.services[r.PROOF]))
        self.assert_clean(self.cloud, False)
        self.assertEqual(r.Rollout(self.cloud, self.env, self.root).classify()[0], "zero-downtime")

    def test_tag_url_trailing_slash_is_normalized_before_proof(self):
        patch_service = self.cloud.patch
        def trailing_slash(name, fields, etag):
            result = patch_service(name, fields, etag)
            for status in self.cloud.services[name]["trafficStatuses"]:
                if status.get("tag"):
                    status["uri"] += "/"
            return result
        self.cloud.patch = trailing_slash
        self.driver.stage()
        for item in self.driver.record["services"].values():
            self.assertFalse(item["candidate"]["tag_uri"].endswith("/"))

    def test_cloud_writer_sends_observed_etag_in_patch_body(self):
        cloud = r.Cloud()
        requests = []
        cloud.json = lambda *args: (requests.append(args) or
                                   ({"name": f"projects/{r.PROJECT}/locations/{r.REGION}/operations/op"}, {}))
        cloud.patch(r.SERVICES[0], {"customAudiences": []}, "observed-etag")
        self.assertEqual(requests[0][2]["etag"], "observed-etag")

    def test_helper_timeout_stops_child_process_group(self):
        scripts = self.root / "scripts"
        scripts.mkdir()
        marker = self.root / "escaped-child"
        (scripts / "slow.sh").write_text(f"(sleep 0.6; echo escaped > '{marker}') &\nwait\n")
        with self.assertRaises(r.Refused):
            self.driver.__class__.run_helper(self.driver, "slow.sh", [], {}, 0.1)
        import time
        time.sleep(0.8)
        self.assertFalse(marker.exists())

    def test_service_read_never_requests_a_revision_resource(self):
        cloud = r.Cloud()
        calls = []
        def response(method, url, body=None):
            calls.append((method, url))
            if "/revisions/" in url:
                raise AssertionError("deployment identity cannot read revisions")
            return {"latestCreatedRevision": "iyi-try-new"}, {}
        cloud.json = response
        self.assertEqual(cloud.service("iyi-try")["latestCreatedRevision"], "iyi-try-new")
        self.assertEqual(calls, [("GET", r.RUN_BASE + "/iyi-try")])

    def test_frontend_cannot_receive_an_audience_write(self):
        cloud = r.Cloud()
        cloud.json = lambda *args: self.fail("frontend audience reached Cloud Run")
        with self.assertRaises(r.Refused):
            cloud.patch("iyi-try", {"customAudiences": ["https://example.run.app"]}, "etag")
        with self.assertRaises(r.Refused):
            self.driver.patch("iyi-try", {"customAudiences": ["https://example.run.app"]},
                              "invalid-audience", self.cloud.settle("iyi-try"))

    def test_promoted_but_unsmoked_dependency_blocks_next_release(self):
        self.driver.stage()
        record, generation = self.cloud.get_object(r.ACTIVE)
        record["services"][r.SERVICES[0]]["status"] = "promoted"
        self.cloud.put_object(r.ACTIVE, record, generation)
        service = self.cloud.services[r.SERVICES[0]]
        service["traffic"] = [r.revision_target(r.SERVICES[0] + "-new")]
        service["trafficStatuses"] = [{"revision": r.SERVICES[0] + "-new", "percent": 100}]
        service["customAudiences"] = []
        with self.assertRaisesRegex(r.Refused, "out of order"):
            self.driver.release("iyi-try")
        self.assertEqual(r.serving(self.cloud.services["iyi-try"]), "iyi-try-old")

    def test_runner_audience_is_removed_before_the_promotion_write(self):
        self.driver.stage()
        patch_service = self.cloud.patch
        def observe(name, fields, etag):
            if name == r.SERVICES[0] and fields.get("traffic") == [r.revision_target(name + "-new")]:
                self.assertEqual(self.cloud.services[name]["customAudiences"], [])
            return patch_service(name, fields, etag)
        self.cloud.patch = observe
        self.driver.release(r.SERVICES[0])

    def test_commit_rejects_even_its_own_remaining_runner_audience(self):
        self.driver.stage()
        for name in r.SERVICES:
            self.driver.release(name)
        record, _ = self.cloud.get_object(r.ACTIVE)
        self.cloud.services[r.SERVICES[0]]["customAudiences"] = [record["runner_audience"]["value"]]
        with self.assertRaises(r.Refused):
            self.driver.commit()
        self.assertNotEqual(self.cloud.get_object(r.ACTIVE)[0]["state"], "committed")

    def test_candidates_use_distinct_generated_tags(self):
        count = [0]
        def unique_hex(size):
            count[0] += 1
            return f"{count[0]:0{size * 2}x}"
        with patch.object(r.secrets, "token_hex", side_effect=unique_hex):
            self.driver.stage()
        tags = [self.driver.record["services"][name]["candidate"]["tag"] for name in r.SERVICES]
        self.assertEqual(len(set(tags)), len(r.SERVICES))

    def test_promotion_requires_immediate_readback_before_live_smoke(self):
        self.driver.stage()
        patch_service = self.cloud.patch
        def lose_promotion(name, fields, etag):
            service = self.cloud.services[name]
            previous_traffic = copy.deepcopy(service["traffic"])
            previous_statuses = copy.deepcopy(service["trafficStatuses"])
            result = patch_service(name, fields, etag)
            if name == r.SERVICES[0] and fields.get("traffic") == [r.revision_target(name + "-new")]:
                service["traffic"], service["trafficStatuses"] = previous_traffic, previous_statuses
            return result
        self.cloud.patch = lose_promotion
        with self.assertRaises(r.Refused):
            self.driver.release(r.SERVICES[0])
        self.assertNotIn("try-live-smoke.sh", [entry[0] for entry in self.helpers])
        self.assertEqual(self.cloud.get_object(r.ACTIVE)[0]["services"][r.SERVICES[0]]["status"], "proven")

    def test_terminal_state_accepts_only_documented_generations(self):
        proof = self.cloud.services[r.PROOF]
        cases = [
            ({"generation": "2", "observedGeneration": "2"}, True),
            ({"generation": "2", "observedGeneration": "1",
              "terminalCondition": {"state": "CONDITION_FAILED"}}, True),
            ({"generation": "2", "observedGeneration": "1",
              "terminalCondition": {"state": "CONDITION_SUCCEEDED"}}, False),
            ({"generation": "2", "observedGeneration": "3",
              "terminalCondition": {"state": "CONDITION_FAILED"}}, False),
            ({"generation": "2", "observedGeneration": "",
              "terminalCondition": {"state": "CONDITION_FAILED"}}, False),
            ({"generation": "x", "observedGeneration": "x"}, False),
            ({"generation": "2", "observedGeneration": "2", "reconciling": True}, False),
        ]
        for fields, expected in cases:
            with self.subTest(fields=fields):
                service = copy.deepcopy(proof)
                service.update(fields)
                self.assertEqual(r.terminal_state(service), expected)
        failed = copy.deepcopy(proof)
        failed.update(generation="2", observedGeneration="1", terminalCondition={"state": "CONDITION_FAILED"})
        waiting = copy.deepcopy(failed)
        waiting["reconciling"] = True
        cloud = r.Cloud()
        observations = [waiting, failed]
        cloud.service = lambda name: observations.pop(0) if len(observations) > 1 else observations[0]
        with patch.object(r.time, "sleep"), patch.object(r.time, "monotonic", side_effect=(0, 0, 0, 61)):
            try:
                terminal = cloud.terminal(r.PROOF)
            except r.CloudError as error:
                self.fail(f"failed terminal state was not returned: {error}")
            self.assertEqual(terminal, failed)
        cloud.service = lambda name: waiting
        with patch.object(r.time, "sleep"), patch.object(r.time, "monotonic", side_effect=(0, 0, 61)):
            with self.assertRaisesRegex(r.CloudError, "did not reach a terminal state"):
                cloud.terminal(r.PROOF)

    def test_failed_state_writes_are_limited_to_proof_restore_before_any_read(self):
        def unexpected_read(name):
            self.fail("invalid failed-state write attempted a cloud read")
        self.cloud.settle = unexpected_read
        self.cloud.terminal = unexpected_read
        for name, step in ((r.SERVICES[0], "rollback-proof-template"),
                           (r.PROOF, "promote"), ("unknown", "rollback-proof-traffic")):
            with self.subTest(name=name, step=step):
                with self.assertRaises(r.Refused):
                    self.driver.patch(name, {"traffic": []}, step, {}, accept_failed=True)

    def fail_proof_stage(self, lag=False):
        initial = copy.deepcopy(self.cloud.services[r.PROOF])
        patch_service = self.cloud.patch
        def fail_new_proof(name, fields, etag):
            before = self.cloud.services[name]["generation"]
            result = patch_service(name, fields, etag)
            if name == r.PROOF and "template" in fields:
                service = self.cloud.services[name]
                if fields["template"] != initial["template"]:
                    service["latestReadyRevision"] = initial["latestReadyRevision"]
                    service["traffic"] = copy.deepcopy(initial["traffic"])
                    service["trafficStatuses"] = copy.deepcopy(initial["trafficStatuses"])
                    service["terminalCondition"] = {"state": "CONDITION_FAILED"}
                    if lag:
                        service["observedGeneration"] = before
                else:
                    service["terminalCondition"] = {"state": "CONDITION_SUCCEEDED"}
            return result
        self.cloud.patch = fail_new_proof
        with self.assertRaises(r.Refused):
            self.driver.stage()
        self.cloud.patch = patch_service
        return initial

    def test_failed_reconciliation_with_lagging_observed_generation_restores_proof(self):
        initial = self.fail_proof_stage(lag=True)
        service = self.cloud.services[r.PROOF]
        self.assertLess(int(service["observedGeneration"]), int(service["generation"]))
        patch_service = self.cloud.patch
        def successful_restore(name, fields, etag):
            result = patch_service(name, fields, etag)
            if name == r.PROOF and fields.get("template") == initial["template"]:
                self.cloud.services[name]["terminalCondition"] = {"state": "CONDITION_SUCCEEDED"}
            return result
        self.cloud.patch = successful_restore
        result = r.Rollout(self.cloud, self.env, self.root).recover()
        self.assertFalse(result["unverifiable"], result)
        self.assertTrue(any(call[0] == "patch" and call[1] == r.PROOF and
                            call[2].get("template") == initial["template"] for call in self.cloud.calls))
        self.assertEqual(r.template_of(service), r.template_of(initial))
        self.assertTrue(r.ready(service))
        self.assert_clean(self.cloud, False)
        self.assertEqual(r.Rollout(self.cloud, self.env, self.root).classify()[0], "zero-downtime")

    def test_legacy_null_default_proof_traffic_restores_failed_proof(self):
        initial = self.fail_proof_stage(lag=True)
        record, generation = self.cloud.objects[r.ACTIVE]
        record["proof"]["previous"]["traffic"] = None
        self.cloud.objects[r.ACTIVE] = (record, generation)
        self.cloud.services[r.PROOF].pop("traffic")
        patch_service = self.cloud.patch
        def successful_restore(name, fields, etag):
            result = patch_service(name, fields, etag)
            if name == r.PROOF and fields.get("template") == initial["template"]:
                self.cloud.services[name]["terminalCondition"] = {"state": "CONDITION_SUCCEEDED"}
            return result
        self.cloud.patch = successful_restore
        result = r.Rollout(self.cloud, self.env, self.root).recover()
        self.assertFalse(result["unverifiable"], result)
        self.assertTrue(r.ready(self.cloud.services[r.PROOF]))
        self.assert_clean(self.cloud, False)

    def test_failed_proof_observed_generation_change_after_intent_is_refused(self):
        self.fail_proof_stage(lag=True)
        self.cloud.calls.clear()
        put = self.cloud.put_object
        changed = [False]
        def change_observed_generation(name, value, generation):
            result = put(name, value, generation)
            events = value.get("events", []) if name == r.ACTIVE else []
            event = events[-1] if events else {}
            if event.get("step") == "rollback-proof-template" and event.get("status") == "intent":
                self.cloud.services[r.PROOF]["observedGeneration"] = "0"
                changed[0] = True
            return result
        self.cloud.put_object = change_observed_generation
        result = r.Rollout(self.cloud, self.env, self.root).recover()
        self.assertTrue(changed[0])
        self.assertTrue(result["unverifiable"], result)
        self.assertFalse(any(call[0] == "patch" and call[1] == r.PROOF for call in self.cloud.calls))

    def test_failed_fallback_capture_installs_no_partial_candidates(self):
        guides = self.cloud.services["iyi-guides"]
        guides["traffic"] = [r.revision_target("iyi-guides-new")]
        guides["trafficStatuses"] = [{"revision": "iyi-guides-new", "percent": 100}]
        settle = self.cloud.settle
        failed = [False]
        def fail_guides_once(name):
            if name == "iyi-guides" and not failed[0]:
                failed[0] = True
                raise r.CloudError("transient capture failure")
            return settle(name)
        self.cloud.settle = fail_guides_once
        result = r.Rollout(self.cloud, self.env, self.root).recover()
        self.assertTrue(result["unverifiable"], result)
        record = self.cloud.get_object(r.ACTIVE)[0]
        self.assertFalse(record["post_apply_captured"])
        self.assertTrue(all(record["services"][name]["candidate"] is None for name in r.SERVICES))
        self.cloud.settle = settle
        self.cloud.services[r.SERVICES[0]]["latestCreatedRevision"] = r.SERVICES[0] + "-newer"
        recovered, result = recover_in_fresh_process(self.cloud, self.root)
        self.assertFalse(result["unverifiable"], result)
        self.assert_clean(recovered, False)

    def test_dependency_change_after_promotion_intent_blocks_promotion(self):
        initial = copy.deepcopy(self.cloud)
        for target in ("iyi-try", r.SERVICES[0]):
            with self.subTest(target=target):
                cloud = copy.deepcopy(initial)
                driver = r.Rollout(cloud, self.env, self.root)
                driver.run_helper = self.helper
                driver.stage()
                if target == "iyi-try":
                    driver.release(r.SERVICES[0])
                cloud.calls.clear()
                put = cloud.put_object
                changed = [False]
                def change_dependency(name, value, generation):
                    result = put(name, value, generation)
                    events = value.get("events", []) if name == r.ACTIVE else []
                    event = events[-1] if events else {}
                    if (not changed[0] and event.get("step") == "promote" and
                            event.get("service") == target and event.get("status") == "intent"):
                        dependency = r.SERVICES[0] if target == "iyi-try" else "iyi-guides"
                        revision = dependency + "-old" if target == "iyi-try" else "foreign"
                        cloud.services[dependency]["traffic"] = [r.revision_target(revision)]
                        cloud.services[dependency]["trafficStatuses"] = [{"revision": revision, "percent": 100}]
                        changed[0] = True
                    return result
                cloud.put_object = change_dependency
                with self.assertRaises(r.Refused):
                    driver.release(target)
                self.assertTrue(changed[0])
                self.assertEqual(r.serving(cloud.services[target]), target + "-old")
                self.assertFalse(any(call[0] == "patch" and call[1] == target and
                                     call[2].get("traffic") == [r.revision_target(target + "-new")]
                                     for call in cloud.calls))

    def test_commit_final_snapshot_requires_exact_serving_revisions(self):
        self.driver.stage()
        for name in r.SERVICES:
            self.driver.release(name)
        iam = self.cloud.iam
        count = [0]
        def change_on_final_policy(name):
            result = iam(name)
            if name == "iyi-guides":
                count[0] += 1
                if count[0] == 2:
                    service = self.cloud.services[name]
                    service["traffic"] = [r.revision_target(name + "-old")]
                    service["trafficStatuses"] = [{"revision": name + "-old", "percent": 100}]
            return result
        self.cloud.iam = change_on_final_policy
        with self.assertRaises(r.Refused):
            self.driver.commit()
        self.assertEqual(count[0], 2)
        self.assertNotEqual(self.cloud.get_object(r.ACTIVE)[0]["state"], "committed")
        self.assertEqual(self.cloud.get_object(r.CURRENT)[0]["kind"], "adopted")

    def test_commit_final_snapshot_rejects_late_runner_audience(self):
        self.driver.stage()
        for name in r.SERVICES:
            self.driver.release(name)
        iam = self.cloud.iam
        count = [0]
        def add_late_audience(name):
            result = iam(name)
            if name == r.SERVICES[0]:
                count[0] += 1
                if count[0] == 2:
                    self.cloud.services[name]["customAudiences"] = ["https://foreign.example"]
            return result
        self.cloud.iam = add_late_audience
        with self.assertRaises(r.Refused):
            self.driver.commit()
        self.assertEqual(count[0], 2)
        self.assertNotEqual(self.cloud.get_object(r.ACTIVE)[0]["state"], "committed")
        self.assertEqual(self.cloud.get_object(r.CURRENT)[0]["kind"], "adopted")

    def test_proof_restore_rechecks_privacy_before_each_write(self):
        initial = copy.deepcopy(self.cloud)
        for change in ("policy-during-guides-rollback", "invoker-after-intent"):
            with self.subTest(change=change):
                self.cloud = copy.deepcopy(initial)
                self.driver = r.Rollout(self.cloud, self.env, self.root)
                self.driver.run_helper = self.helper
                self.fail_proof_stage()
                guides = self.cloud.services["iyi-guides"]
                guides["traffic"] = [r.revision_target("iyi-guides-new")]
                guides["trafficStatuses"] = [{"revision": "iyi-guides-new", "percent": 100}]
                self.cloud.calls.clear()
                triggered = [False]
                if change == "policy-during-guides-rollback":
                    patch_service = self.cloud.patch
                    def change_policy(name, fields, etag):
                        result = patch_service(name, fields, etag)
                        if name == "iyi-guides" and fields.get("traffic") == [r.revision_target(name + "-old")]:
                            self.cloud.policies[r.PROOF] = base.policy("allUsers")
                            triggered[0] = True
                        return result
                    self.cloud.patch = change_policy
                else:
                    put = self.cloud.put_object
                    def disable_invoker(name, value, generation):
                        result = put(name, value, generation)
                        events = value.get("events", []) if name == r.ACTIVE else []
                        event = events[-1] if events else {}
                        if event.get("step") == "rollback-proof-template" and event.get("status") == "intent":
                            self.cloud.services[r.PROOF]["invokerIamDisabled"] = True
                            triggered[0] = True
                        return result
                    self.cloud.put_object = disable_invoker
                result = r.Rollout(self.cloud, self.env, self.root).recover()
                self.assertTrue(triggered[0])
                self.assertTrue(result["unverifiable"], result)
                if change == "policy-during-guides-rollback":
                    events = self.cloud.get_object(r.ACTIVE)[0]["events"]
                    self.assertFalse(any(event.get("step") == "rollback-proof-template" for event in events))
                self.assertFalse(any(call[0] == "patch" and call[1] == r.PROOF for call in self.cloud.calls))

    def test_staged_retry_revalidates_skipped_services_and_requested_images(self):
        runner = self.cloud.services[r.SERVICES[0]]
        runner["template"] = base.template("1")
        runner["latestCreatedRevision"] = r.SERVICES[0] + "-old"
        self.images[r.SERVICES[0]] = r.image_of(runner["template"])
        self.driver.env["TF_VAR_service_images"] = json.dumps(self.images)
        self.driver.stage()
        self.cloud.calls.clear()
        runner["customAudiences"] = ["https://foreign.example"]
        with self.assertRaises(r.Refused):
            self.driver.stage()
        runner["customAudiences"] = []
        self.driver.stage()
        for name in (r.SERVICES[0], "iyi-guides"):
            with self.subTest(image=name):
                changed = dict(self.images)
                changed[name] = base.template("f")["containers"][0]["image"]
                self.driver.env["TF_VAR_service_images"] = json.dumps(changed)
                with self.assertRaises(r.Refused):
                    self.driver.stage()
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_cancellation_signal_stops_and_reaps_helper_group(self):
        scripts = self.root / "scripts"
        scripts.mkdir()
        (scripts / "wait.sh").write_text(
            "exec >/dev/null 2>&1\n"
            "( : > started; while [ ! -e release ]; do sleep 0.05; done; echo escaped > escaped ) &\nwait\n")
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, "during-popen"):
            with self.subTest(signal=sig):
                for name in ("started", "release", "escaped"):
                    (self.root / name).unlink(missing_ok=True)
                mode = "--helper-signal-during-popen" if sig == "during-popen" else "--helper-signal"
                child = subprocess.Popen([sys.executable, __file__, mode, str(self.root)],
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                         start_new_session=True)
                try:
                    deadline = time.monotonic() + 10
                    while not (self.root / "started").exists() and time.monotonic() < deadline:
                        if child.poll() is not None:
                            break
                        time.sleep(0.01)
                    self.assertTrue((self.root / "started").exists(), "helper did not start")
                    if sig != "during-popen":
                        os.killpg(child.pid, sig)
                    _, stderr = child.communicate(timeout=15)
                    (self.root / "release").touch()
                    time.sleep(0.5)
                    self.assertEqual(child.returncode, 1, stderr)
                    self.assertIn("cancelled", stderr)
                    self.assertFalse((self.root / "escaped").exists())
                finally:
                    (self.root / "release").touch()
                    if child.poll() is None:
                        os.killpg(child.pid, signal.SIGKILL)
                        child.communicate(timeout=5)

    def test_cancellation_wins_over_a_simultaneous_helper_timeout(self):
        class Process:
            pid = 12345
            returncode = None
            def wait(self, timeout=None):
                if timeout is not None:
                    os.kill(os.getpid(), signal.SIGTERM)
                    raise subprocess.TimeoutExpired("wait.sh", timeout)
                self.returncode = -signal.SIGKILL
                return self.returncode
        process = Process()
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        with patch.object(r.subprocess, "Popen", return_value=process), patch.object(r.os, "killpg") as kill:
            with self.assertRaises(r.Cancelled):
                self.driver.__class__.run_helper(self.driver, "wait.sh", [], {}, 0.1)
        self.assertTrue(kill.called)
        self.assertIsNotNone(process.returncode)
        self.assertEqual({sig: signal.getsignal(sig) for sig in previous}, previous)

    def test_proof_restore_final_snapshot_revalidates_saved_fields(self):
        self.driver.stage()
        proof = self.cloud.services[r.PROOF]
        staged_traffic = copy.deepcopy(proof["traffic"])
        staged_statuses = copy.deepcopy(proof["trafficStatuses"])
        proof["terminalCondition"] = {"state": "CONDITION_FAILED"}
        put = self.cloud.put_object
        settle = self.cloud.settle
        patch_service = self.cloud.patch
        tamper = [False]
        def mark_last_restore(name, value, generation):
            result = put(name, value, generation)
            events = value.get("events", []) if name == r.ACTIVE else []
            event = events[-1] if events else {}
            if event.get("step") == "rollback-proof-traffic" and event.get("status") == "done":
                tamper[0] = True
            return result
        def change_after_restore(name):
            if name == r.PROOF and tamper[0]:
                proof["traffic"] = copy.deepcopy(staged_traffic)
                proof["trafficStatuses"] = copy.deepcopy(staged_statuses)
                tamper[0] = False
            return settle(name)
        def mark_ready(name, fields, etag):
            result = patch_service(name, fields, etag)
            if name == r.PROOF and "template" in fields:
                proof["terminalCondition"] = {"state": "CONDITION_SUCCEEDED"}
            return result
        self.cloud.patch = mark_ready
        self.cloud.put_object = mark_last_restore
        self.cloud.settle = change_after_restore
        result = r.Rollout(self.cloud, self.env, self.root).recover()
        self.assertTrue(result["unverifiable"], result)
        self.assertEqual(self.cloud.get_object(r.ACTIVE)[0]["state"], "rollback-incomplete")
        self.assertEqual(proof["traffic"], staged_traffic)
        self.assertTrue(r.ready(proof))

    def test_interrupted_proof_restore_resumes_traffic_before_completion(self):
        initial = copy.deepcopy(self.cloud.services[r.PROOF])
        self.driver.stage()
        proof = self.cloud.services[r.PROOF]
        staged_traffic = copy.deepcopy(proof["traffic"])
        proof["terminalCondition"] = {"state": "CONDITION_FAILED"}
        patch_service = self.cloud.patch
        def interrupt_restoration(name, fields, etag):
            result = patch_service(name, fields, etag)
            if name == r.PROOF and fields.get("template") == initial["template"]:
                proof["terminalCondition"] = {"state": "CONDITION_SUCCEEDED"}
                raise Crash()
            return result
        self.cloud.patch = interrupt_restoration
        with self.assertRaises(Crash):
            r.Rollout(self.cloud, self.env, self.root).recover()
        self.cloud.patch = patch_service
        self.assertTrue(r.ready(proof))
        self.assertEqual(proof["traffic"], staged_traffic)
        self.assertNotEqual(staged_traffic, initial["traffic"])
        result = r.Rollout(self.cloud, self.env, self.root).recover()
        self.assertFalse(result["unverifiable"], result)
        self.assertEqual(r.template_of(proof), r.template_of(initial))
        self.assertEqual(proof["traffic"], initial["traffic"])
        self.assertTrue(r.ready(proof))
        self.assert_clean(self.cloud, False)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--recover":
        run_recovery_child()
    elif len(sys.argv) > 1 and sys.argv[1] == "--terminate":
        run_terminated_child()
    elif len(sys.argv) > 1 and sys.argv[1] in ("--helper-signal", "--helper-signal-during-popen"):
        root = Path(sys.argv[2])
        driver = r.Rollout(base.FakeCloud(), environment(), root)
        if sys.argv[1] == "--helper-signal-during-popen":
            popen = r.subprocess.Popen
            def cancel_during_popen(*args, **kwargs):
                process = popen(*args, **kwargs)
                deadline = time.monotonic() + 10
                while not (root / "started").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                if not (root / "started").exists():
                    raise RuntimeError("helper did not start during Popen")
                os.kill(os.getpid(), signal.SIGTERM)
                return process
            r.subprocess.Popen = cancel_during_popen
        try:
            driver.run_helper("wait.sh", [], {}, 30)
        except r.Refused as error:
            print(error, file=sys.stderr)
            sys.exit(1)
    else:
        unittest.main(verbosity=2)
