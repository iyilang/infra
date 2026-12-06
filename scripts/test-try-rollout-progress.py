#!/usr/bin/env python3
"""Exercise staged releases and crash recovery against a stateful fake Cloud Run."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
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
    body = "<html>try</html>"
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
                history = cloud.get_object("try-release/history/123-1.json")[0]
                committed = bool((state and state.get("state") == "committed") or
                                 (history and history.get("outcome") == "committed"))
                recovered, result = recover_in_fresh_process(cloud, self.root)
                self.assertFalse(result["unverifiable"], result)
                self.assert_clean(recovered, committed)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--recover":
        run_recovery_child()
    elif len(sys.argv) > 1 and sys.argv[1] == "--terminate":
        run_terminated_child()
    else:
        unittest.main(verbosity=2)
