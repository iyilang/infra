#!/usr/bin/env python3
"""Exercise release safety with handwritten records and an in-memory cloud."""
import contextlib
import copy
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("rollout", Path(__file__).with_name("try-rollout.py"))
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


def template(char):
    return {"containers": [{"image": "us-central1-docker.pkg.dev/iyi-lang/repo/image@sha256:" + char * 64}]}


def service(name, char):
    rev = name + "-old"
    return {"name": name, "etag": "e1", "generation": "1", "observedGeneration": "1",
            "reconciling": False, "uri": "https://service.a.run.app", "invokerIamDisabled": False,
            "latestCreatedRevision": rev, "latestReadyRevision": rev, "template": template(char),
            "traffic": [r.latest_target()], "trafficStatuses": [{"revision": rev, "percent": 100}],
            "customAudiences": []}


def policy(member):
    return {"bindings": [{"role": "roles/run.invoker", "members": [member]}]}


def handwritten_record(tx="123-1", sha="a" * 40, state="planned"):
    services = {}
    for i, name in enumerate(r.SERVICES):
        previous = {"revision": name + "-old", "image": template(str(i + 1))["containers"][0]["image"],
                    "template": template(str(i + 1))}
        services[name] = {"previous": previous,
                          "observed": {"latest_created": name + "-old", "serving": name + "-old",
                                       "moved_by_apply": False},
                          "candidate": None, "incidental": [], "status": "none", "rollback": {"status": "none"}}
    return {"schema": r.SCHEMA, "tx": tx, "sha": sha, "state": state, "services": services,
            "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
            "policies": {r.SERVICES[0]: policy(r.TRY_MEMBER), r.PROOF: policy(r.DEPLOYER_MEMBER),
                         r.FRONTS[0]: policy("allUsers"), r.FRONTS[1]: policy("allUsers")},
            "runner_audience": None, "post_apply_captured": True,
            "proof": {"revision": r.PROOF + "-old", "image": template("8")["containers"][0]["image"],
                      "status": "none", "previous": {"template": template("8"), "traffic": [r.latest_target()]}},
            "events": [], "writer": {"tx": tx, "seq": 0, "operation": "original"}, "current_after": None}


class FakeCloud:
    def __init__(self):
        self.objects = {}
        self.next_generation = 1
        self.services = {name: service(name, str(i + 1)) for i, name in enumerate(r.SERVICES)}
        self.services[r.PROOF] = service(r.PROOF, "8")
        self.policies = {r.SERVICES[0]: policy(r.TRY_MEMBER), r.PROOF: policy(r.DEPLOYER_MEMBER),
                         r.FRONTS[0]: policy("allUsers"), r.FRONTS[1]: policy("allUsers")}
        self.calls = []
        self.lost_next = False
        self.foreign_after_lost = False
        self.force_412 = False
        self.fail_read = set()
        self.fail_patch = False
        self.lost_patch = False
        self.verify_intents = True

    def get_object(self, name):
        if name in self.fail_read:
            raise r.CloudError("unavailable")
        value = self.objects.get(name)
        return (copy.deepcopy(value[0]), value[1]) if value else (None, 0)

    def list_objects(self, prefix):
        return sorted(name for name in self.objects if name.startswith(prefix))

    def put_object(self, name, value, generation):
        current = self.objects.get(name)
        if self.force_412:
            self.force_412 = False
            self.objects[name] = (copy.deepcopy(value), self.next_generation)
            self.next_generation += 1
            raise r.CloudError("precondition", 412)
        if (current[1] if current else 0) != generation:
            raise r.CloudError("precondition", 412)
        self.calls.append(("put", name))
        written = copy.deepcopy(value)
        if self.foreign_after_lost:
            written["writer"]["operation"] = "someone-else"
        gen = self.next_generation
        self.next_generation += 1
        self.objects[name] = (written, gen)
        if self.lost_next:
            self.lost_next = False
            raise r.CloudError("lost response")
        return gen

    def delete_object(self, name, generation):
        current = self.objects.get(name)
        if current and current[1] != generation:
            raise r.CloudError("precondition", 412)
        self.calls.append(("delete", name))
        self.objects.pop(name, None)

    def service(self, name):
        return copy.deepcopy(self.services.get(name))

    def iam(self, name):
        return copy.deepcopy(self.policies[name])

    def settle(self, name):
        result = self.service(name)
        if not result or not r.settled(result):
            raise r.CloudError("not settled")
        return result

    def terminal(self, name):
        result = self.service(name)
        if not result or not r.terminal_state(result):
            raise r.CloudError("not terminal")
        return result

    def patch(self, name, fields, etag):
        service = self.services[name]
        # The measured API accepts stale etags; it is not a CAS primitive.
        if self.verify_intents:
            active, _ = self.get_object(r.ACTIVE)
            events = active.get("events", []) if active else []
            intents = [event for event in events if event.get("status") == "intent" and
                       event.get("service") == name and event.get("fields") == fields and event.get("etag_before") == etag]
            for key in self.list_objects(r.UNPIN_PREFIX):
                obj, _ = self.get_object(key)
                intents += [step for step in obj.get("steps", []) if step.get("status") == "intent" and
                            step.get("service") == name and step.get("fields") == fields and step.get("etag_before") == etag]
            if not intents:
                raise AssertionError("Cloud Run mutation lacked a saved intent with the observed etag")
        self.calls.append(("patch", name, copy.deepcopy(fields)))
        if self.fail_patch:
            raise r.CloudError("patch failed")
        generation = str(int(service["generation"]) + 1)
        service.update(generation=generation, observedGeneration=generation, etag="e" + generation)
        if "template" in fields:
            service["template"] = copy.deepcopy(fields["template"])
            service["latestCreatedRevision"] = name + "-revision-" + generation
            service["latestReadyRevision"] = service["latestCreatedRevision"]
            if service.get("traffic") in (None, [r.latest_target()]):
                service["trafficStatuses"] = [{"revision": service["latestCreatedRevision"], "percent": 100}]
        if "traffic" in fields:
            service["traffic"] = copy.deepcopy(fields["traffic"])
            statuses = []
            for target in fields["traffic"]:
                revision = service["latestReadyRevision"] if target["type"] == r.LATEST_TYPE else target["revision"]
                entry = {"revision": revision, "percent": target.get("percent", 0)}
                if target.get("tag"):
                    entry["tag"] = target["tag"]
                    entry["uri"] = "https://" + target["tag"] + "---" + name + "-hash-uc.a.run.app"
                statuses.append(entry)
                if target.get("percent", 0) == 100:
                    service["latestReadyRevision"] = revision
            service["trafficStatuses"] = statuses
        if "customAudiences" in fields:
            service["customAudiences"] = copy.deepcopy(fields["customAudiences"])
        if self.lost_patch:
            self.lost_patch = False
            raise r.CloudError("patch response lost")
        return "operation"

    def wait_operation(self, operation):
        pass


class RolloutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "deploy").mkdir()
        self.flag(True)
        self.cloud = FakeCloud()
        self.env = {"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "a" * 40,
                    "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
                    "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang", "IYI_TRY_PUBLIC": "true",
                    "TF_VAR_try_accounts_ready": "true"}
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)
        self.driver = r.Rollout(self.cloud, self.env, self.root)

    def flag(self, enabled):
        (self.root / "deploy/try-release.json").write_text(json.dumps({"zero_downtime": enabled}))

    def reload(self):
        self.driver = r.Rollout(self.cloud, self.env, self.root)
        return self.driver

    def store_record(self, record):
        self.cloud.put_object(r.ACTIVE, record, 0)
        self.cloud.calls.clear()

    def close_fronts(self):
        for name in r.FRONTS:
            self.cloud.policies[name] = {"bindings": []}

    def promoted_record(self, tx="123-1"):
        record = handwritten_record(tx=tx, state="releasing")
        for i, name in enumerate(r.SERVICES):
            candidate = {"revision": name + "-new", "image": template("abcdef"[i])["containers"][0]["image"],
                         "template": template("abcdef"[i]), "tag": None, "tag_uri": None}
            record["services"][name]["candidate"] = candidate
            target = self.cloud.services[name]
            target["latestCreatedRevision"] = target["latestReadyRevision"] = candidate["revision"]
            target["traffic"] = [r.revision_target(candidate["revision"])]
            target["trafficStatuses"] = [{"revision": candidate["revision"], "percent": 100}]
        return record

    def test_flag_false_forces_closed(self):
        self.flag(False)
        self.assertEqual(self.reload().classify(), ("closed", True))

    def test_gate_false_forces_closed(self):
        self.env["IYI_TRY_PUBLIC"] = "false"
        self.assertEqual(self.reload().classify(), ("closed", True))

    def test_closed_front_cannot_enable_zero_downtime(self):
        self.cloud.policies[r.FRONTS[0]] = {"bindings": []}
        self.assertEqual(self.driver.classify()[0], "closed")

    def test_authenticated_users_cannot_enable_zero_downtime(self):
        self.cloud.policies[r.FRONTS[0]] = policy("allAuthenticatedUsers")
        self.assertEqual(self.driver.classify()[0], "closed")

    def test_conditional_binding_cannot_enable_zero_downtime(self):
        self.cloud.policies[r.FRONTS[0]]["bindings"][0]["condition"] = {"expression": "true"}
        self.assertEqual(self.driver.classify()[0], "closed")

    def test_foreign_tag_cannot_enable_zero_downtime(self):
        self.cloud.services[r.FRONTS[0]]["trafficStatuses"].append({"revision": "foreign", "percent": 0, "tag": "outside"})
        self.assertEqual(self.driver.classify()[0], "closed")

    def test_extra_runner_member_cannot_enable_zero_downtime(self):
        self.cloud.policies[r.SERVICES[0]]["bindings"][0]["members"].append("allUsers")
        self.assertEqual(self.driver.classify()[0], "closed")

    def test_never_ready_runner_cannot_enable_zero_downtime(self):
        self.cloud.services[r.SERVICES[0]]["latestReadyRevision"] = ""
        self.assertEqual(self.driver.classify()[0], "closed")

    def test_missing_or_public_proof_cannot_enable_zero_downtime(self):
        self.cloud.policies[r.PROOF] = policy("allUsers")
        self.assertEqual(self.driver.classify()[0], "closed")
        del self.cloud.services[r.PROOF]
        self.assertEqual(self.driver.classify()[0], "closed")

    def test_valid_state_enables_zero_downtime(self):
        self.assertEqual(self.driver.classify(), ("zero-downtime", False))

    def test_invalid_flag_refuses_before_any_cloud_write(self):
        for invalid in ('{}', '{"zero_downtime":true,"other":1}', '{"zero_downtime":"false"}',
                        '{"zero_downtime":false,"zero_downtime":true}', 'null', '{'):
            (self.root / "deploy/try-release.json").write_text(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(r.Refused):
                self.reload()
            self.assertEqual(self.cloud.calls, [])

    def test_adoption_writes_current_before_pinning(self):
        self.driver.begin()
        current, _ = self.cloud.get_object(r.CURRENT)
        self.assertEqual(current["schema"], r.CURRENT_SCHEMA)
        self.assertEqual(current["kind"], "adopted")
        self.assertEqual(current["services"][r.FRONTS[0]]["revision"], r.FRONTS[0] + "-old")
        puts = [i for i, call in enumerate(self.cloud.calls) if call == ("put", r.CURRENT)]
        patches = [i for i, call in enumerate(self.cloud.calls) if call[0] == "patch"]
        self.assertTrue(patches)
        self.assertLess(puts[0], patches[0])
        for name in r.SERVICES:
            self.assertEqual(self.cloud.services[name]["traffic"], [r.revision_target(name + "-old")])

    def test_adoption_survives_apply_then_recovery(self):
        self.driver.begin()
        service = self.cloud.services[r.FRONTS[0]]
        service["latestCreatedRevision"] = r.FRONTS[0] + "-new"
        service["template"] = template("f")
        self.assertEqual(self.reload().recover()["reason"], "rollback completed")
        previous = self.cloud.get_object(r.CURRENT)[0]["services"][r.FRONTS[0]]
        self.assertEqual(self.reload().snapshot(r.FRONTS[0], service, {"services": {r.FRONTS[0]: previous}}), previous)

    def test_reconcile_propagates_quarantine_verdict(self):
        self.close_fronts()
        name = r.UNPIN_PREFIX + "99-1.json"
        self.cloud.put_object(name, {"schema": "iyi-try-unpin/v1", "tx": "99-1", "steps": [
            {"service": r.FRONTS[0], "fields": {"traffic": [r.latest_target()]}, "etag_before": "e1", "status": "intent"}]}, 0)
        self.cloud.services[r.FRONTS[0]]["traffic"] = [r.revision_target(r.FRONTS[0] + "-old")]
        self.assertTrue(self.driver.reconcile()["quarantine"])

    def test_incomplete_unpin_is_retained_until_converged(self):
        self.close_fronts()
        name = r.UNPIN_PREFIX + "99-1.json"
        self.cloud.put_object(name, {"schema": "iyi-try-unpin/v1", "tx": "99-1", "steps": [
            {"service": r.FRONTS[0], "fields": {"traffic": [r.latest_target()]}, "etag_before": "e1", "status": "intent"}]}, 0)
        self.cloud.services[r.FRONTS[0]]["traffic"] = [r.revision_target(r.FRONTS[0] + "-old")]
        self.assertTrue(self.driver.reconcile()["quarantine"])
        self.driver.unpin()
        self.assertIsNone(self.cloud.get_object(name)[0])
        self.assertEqual(self.cloud.services[r.FRONTS[0]]["traffic"], [r.latest_target()])

    def test_unpin_refuses_open_front_without_writes(self):
        self.store_record(handwritten_record())
        with self.assertRaises(r.Refused):
            self.driver.unpin()
        self.assertEqual(self.cloud.calls, [])

    def test_unpin_archives_active_after_closure(self):
        self.close_fronts()
        self.store_record(handwritten_record())
        self.driver.unpin()
        self.assertIsNone(self.cloud.get_object(r.ACTIVE)[0])
        self.assertEqual(self.cloud.get_object("try-release/history/123-1.json")[0]["outcome"], "superseded")

    def test_unpin_patch_requires_saved_intent(self):
        self.close_fronts()
        self.cloud.services[r.FRONTS[0]]["traffic"] = [r.revision_target(r.FRONTS[0] + "-old")]
        self.driver.unpin()
        self.assertTrue(any(call[0] == "patch" for call in self.cloud.calls))
        self.assertFalse(self.cloud.list_objects(r.UNPIN_PREFIX))

    def test_rollback_is_reverse_service_order(self):
        self.store_record(self.promoted_record())
        self.assertEqual(self.driver.recover()["reason"], "rollback completed")
        patches = [call[1] for call in self.cloud.calls if call[0] == "patch"]
        self.assertEqual(patches, list(reversed(r.SERVICES)))

    def test_committed_record_is_never_rolled_back(self):
        record = self.promoted_record()
        record["state"] = "committed"
        record["current_after"] = {"schema": r.CURRENT_SCHEMA, "kind": "committed", "tx": record["tx"], "sha": record["sha"],
                                   "services": {name: copy.deepcopy(record["services"][name]["candidate"])
                                                for name in r.SERVICES}}
        self.store_record(record)
        self.assertEqual(self.driver.recover()["reason"], "committed bookkeeping completed")
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_unknown_third_revision_forbids_patches_and_quarantine(self):
        record = self.promoted_record()
        self.cloud.services[r.FRONTS[1]]["trafficStatuses"] = [{"revision": "other-revision", "percent": 100}]
        self.store_record(record)
        result = self.driver.recover()
        self.assertTrue(result["unverifiable"])
        self.assertFalse(result["quarantine"])
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_recover_refuses_another_transaction(self):
        self.store_record(self.promoted_record(tx="99-1"))
        with self.assertRaises(r.Refused):
            self.driver.recover()
        self.assertEqual(self.cloud.calls, [])

    def test_reconcile_can_recover_another_transaction(self):
        self.store_record(self.promoted_record(tx="99-1"))
        self.assertEqual(self.driver.reconcile()["reason"], "rollback completed")
        self.assertIsNone(self.cloud.get_object(r.ACTIVE)[0])

    def test_lost_response_requires_matching_writer(self):
        self.store_record(handwritten_record())
        self.driver.load_active()
        self.cloud.lost_next = True
        self.cloud.foreign_after_lost = True
        with self.assertRaises(r.Contention):
            self.driver.save()

    def test_matching_lost_response_is_accepted(self):
        self.store_record(handwritten_record())
        self.driver.load_active()
        self.cloud.lost_next = True
        self.driver.save()
        self.assertEqual(self.driver.generation, self.cloud.get_object(r.ACTIVE)[1])

    def test_412_is_never_success_even_if_writer_matches(self):
        self.store_record(handwritten_record())
        self.driver.load_active()
        self.cloud.force_412 = True
        with self.assertRaises(r.CloudError) as caught:
            self.driver.save()
        self.assertEqual(caught.exception.status, 412)

    def test_flag_false_without_record_requests_quarantine(self):
        self.flag(False)
        self.assertTrue(self.reload().recover()["quarantine"])

    def test_enabled_without_record_does_not_quarantine(self):
        self.assertFalse(self.driver.recover()["quarantine"])

    def test_unreadable_store_is_not_absence(self):
        self.cloud.fail_read.add(r.ACTIVE)
        with self.assertRaises(r.CloudError):
            self.driver.recover()
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_unknown_runner_audience_forbids_all_patches(self):
        self.store_record(self.promoted_record())
        self.cloud.services[r.SERVICES[0]]["customAudiences"] = ["https://foreign.example"]
        self.assertTrue(self.driver.recover()["unverifiable"])
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_failed_rollback_does_not_continue_to_runner(self):
        self.store_record(self.promoted_record())
        self.cloud.fail_patch = True
        self.assertTrue(self.driver.recover()["unverifiable"])
        self.assertEqual([call[1] for call in self.cloud.calls if call[0] == "patch"], [r.FRONTS[1]])

    def test_latest_is_written_only_when_closed(self):
        self.cloud.services[r.FRONTS[0]]["traffic"] = [r.revision_target(r.FRONTS[0] + "-old")]
        with self.assertRaises(r.Refused):
            self.driver.unpin()
        self.assertEqual(self.cloud.services[r.FRONTS[0]]["traffic"][0]["type"], r.REV_TYPE)
        self.close_fronts()
        self.driver.unpin()
        self.assertEqual(self.cloud.services[r.FRONTS[0]]["traffic"], [r.latest_target()])

    def test_reconcile_propagates_failed_rollback_quarantine(self):
        self.store_record(self.promoted_record(tx="99-1"))
        self.cloud.fail_patch = True
        result = self.driver.reconcile()
        self.assertTrue(result["unverifiable"])
        self.assertTrue(result["quarantine"])

    def test_committed_record_stays_public_when_flag_is_disabled(self):
        self.flag(False)
        self.reload()
        record = self.promoted_record()
        record["state"] = "committed"
        record["current_after"] = {"schema": r.CURRENT_SCHEMA, "kind": "committed", "tx": record["tx"], "sha": record["sha"],
                                   "services": {name: record["services"][name]["candidate"] for name in r.SERVICES}}
        self.store_record(record)
        self.assertFalse(self.driver.recover()["quarantine"])
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_current_changed_by_another_writer_is_not_overwritten(self):
        record = self.promoted_record()
        record["state"] = "committed"
        record["current_after"] = {"schema": r.CURRENT_SCHEMA, "kind": "committed", "tx": record["tx"], "sha": record["sha"],
                                   "services": {name: record["services"][name]["candidate"] for name in r.SERVICES}}
        self.store_record(record)
        foreign = {"schema": r.CURRENT_SCHEMA, "kind": "committed", "tx": "999-1", "services": {}}
        self.cloud.put_object(r.CURRENT, foreign, 0)
        with self.assertRaises(r.Contention):
            self.driver.recover()
        self.assertEqual(self.cloud.get_object(r.CURRENT)[0], foreign)

    def test_etag_change_refuses_before_saved_intent(self):
        self.store_record(handwritten_record())
        self.driver.load_active()
        before = self.cloud.service(r.FRONTS[0])
        self.cloud.services[r.FRONTS[0]]["etag"] = "foreign-etag"
        with self.assertRaises(r.Contention):
            self.driver.patch(r.FRONTS[0], {"traffic": [r.revision_target(r.FRONTS[0] + "-old")]}, "pin", before)
        self.assertEqual(self.cloud.calls, [])

    def test_proof_tag_or_audience_forces_closed_mode(self):
        proof = self.cloud.services[r.PROOF]
        proof["trafficStatuses"].append({"revision": r.PROOF + "-other", "percent": 0, "tag": "t" + "a" * 24})
        self.assertEqual(self.driver.classify()[0], "closed")
        proof["trafficStatuses"].pop()
        proof["customAudiences"] = ["https://unexpected.example"]
        self.assertEqual(self.driver.classify()[0], "closed")

    def test_cli_classifies_and_recovers_with_a_verdict_file(self):
        output = self.root / "output"
        self.env["GITHUB_OUTPUT"] = str(output)
        result = r.main(["classify"], cloud=self.cloud, env=self.env, root=self.root)
        self.assertEqual(result, 0)
        self.assertEqual(output.read_text(), "mode=zero-downtime\nquarantine=false\n")
        path = self.root / "verdict.json"
        result = r.main(["recover", "--verdict", str(path), "--job"], cloud=self.cloud, env=self.env, root=self.root)
        self.assertEqual(result, 0)
        self.assertFalse(json.loads(path.read_text())["quarantine"])

    def assert_invalid_record_unchanged(self, record):
        for command in ("recover", "reconcile", "unpin"):
            with self.subTest(command=command):
                cloud = copy.deepcopy(self.cloud)
                cloud.objects[r.ACTIVE] = (copy.deepcopy(record), 1)
                cloud.policies.update({front: {"bindings": []} for front in r.FRONTS})
                cloud.objects[r.UNPIN_PREFIX + "99-1.json"] = (
                    {"schema": "iyi-try-unpin/v1", "tx": "99-1", "steps": []}, 1)
                cloud.calls.clear()
                path = self.root / "invalid-record-verdict.json"
                args = [command] if command == "unpin" else [command, "--verdict", str(path)]
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(r.main(args, cloud=cloud, env=self.env, root=self.root), 1)
                self.assertEqual(cloud.calls, [])
                if command != "unpin":
                    value = json.loads(path.read_text())
                    self.assertEqual(value["reason"], "state unknown")
                    self.assertFalse(value["quarantine"])
                    self.assertTrue(value["unverifiable"])

    def test_begin_normalizes_default_proof_traffic(self):
        for shape in ("missing", "null"):
            with self.subTest(shape=shape):
                cloud = FakeCloud()
                if shape == "missing":
                    cloud.services[r.PROOF].pop("traffic")
                else:
                    cloud.services[r.PROOF]["traffic"] = None
                driver = r.Rollout(cloud, self.env, self.root)
                driver.begin()
                record = cloud.get_object(r.ACTIVE)[0]
                self.assertEqual(record["proof"]["previous"]["traffic"], [r.latest_target()])
                r.validate_active_record(record)

    def test_begin_rejects_invalid_environment_before_any_write(self):
        for name in (r.SERVICES[1], r.PROOF):
            with self.subTest(service=name):
                cloud = FakeCloud()
                cloud.services[name]["template"]["containers"][0]["env"] = [None]
                driver = r.Rollout(cloud, self.env, self.root)
                with self.assertRaises(r.Refused):
                    driver.begin()
                self.assertEqual(cloud.calls, [])

    def test_legacy_null_proof_traffic_remains_recoverable(self):
        record = handwritten_record()
        record["proof"]["previous"]["traffic"] = None
        self.store_record(record)
        self.assertEqual(self.driver.recover()["reason"], "rollback completed")

    def test_legacy_null_proof_traffic_preserves_history_matching(self):
        record = handwritten_record()
        record["proof"]["previous"]["traffic"] = None
        self.store_record(record)
        history = copy.deepcopy(record)
        history["outcome"] = "rolled-back"
        self.cloud.put_object("try-release/history/123-1.json", history, 0)
        self.cloud.calls.clear()
        self.assertEqual(self.driver.recover()["reason"], "rollback completed")
        self.assertEqual(self.cloud.calls, [("delete", r.ACTIVE)])

    def test_advanced_candidates_require_complete_snapshots(self):
        name = r.SERVICES[1]
        tag = "t" + "a" * 24
        uri = "https://" + tag + "---" + name + "-hash-uc.a.run.app"
        for status in ("staged", "proven", "promoted", "smoked"):
            with self.subTest(status=status):
                record = handwritten_record(state="releasing")
                record["services"][name].update(
                    status=status, candidate={"revision": name + "-new", "image": None, "template": None,
                                              "tag": tag, "tag_uri": uri})
                self.assert_invalid_record_unchanged(record)

    def test_commit_rejects_smoked_candidate_with_missing_snapshot(self):
        record = self.promoted_record()
        for index, (name, item) in enumerate(record["services"].items()):
            item["status"] = "smoked"
            tag = "t" + "abc"[index] * 24
            item["candidate"].update(tag=tag, tag_uri="https://" + tag + "---" + name + "-hash-uc.a.run.app")
        record["services"][r.SERVICES[1]]["candidate"].update(image=None, template=None)
        self.store_record(record)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(r.main(["commit"], cloud=self.cloud, env=self.env, root=self.root), 1)
        self.assertEqual(self.cloud.calls, [])

    def test_active_record_single_field_mutations_refuse_before_writes(self):
        self.driver.begin()
        valid = self.cloud.get_object(r.ACTIVE)[0]
        paths = (("root",), ("services", r.SERVICES[1]), ("writer",))
        for path in paths:
            source = valid
            for part in path:
                if part != "root":
                    source = source[part]
            for key, original in source.items():
                for mutation in ("drop", "null", "retype"):
                    if mutation == "null" and (original is None or
                                                (path == ("root",) and key in ("runner_audience", "current_after")) or
                                                (path[0] == "services" and key == "candidate")):
                        continue
                    with self.subTest(path=path, field=key, mutation=mutation):
                        record = copy.deepcopy(valid)
                        target = record
                        for part in path:
                            if part != "root":
                                target = target[part]
                        if mutation == "drop":
                            del target[key]
                        elif mutation == "null":
                            target[key] = None
                        else:
                            target[key] = [] if original is None or isinstance(original, dict) else {}
                        self.assert_invalid_record_unchanged(record)
            with self.subTest(path=path, mutation="extra"):
                record = copy.deepcopy(valid)
                target = record
                for part in path:
                    if part != "root":
                        target = target[part]
                target["unexpected"] = "invalid"
                self.assert_invalid_record_unchanged(record)

    def test_mismatched_candidate_tag_uri_refuses_before_writes(self):
        record = handwritten_record(state="staged")
        name = r.SERVICES[1]
        tag = "t" + "a" * 24
        other = "t" + "b" * 24
        candidate = {"revision": name + "-new", "image": template("a")["containers"][0]["image"],
                     "template": template("a"), "tag": tag,
                     "tag_uri": "https://" + other + "---" + name + "-hash-uc.a.run.app"}
        record["services"][name].update(candidate=candidate, status="staged")
        self.assert_invalid_record_unchanged(record)

    def test_saved_template_environment_refuses_before_writes(self):
        for env in (None, [None], [{}], [{"name": "X", "value": 7}]):
            with self.subTest(environment=env):
                record = handwritten_record()
                record["services"][r.SERVICES[1]]["previous"]["template"]["containers"][0]["env"] = env
                self.assert_invalid_record_unchanged(record)

    def test_event_step_service_payload_mismatch_refuses_before_writes(self):
        record = handwritten_record()
        record["events"] = [{"seq": 1, "step": "rollback-proof-template", "service": r.PROOF,
                             "status": "done", "etag_before": "e1",
                             "fields": {"traffic": [r.latest_target()]}, "at": "2026-01-01T00:00:00Z"}]
        self.assert_invalid_record_unchanged(record)

    def test_each_event_step_rejects_wrong_service_and_payload(self):
        expected = {
            **{step: (r.SERVICES, "traffic") for step in ("pin", "tag", "promote", "rollback")},
            **{step: ((r.SERVICES[0],), "customAudiences")
               for step in ("audience", "remove-audience", "rollback-audience")},
            **{step: ((r.PROOF,), "template") for step in ("proof-template", "rollback-proof-template")},
            **{step: ((r.PROOF,), "traffic") for step in ("proof-route", "rollback-proof-traffic")},
        }
        values = {"traffic": [r.latest_target()], "customAudiences": [], "template": template("8")}
        for step, (allowed, field) in expected.items():
            for name in r.SERVICES + (r.PROOF,):
                with self.subTest(step=step, service=name):
                    record = handwritten_record()
                    record["events"] = [{"seq": 1, "step": step, "service": name, "status": "intent",
                                         "etag_before": "e1", "fields": {field: copy.deepcopy(values[field])},
                                         "at": "2026-01-01T00:00:00Z"}]
                    if name in allowed:
                        r.validate_active_record(record)
                    else:
                        self.assert_invalid_record_unchanged(record)
            for other in values.keys() - {field}:
                with self.subTest(step=step, wrong_field=other):
                    record = handwritten_record()
                    record["events"] = [{"seq": 1, "step": step, "service": allowed[0], "status": "done",
                                         "etag_before": "e1", "fields": {other: copy.deepcopy(values[other])},
                                         "at": "2026-01-01T00:00:00Z"}]
                    self.assert_invalid_record_unchanged(record)

    def test_unserializable_writer_sequence_refuses_before_writes(self):
        for counter in ((1 << 63) - 1, 10**4300 - 1):
            with self.subTest(kind="counter", bits=counter.bit_length()):
                record = handwritten_record()
                record["writer"]["seq"] = counter
                self.assert_invalid_record_unchanged(record)

    def test_malformed_active_record_never_writes_during_recovery_or_unpin(self):
        self.driver.begin()
        baseline = self.cloud.get_object(r.ACTIVE)[0]
        baseline["state"] = "staged"
        baseline["post_apply_captured"] = True
        for service in baseline["services"].values():
            service["status"] = "skipped"
        name = r.SERVICES[1]
        def mismatched_commit(rec):
            rec["state"] = "committed"
            rec["current_after"] = {"schema": r.CURRENT_SCHEMA, "kind": "committed", "tx": rec["tx"],
                                    "sha": rec["sha"], "services": {
                                        service: copy.deepcopy(item["previous"])
                                        for service, item in rec["services"].items()}}
            rec["current_after"]["services"][name]["revision"] = name + "-foreign"

        mutations = (
            ("schema", lambda rec: rec.update(schema="wrong")),
            ("transaction type", lambda rec: rec.update(tx=123)),
            ("sha", lambda rec: rec.pop("sha")),
            ("state", lambda rec: rec.update(state="not-a-state")),
            ("services", lambda rec: rec.update(services=[])),
            ("service entry", lambda rec: rec["services"].update({name: None})),
            ("missing previous", lambda rec: rec["services"][name].pop("previous")),
            ("previous revision", lambda rec: rec["services"][name]["previous"].update(revision=None)),
            ("previous image", lambda rec: rec["services"][name]["previous"].update(image=7)),
            ("previous template", lambda rec: rec["services"][name]["previous"].update(template=[])),
            ("previous template secret", lambda rec: rec["services"][name]["previous"]["template"]["containers"][0]
             .update(env=[{"name": "SECRET", "valueSource": {"secretKeyRef": {"secret": "unexpected"}}}])),
            ("candidate", lambda rec: rec["services"][name].update(candidate={"revision": name + "-new"})),
            ("observed", lambda rec: rec["services"][name].update(observed={"moved_by_apply": "no"})),
            ("incidental", lambda rec: rec["services"][name].update(incidental=[3])),
            ("service status", lambda rec: rec["services"][name].update(status="invalid")),
            ("rollback", lambda rec: rec["services"][name].update(rollback={"status": []})),
            ("event", lambda rec: rec.update(events=["invalid"])),
            ("event fields", lambda rec: rec.update(events=[{
                "seq": 1, "step": "rollback", "service": name, "status": "intent", "etag_before": "e1",
                "fields": {"traffic": "invalid"}, "at": "2026-01-01T00:00:00Z"}])),
            ("event step", lambda rec: rec.update(events=[{
                "seq": 1, "step": "invented", "service": name, "status": "intent", "etag_before": "e1",
                "fields": {"traffic": [r.revision_target(name + "-old")]}, "at": "2026-01-01T00:00:00Z"}])),
            ("writer", lambda rec: rec.update(writer={"tx": rec["tx"], "seq": "1"})),
            ("policies", lambda rec: rec.update(policies=[])),
            ("proof", lambda rec: rec["proof"].update(previous=[])),
            ("proof image", lambda rec: rec["proof"].update(image="invalid")),
            ("proof traffic", lambda rec: rec["proof"]["previous"].update(traffic=[{"type": 7}])),
            ("audience", lambda rec: rec.update(runner_audience={"value": 5, "status": "added"})),
            ("capture flag", lambda rec: rec.update(post_apply_captured="true")),
            ("commit target", lambda rec: rec.update(current_after=[])),
            ("mismatched commit target", mismatched_commit),
        )
        for command in ("recover", "reconcile", "unpin"):
            for description, mutate in mutations:
                with self.subTest(command=command, defect=description):
                    cloud = copy.deepcopy(self.cloud)
                    record = copy.deepcopy(baseline)
                    mutate(record)
                    cloud.objects[r.ACTIVE] = (record, cloud.objects[r.ACTIVE][1])
                    cloud.policies.update({front: {"bindings": []} for front in r.FRONTS})
                    cloud.objects[r.UNPIN_PREFIX + "99-1.json"] = (
                        {"schema": "iyi-try-unpin/v1", "tx": "99-1", "steps": []}, 1)
                    cloud.calls.clear()
                    path = self.root / "malformed-verdict.json"
                    args = [command] if command == "unpin" else [command, "--verdict", str(path)]
                    with contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(r.main(args, cloud=cloud, env=self.env, root=self.root), 1)
                    self.assertEqual(cloud.calls, [])
                    if command != "unpin":
                        result = json.loads(path.read_text())
                        self.assertEqual(result["reason"], "state unknown")
                        self.assertFalse(result["quarantine"])
                        self.assertTrue(result["unverifiable"])

    def test_unreadable_active_record_never_writes_during_recovery_or_unpin(self):
        for command in ("recover", "reconcile", "unpin"):
            for status in (None, 503):
                with self.subTest(command=command, status=status):
                    cloud = FakeCloud()
                    cloud.policies.update({front: {"bindings": []} for front in r.FRONTS})
                    cloud.objects[r.UNPIN_PREFIX + "99-1.json"] = (
                        {"schema": "iyi-try-unpin/v1", "tx": "99-1", "steps": []}, 1)
                    get_object = cloud.get_object
                    def unreadable(name):
                        if name == r.ACTIVE:
                            raise r.CloudError("unavailable", status)
                        return get_object(name)
                    cloud.get_object = unreadable
                    path = self.root / "unreadable-verdict.json"
                    args = [command] if command == "unpin" else [command, "--verdict", str(path)]
                    with contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(r.main(args, cloud=cloud, env=self.env, root=self.root), 1)
                    self.assertEqual(cloud.calls, [])
                    if command != "unpin":
                        result = json.loads(path.read_text())
                        self.assertEqual(result["reason"], "state unknown")
                        self.assertFalse(result["quarantine"])
                        self.assertTrue(result["unverifiable"])

    def test_status_json_is_parseable_with_a_masked_tag(self):
        tag = "t" + "b" * 24
        self.cloud.services[r.FRONTS[0]]["trafficStatuses"].append(
            {"revision": "candidate", "percent": 0, "tag": tag})
        output, errors = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = r.main(["status", "--json"], cloud=self.cloud, env=self.env, root=self.root)
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output.getvalue())["services"][r.FRONTS[0]]["tags"], 1)
        self.assertIn("::add-mask::" + tag, errors.getvalue())

    def test_progress_commands_refuse_without_owned_transaction(self):
        for args in (["stage"], ["release", r.SERVICES[0]], ["commit"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(r.main(args, cloud=self.cloud, env=self.env, root=self.root), 1)

    def test_unpin_refuses_foreign_tag_even_when_closed(self):
        self.close_fronts()
        self.cloud.services[r.FRONTS[0]]["trafficStatuses"].append(
            {"revision": "foreign", "percent": 0, "tag": "t" + "c" * 24})
        with self.assertRaises(r.Refused):
            self.driver.unpin()
        self.assertEqual(self.cloud.calls, [])

    def test_unpin_finishes_committed_bookkeeping_before_closure(self):
        self.close_fronts()
        record = self.promoted_record()
        record["state"] = "committed"
        record["current_after"] = {"schema": r.CURRENT_SCHEMA, "kind": "committed", "tx": record["tx"], "sha": record["sha"],
                                   "services": {name: record["services"][name]["candidate"] for name in r.SERVICES}}
        self.store_record(record)
        self.driver.unpin()
        self.assertEqual(self.cloud.get_object("try-release/history/123-1.json")[0]["outcome"], "committed")
        self.assertEqual(self.cloud.get_object(r.CURRENT)[0], record["current_after"])

    def test_cloud_client_uses_generation_cas_but_not_cloud_run_etag_cas(self):
        cloud = r.Cloud()
        requests = []
        def fake_json(method, url, body=None):
            requests.append((method, url, body))
            if method == "PATCH":
                return {"name": "projects/iyi-lang/locations/us-central1/operations/1"}, {}
            return {"generation": "8"}, {}
        cloud.json = fake_json
        fields = {"traffic": [r.revision_target("revision-one")]}
        cloud.patch(r.FRONTS[0], fields, "etag-previous")
        self.assertIn("updateMask=traffic", requests[0][1])
        self.assertEqual(requests[0][2], {"etag": "etag-previous", **fields})
        self.assertEqual(cloud.put_object(r.ACTIVE, {"data": True}, 7), 8)
        self.assertIn("ifGenerationMatch=7", requests[1][1])

    def test_rollback_history_before_delete_recovers_idempotently(self):
        record = handwritten_record(state="rolling-back")
        self.store_record(record)
        history = copy.deepcopy(record)
        history["outcome"] = "rolled-back"
        self.cloud.put_object("try-release/history/123-1.json", history, 0)
        self.cloud.calls.clear()
        self.assertEqual(self.driver.recover()["reason"], "rollback completed")
        self.assertIsNone(self.cloud.get_object(r.ACTIVE)[0])
        self.assertFalse(any(call[0] in ("put", "patch") for call in self.cloud.calls))

    def test_unpin_lost_cloud_response_reconciles_by_readback(self):
        self.close_fronts()
        self.cloud.services[r.FRONTS[0]]["traffic"] = [r.revision_target(r.FRONTS[0] + "-old")]
        self.cloud.lost_patch = True
        self.driver.unpin()
        self.assertFalse(self.cloud.list_objects(r.UNPIN_PREFIX))
        self.assertEqual(len([call for call in self.cloud.calls if call[0] == "patch"]), 1)

    def test_latest_created_runner_that_never_became_ready_forces_closed(self):
        self.cloud.services[r.SERVICES[0]]["latestCreatedRevision"] = r.SERVICES[0] + "-unready"
        self.cloud.services[r.SERVICES[0]]["terminalCondition"] = {"state": "CONDITION_FAILED"}
        self.assertEqual(self.driver.classify()[0], "closed")

    def test_quarantined_incomplete_rollback_can_enter_closed_mode(self):
        self.store_record(self.promoted_record(tx="99-1"))
        self.cloud.fail_patch = True
        self.assertTrue(self.driver.reconcile()["quarantine"])
        self.close_fronts()
        self.assertEqual(self.driver.classify(), ("closed", True))
        self.cloud.fail_patch = False
        self.driver.unpin()
        self.assertIsNone(self.cloud.get_object(r.ACTIVE)[0])
        self.assertEqual(self.cloud.get_object("try-release/history/99-1.json")[0]["outcome"], "superseded")

    def test_quarantined_incomplete_unpin_can_enter_closed_mode(self):
        front = r.FRONTS[0]
        self.cloud.services[front]["traffic"] = [r.revision_target(front + "-old")]
        intent = {"schema": "iyi-try-unpin/v1", "tx": "99-1", "steps": [
            {"service": front, "fields": {"traffic": [r.latest_target()]}, "etag_before": "e1", "status": "intent"}]}
        self.cloud.put_object(r.UNPIN_PREFIX + "99-1.json", intent, 0)
        self.assertTrue(self.driver.reconcile()["quarantine"])
        self.close_fronts()
        self.assertEqual(self.driver.classify(), ("closed", True))
        self.driver.unpin()
        self.assertFalse(self.cloud.list_objects(r.UNPIN_PREFIX))

    def test_no_record_closed_mode_requests_quarantine_with_flags_true(self):
        self.env["IYI_TRY_MODE"] = "closed"
        self.assertTrue(self.reload().recover()["quarantine"])

    def test_no_record_zero_downtime_mode_does_not_quarantine(self):
        self.env["IYI_TRY_MODE"] = "zero-downtime"
        self.assertFalse(self.reload().recover()["quarantine"])

    def test_no_record_unknown_mode_is_refused(self):
        self.env["IYI_TRY_MODE"] = "misspelled"
        with self.assertRaises(r.Refused):
            self.reload().recover()

    def test_closed_mode_preserves_committed_history(self):
        self.env["IYI_TRY_MODE"] = "closed"
        self.cloud.put_object("try-release/history/123-1.json", {"outcome": "committed"}, 0)
        self.assertFalse(self.reload().recover()["quarantine"])

    def test_interrupted_superseded_archive_finishes_without_traffic_write(self):
        record = handwritten_record(tx="99-1", state="rollback-incomplete")
        self.store_record(record)
        archived = copy.deepcopy(record)
        archived["outcome"] = "superseded"
        self.cloud.put_object("try-release/history/99-1.json", archived, 0)
        self.cloud.calls.clear()
        self.assertFalse(self.driver.reconcile()["unverifiable"])
        self.assertIsNone(self.cloud.get_object(r.ACTIVE)[0])
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_unpin_refuses_foreign_tag_added_before_fresh_etag(self):
        self.close_fronts()
        name = r.FRONTS[0]
        self.cloud.services[name]["traffic"] = [r.revision_target(name + "-old")]
        original = self.cloud.settle
        changed = False
        def racing_settle(service_name):
            nonlocal changed
            if service_name == name and not changed:
                changed = True
                service = self.cloud.services[name]
                service["etag"] = "new-etag"
                service["trafficStatuses"].append({"revision": "foreign", "percent": 0, "tag": "t" + "d" * 24})
            return original(service_name)
        self.cloud.settle = racing_settle
        with self.assertRaises(r.Refused):
            self.driver.unpin()
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_unpin_refuses_foreign_audience_added_before_fresh_etag(self):
        self.close_fronts()
        name = r.SERVICES[0]
        self.cloud.services[name]["traffic"] = [r.revision_target(name + "-old")]
        original = self.cloud.settle
        changed = False
        def racing_settle(service_name):
            nonlocal changed
            if service_name == name and not changed:
                changed = True
                self.cloud.services[name]["etag"] = "new-etag"
                self.cloud.services[name]["customAudiences"] = ["https://foreign.example"]
            return original(service_name)
        self.cloud.settle = racing_settle
        with self.assertRaises(r.Refused):
            self.driver.unpin()
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_empty_cloud_json_refuses_object_listing(self):
        cloud = r.Cloud()
        cloud.request = lambda *args, **kwargs: ({}, b"")
        with self.assertRaises(r.CloudError):
            cloud.list_objects(r.UNPIN_PREFIX)

    def test_empty_cloud_json_refuses_iam_read(self):
        cloud = r.Cloud()
        cloud.request = lambda *args, **kwargs: ({}, b"")
        with self.assertRaises(r.CloudError):
            cloud.iam(r.FRONTS[0])

    def test_nonempty_empty_json_object_remains_valid(self):
        cloud = r.Cloud()
        cloud.request = lambda *args, **kwargs: ({}, b"{}")
        self.assertEqual(cloud.list_objects(r.UNPIN_PREFIX), [])
        self.assertEqual(cloud.iam(r.FRONTS[0]), {})

    def test_active_object_rejects_duplicate_keys_at_any_depth(self):
        for data in (b'{"schema":"one","schema":"two"}',
                     b'{"services":{"iyi-try":{"previous":{"revision":"a","revision":"b"}}}}'):
            with self.subTest(data=data):
                cloud = r.Cloud()
                cloud.request = lambda *args, **kwargs: ({"x-goog-generation": "1"}, data)
                with self.assertRaises(r.CloudError):
                    cloud.get_object(r.ACTIVE)

    def test_unpin_retains_intent_when_latest_has_no_observed_target(self):
        self.close_fronts()
        name = r.FRONTS[0]
        self.cloud.services[name]["traffic"] = [r.revision_target(name + "-old")]
        original = self.cloud.patch
        def missing_status(service_name, fields, etag):
            operation = original(service_name, fields, etag)
            self.cloud.services[service_name]["trafficStatuses"] = []
            return operation
        self.cloud.patch = missing_status
        with self.assertRaises(r.Refused):
            self.driver.unpin()
        self.assertTrue(self.cloud.list_objects(r.UNPIN_PREFIX))

    def test_reconcile_retains_unpin_intent_without_observed_latest(self):
        self.close_fronts()
        name = r.FRONTS[0]
        self.cloud.services[name]["trafficStatuses"] = []
        intent = {"schema": "iyi-try-unpin/v1", "tx": "99-1", "steps": [
            {"service": name, "fields": {"traffic": [r.latest_target()]}, "etag_before": "e1", "status": "intent"}]}
        key = r.UNPIN_PREFIX + "99-1.json"
        self.cloud.put_object(key, intent, 0)
        self.assertTrue(self.driver.reconcile()["quarantine"])
        self.assertIsNotNone(self.cloud.get_object(key)[0])

    def test_local_status_never_prints_tag_or_uri(self):
        tag = "t" + "e" * 24
        uri = "https://private-tag.example"
        self.cloud.services[r.FRONTS[0]]["trafficStatuses"].append(
            {"revision": "candidate", "percent": 0, "tag": tag, "uri": uri})
        output, errors = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "false"}), contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = r.main(["status", "--json"], cloud=self.cloud, env=self.env, root=self.root)
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output.getvalue())["services"][r.FRONTS[0]]["tags"], 1)
        self.assertNotIn(tag, errors.getvalue())
        self.assertNotIn(uri, errors.getvalue())

    def test_pin_readback_failure_is_not_accepted(self):
        original = self.cloud.patch
        def stale_config(service_name, fields, etag):
            operation = original(service_name, fields, etag)
            self.cloud.services[service_name]["traffic"] = [r.latest_target()]
            return operation
        self.cloud.patch = stale_config
        with self.assertRaises(r.Refused):
            self.driver.begin()

    def test_rollback_readback_failure_keeps_active_record(self):
        self.store_record(self.promoted_record())
        original = self.cloud.patch
        def stale_config(service_name, fields, etag):
            operation = original(service_name, fields, etag)
            self.cloud.services[service_name]["traffic"] = [r.latest_target()]
            return operation
        self.cloud.patch = stale_config
        self.assertTrue(self.driver.recover()["unverifiable"])
        self.assertIsNotNone(self.cloud.get_object(r.ACTIVE)[0])

    def test_unpin_rechecks_closed_fronts_after_saving_intent(self):
        self.close_fronts()
        name = r.FRONTS[0]
        self.cloud.services[name]["traffic"] = [r.revision_target(name + "-old")]
        original = self.cloud.put_object
        def reopen_after_intent(key, value, generation):
            result = original(key, value, generation)
            if key.startswith(r.UNPIN_PREFIX) and not value["steps"]:
                self.cloud.policies[name] = policy("allUsers")
            return result
        self.cloud.put_object = reopen_after_intent
        with self.assertRaises(r.Refused):
            self.driver.unpin()
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_unpin_keeps_active_if_ready_front_has_no_traffic_status(self):
        self.close_fronts()
        self.store_record(handwritten_record())
        self.cloud.services[r.FRONTS[0]]["trafficStatuses"] = []
        with self.assertRaises(r.Refused):
            self.driver.unpin()
        self.assertIsNotNone(self.cloud.get_object(r.ACTIVE)[0])

    def test_unpin_converges_observed_traffic_to_latest_ready_revision(self):
        self.close_fronts()
        name = r.FRONTS[0]
        self.cloud.services[name]["latestReadyRevision"] = name + "-new"
        self.cloud.services[name]["latestCreatedRevision"] = name + "-new"
        self.driver.unpin()
        self.assertEqual(self.cloud.services[name]["trafficStatuses"], [{"revision": name + "-new", "percent": 100}])
        self.assertTrue(any(call[0] == "patch" and call[1] == name for call in self.cloud.calls))

    def test_unpin_updates_etag_between_owned_runner_writes(self):
        self.close_fronts()
        record = handwritten_record()
        audience = "https://owned-runner.example"
        record["runner_audience"] = {"value": audience, "status": "added"}
        self.store_record(record)
        runner = self.cloud.services[r.SERVICES[0]]
        runner["traffic"] = [r.revision_target(r.SERVICES[0] + "-old")]
        runner["customAudiences"] = [audience]
        self.driver.unpin()
        writes = [call for call in self.cloud.calls if call[0] == "patch" and call[1] == r.SERVICES[0]]
        self.assertEqual(len(writes), 2)
        self.assertEqual(runner["traffic"], [r.latest_target()])
        self.assertEqual(runner["customAudiences"], [])

    def never_ready_service(self, name):
        result = service(name, "1")
        result.pop("observedGeneration")
        result.update(uri="", latestReadyRevision="", trafficStatuses=[],
                      terminalCondition={"state": "CONDITION_FAILED"})
        return result

    def test_unpin_accepts_never_ready_runner_without_writes(self):
        self.flag(False)
        for traffic in ([r.latest_target()], [], None):
            with self.subTest(traffic=traffic):
                self.cloud = FakeCloud()
                self.close_fronts()
                runner = self.never_ready_service(r.SERVICES[0])
                if traffic is None:
                    runner.pop("traffic")
                    runner.pop("invokerIamDisabled")
                else:
                    runner["traffic"] = traffic
                    if traffic:
                        runner["observedGeneration"] = ""
                    else:
                        runner.pop("reconciling")
                self.cloud.services[r.SERVICES[0]] = runner
                self.reload().unpin()
                self.assertEqual(self.cloud.calls, [])

    def test_unpin_refuses_unsafe_never_ready_runner_variants(self):
        self.flag(False)
        cases = {
            "reconciling": {"reconciling": True},
            "unknown reconciling": {"reconciling": None},
            "nonboolean reconciling": {"reconciling": 0},
            "unknown invoker flag": {"invokerIamDisabled": None},
            "nonboolean invoker flag": {"invokerIamDisabled": 0},
            "disabled invoker check": {"invokerIamDisabled": True},
            "invalid generation": {"generation": "0"},
            "zero-padded generation": {"generation": "01"},
            "boolean generation": {"generation": True},
            "unknown generation": {"generation": ""},
            "observed earlier generation": {"observedGeneration": "0"},
            "observed current generation": {"observedGeneration": "1"},
            "usable URI": {"uri": "https://runner.a.run.app"},
            "ready revision": {"latestReadyRevision": "iyi-try-runner-ready"},
            "unknown condition": {"terminalCondition": {}},
            "reconciling condition": {"terminalCondition": {"state": "CONDITION_RECONCILING"}},
            "missing traffic statuses": {"trafficStatuses": None},
            "tagged status": {"trafficStatuses": [{"revision": "candidate", "percent": 0, "tag": "foreign"}]},
            "unknown audiences": {"customAudiences": None},
            "custom audience": {"customAudiences": ["https://foreign.example"]},
            "unknown traffic": {"traffic": None},
            "revision pinned": {"traffic": [r.revision_target("iyi-try-runner-old")]},
            "tagged latest": {"traffic": [{**r.latest_target(), "tag": "foreign"}]},
        }
        for label, changes in cases.items():
            with self.subTest(label=label):
                self.cloud = FakeCloud()
                self.close_fronts()
                runner = self.never_ready_service(r.SERVICES[0])
                runner.update(changes)
                self.cloud.services[r.SERVICES[0]] = runner
                with self.assertRaises(r.Refused):
                    self.reload().unpin()
                self.assertEqual(self.cloud.calls, [])

    def test_unpin_never_skips_a_front(self):
        self.flag(False)
        self.close_fronts()
        self.cloud.services[r.FRONTS[0]] = self.never_ready_service(r.FRONTS[0])
        with self.assertRaises(r.Refused):
            self.reload().unpin()
        self.assertEqual(self.cloud.calls, [])

    def test_unpin_never_skips_runner_with_active_record(self):
        self.flag(False)
        self.close_fronts()
        record = handwritten_record()
        self.store_record(record)
        self.cloud.services[r.SERVICES[0]] = self.never_ready_service(r.SERVICES[0])
        with self.assertRaises(r.Refused):
            self.reload().unpin()
        self.assertEqual(self.cloud.get_object(r.ACTIVE)[0], record)
        self.assertEqual(self.cloud.calls, [])

    def test_unpin_never_skips_runner_with_committed_record(self):
        self.flag(False)
        self.close_fronts()
        record = handwritten_record(state="committed")
        record["current_after"] = {
            "schema": r.CURRENT_SCHEMA, "kind": "committed", "tx": record["tx"], "sha": record["sha"],
            "services": {name: record["services"][name]["previous"] for name in r.SERVICES},
        }
        self.store_record(record)
        self.cloud.services[r.SERVICES[0]] = self.never_ready_service(r.SERVICES[0])
        with self.assertRaises(r.Refused):
            self.reload().unpin()
        self.assertFalse(any(call[0] == "patch" for call in self.cloud.calls))

    def test_unpin_never_ready_runner_refuses_open_front(self):
        self.flag(False)
        self.cloud.services[r.SERVICES[0]] = self.never_ready_service(r.SERVICES[0])
        with self.assertRaises(r.Refused):
            self.reload().unpin()
        self.assertEqual(self.cloud.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
