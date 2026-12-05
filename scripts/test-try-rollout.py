#!/usr/bin/env python3
"""Local behavioral checks for the release transaction and its recovery races."""
import contextlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("try_rollout", HERE / "try-rollout.py")
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


def digest(char):
    return "us-central1-docker.pkg.dev/iyi-lang/repo/image@sha256:" + char * 64


def template(char):
    return {"serviceAccount": "iyi-try@iyi-lang.iam.gserviceaccount.com", "scaling": {"maxInstanceCount": 1},
            "containers": [{"image": digest(char), "env": [{"name": "RUNNER_URL", "value": "https://runner.a.run.app"}]}]}


def service(name, revision, char):
    return {"name": name, "etag": "e1", "generation": "1", "observedGeneration": "1", "reconciling": False,
            "uri": "https://" + name + "-hash.a.run.app", "invokerIamDisabled": False,
            "latestCreatedRevision": revision, "latestReadyRevision": revision, "template": template(char),
            "traffic": [r.revision_target(revision)], "trafficStatuses": [{"revision": revision, "percent": 100}],
            "customAudiences": []}


def policy(member, role="roles/run.invoker", **extra):
    return {"bindings": [{"role": role, "members": [member], **extra}]}


class FakeCloud:
    def __init__(self):
        self.objects = {}
        self.next_generation = 1
        self.services = {name: service(name, name + "-old", str(i + 1)) for i, name in enumerate(r.SERVICES)}
        self.services[r.PROOF] = service(r.PROOF, r.PROOF + "-idle", "8")
        self.policies = {r.SERVICES[0]: policy(r.TRY_MEMBER), r.PROOF: policy(r.DEPLOYER_MEMBER),
                         r.FRONTS[0]: policy("allUsers"), r.FRONTS[1]: policy("allUsers")}
        self.live = {site: {"name": f"sites/{site}/versions/old", "config": {"rewrites": []}} for site in r.FRONTS}
        self.versions = {v["name"]: copy.deepcopy(v) for v in self.live.values()}
        self.preview_channels = {site: {} for site in r.FRONTS}
        self.calls = []
        self.lost_write = False
        self.fail_read = set()
        self.fail_write = set()
        self.before_put = None
        self.after_quiet = None
        self.incidental = False
        self.guides_pin = "d" * 40

    def get_object(self, name):
        if name in self.fail_read:
            raise r.CloudError("unavailable")
        value = self.objects.get(name)
        return (copy.deepcopy(value[0]), value[1]) if value else (None, 0)

    def put_object(self, name, value, generation):
        if self.before_put:
            hook, self.before_put = self.before_put, None
            hook(name, value, generation)
        if name in self.fail_write:
            raise r.CloudError("unavailable")
        current = self.objects.get(name)
        if (current[1] if current else 0) != generation:
            raise r.CloudError("precondition", 412)
        self.calls.append(("put", name, copy.deepcopy(value)))
        gen = self.next_generation
        self.next_generation += 1
        self.objects[name] = (copy.deepcopy(value), gen)
        if self.lost_write:
            self.lost_write = False
            raise r.CloudError("response lost")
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
        value = self.service(name)
        if not value or not r.settled(value):
            raise r.CloudError("not settled")
        return value

    def patch(self, name, fields, etag):
        target = self.services[name]
        if target["etag"] != etag:
            raise r.CloudError("precondition", 412)
        self.calls.append(("patch", name, copy.deepcopy(fields), etag))
        target["generation"] = str(int(target["generation"]) + 1)
        target["observedGeneration"] = target["generation"]
        target["etag"] = "e" + target["generation"]
        if "template" in fields:
            target["template"] = copy.deepcopy(fields["template"])
            revision = target["template"].pop("revision")
            target["latestCreatedRevision"] = target["latestReadyRevision"] = revision
        if "customAudiences" in fields:
            target["customAudiences"] = copy.deepcopy(fields["customAudiences"])
            if self.incidental:
                target["latestCreatedRevision"] = target["latestReadyRevision"] = name + "-incidental"
        if "traffic" in fields:
            target["traffic"] = copy.deepcopy(fields["traffic"])
            target["trafficStatuses"] = []
            for item in fields["traffic"]:
                status = {"revision": item["revision"], "percent": item["percent"]}
                if item.get("tag"):
                    status["tag"] = item["tag"]
                    status["uri"] = "https://" + item["tag"] + "---" + name + "-hash.a.run.app"
                target["trafficStatuses"].append(status)
        return f"projects/{r.PROJECT}/locations/{r.REGION}/operations/1"

    def wait_operation(self, op):
        pass

    def quiet(self):
        if self.after_quiet:
            self.after_quiet()

    def live_release(self, site):
        return copy.deepcopy(self.live.get(site))

    def versions_create(self, site, labels):
        name = f"sites/{site}/versions/v{len(self.versions)}"
        self.versions[name] = {"name": name, "config": {}}
        return copy.deepcopy(self.versions[name])

    def version_finalize(self, name, config):
        self.versions[name]["config"] = copy.deepcopy(config)
        return copy.deepcopy(self.versions[name])

    def channel_create(self, site, channel):
        self.preview_channels[site][channel] = {"name": f"sites/{site}/channels/{channel}",
                                                "url": f"https://{site}--{channel}.web.app"}
        return copy.deepcopy(self.preview_channels[site][channel])

    def channel(self, site, channel):
        return copy.deepcopy(self.preview_channels[site].get(channel))

    def channels(self, site):
        return copy.deepcopy(list(self.preview_channels[site].values()))

    def delete_channel(self, site, channel):
        self.calls.append(("delete-channel", site, channel))
        self.preview_channels[site].pop(channel, None)

    def release(self, site, channel, version):
        self.calls.append(("release", site, channel, version))
        if channel == "live":
            self.live[site] = copy.deepcopy(self.versions[version])
        else:
            self.preview_channels[site][channel]["release"] = {"version": copy.deepcopy(self.versions[version])}
        return {}

    def guides_commit(self):
        return self.guides_pin


class RolloutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cloud = FakeCloud()
        self.env = {"RUNNER_TEMP": self.temp.name, "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_SHA": "a" * 40, "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra",
                    "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang",
                    "IYI_TRY_PUBLIC": "true", "TF_VAR_try_accounts_ready": "true"}
        self.driver = r.Rollout(self.cloud, self.env, HERE.parent)
        self.log = io.StringIO()
        self.output = contextlib.redirect_stdout(self.log)
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def reload(self):
        self.driver = r.Rollout(self.cloud, self.env, HERE.parent)
        return self.driver

    def plan(self):
        self.driver.preflight()
        return self.cloud.get_object(r.ACTIVE)[0]

    def apply_candidates(self):
        images = {}
        for i, name in enumerate(r.SERVICES):
            svc = self.cloud.services[name]
            revision = name + "-new"
            svc["latestCreatedRevision"] = svc["latestReadyRevision"] = revision
            svc["template"] = template("abcdef"[i])
            svc["generation"] = str(int(svc["generation"]) + 1)
            svc["observedGeneration"] = svc["generation"]
            svc["etag"] = "e" + svc["generation"]
            images[name] = svc["template"]["containers"][0]["image"]
        self.env["TF_VAR_service_images"] = json.dumps(images)
        self.driver.env = dict(self.env)

    def staged(self):
        self.plan()
        self.apply_candidates()
        self.driver.stage()
        return self.cloud.get_object(r.ACTIVE)[0]

    def previewed(self):
        self.staged()
        self.driver.preview()
        return self.cloud.get_object(r.ACTIVE)[0]

    def fake_proof(self, phase):
        self.driver.own_active()
        targets, bound = self.driver.evidence_targets(phase)
        observations = {"anonymous": {"try_preview": 200, "guides_preview": 200, "front_tag": 200,
                                       "guides_tag": 200, "runner_canonical": 403, "runner_tag": 403},
                        "candidate-surface": {"try_preview": 200, "guides_preview": 200},
                        "compat-old": {"health": 200, "versions": 200, "limits": 200, "hello": 200, "hostile": 200},
                        "compat-new": {"health": 200, "versions": 200, "limits": 200, "hello": 200, "hostile": 200}}[phase]
        entry = {"tx": self.driver.tx, "phase": phase, "status": "passed", "targets": targets, "bound": bound, "observations": observations}
        r.private_write(self.driver.evidence_path, json.dumps(entry) + "\n", append=True)
        self.driver.evidence(phase)

    def proven(self):
        self.previewed()
        for phase in ("anonymous", "candidate-surface", "compat-old", "compat-new"):
            self.fake_proof(phase)
        self.driver.observe_live()
        self.driver.mark("proven")

    def promoted(self):
        self.proven()
        with mock.patch.object(r.subprocess, "run"):
            for name in r.SERVICES:
                self.driver.promote(name)

    def verified(self):
        self.promoted()
        self.driver.hosting("begin")
        for site in r.FRONTS:
            name = f"sites/{site}/versions/new"
            self.cloud.versions[name] = {"name": name, "config": {"rewrites": []}}
            self.cloud.live[site] = copy.deepcopy(self.cloud.versions[name])
        self.driver.hosting("end")
        self.driver.mark("verified")

    def test_classification_refuses_mixed_conditional_and_authenticated(self):
        self.assertEqual(self.driver.classify(), ("zero-downtime", False))
        self.cloud.policies[r.FRONTS[0]] = policy("allUsers", condition={"expression": "true"})
        with self.assertRaises(r.Refused): self.driver.classify()
        self.cloud.policies[r.FRONTS[0]] = policy("allAuthenticatedUsers")
        with self.assertRaises(r.Refused): self.driver.classify()
        self.cloud.policies[r.FRONTS[0]] = {"bindings": []}
        with self.assertRaises(r.Refused): self.driver.classify()
        self.assertFalse(any(c[0] in ("patch", "release") for c in self.cloud.calls))
        self.driver.gate = "false"
        self.assertEqual(self.driver.classify(), ("closed", True))
        self.driver.ready = False
        self.assertEqual(self.driver.classify(), ("disabled", False))

    def test_preflight_pins_and_adopts_without_writing_current(self):
        active = self.plan()
        self.assertTrue(active["adopted"])
        self.assertEqual(active["state"], "planned")
        self.assertIsNone(self.cloud.get_object(r.CURRENT)[0])
        patches = [c for c in self.cloud.calls if c[0] == "patch"]
        self.assertEqual([x[1] for x in patches], list(r.SERVICES))
        for patch in patches:
            self.assertTrue(patch[3])
            self.assertEqual(patch[2]["traffic"][0]["type"], r.REV_TYPE)
            self.assertEqual(len(patch[2]["traffic"]), 1)

    def test_preflight_refuses_stale_unadoptable_revision(self):
        self.cloud.services[r.FRONTS[0]]["latestCreatedRevision"] = "foreign"
        with self.assertRaises(r.Refused): self.plan()
        self.assertFalse(any(c[0] == "patch" for c in self.cloud.calls))

    def test_lost_cas_response_accepted_only_for_same_unique_writer(self):
        self.plan()
        self.driver.own_active()
        self.cloud.lost_write = True
        self.driver.record["state"] = "staged"
        self.driver.save()
        self.assertEqual(self.cloud.get_object(r.ACTIVE)[0]["state"], "staged")
        def foreign(name, value, generation):
            other = copy.deepcopy(value)
            other["writer"]["operation"] = "foreign"
            self.cloud.put_object(name, other, generation)
        self.cloud.before_put = foreign
        self.driver.record["state"] = "proven"
        with self.assertRaises(r.Contention): self.driver.save()

    def test_stage_tags_masked_distinct_and_proof_images_match(self):
        active = self.staged()
        tags = [active["services"][name]["candidate"]["tag"] for name in r.SERVICES]
        self.assertEqual(len(set(tags)), 3)
        for tag in tags:
            self.assertRegex(tag, r"^t[0-9a-f]{24}$")
            self.assertIn("::add-mask::" + tag, self.log.getvalue())
        proof = active["proof_service"]["revisions"]
        self.assertEqual(proof["old"]["image"], digest("2"))
        self.assertEqual(proof["new"]["image"], digest("b"))
        proof_patches = [x for x in self.cloud.calls if x[0] == "patch" and x[1] == r.PROOF and "template" in x[2]]
        for patch in proof_patches:
            t = patch[2]["template"]
            self.assertEqual(t["serviceAccount"], "iyi-try@iyi-lang.iam.gserviceaccount.com")
            self.assertEqual(t["scaling"]["maxInstanceCount"], 1)
            self.assertIn({"name": "RUNNER_URL", "value": active["services"][r.SERVICES[0]]["candidate"]["tag_uri"]}, t["containers"][0]["env"])
        for name in r.SERVICES:
            self.assertEqual(r.serving(self.cloud.service(name)), name + "-old")

    def test_reject_unready_candidate_or_moved_traffic(self):
        self.plan(); self.apply_candidates()
        self.cloud.services[r.FRONTS[0]]["latestReadyRevision"] = r.FRONTS[0] + "-old"
        before = len(self.cloud.calls)
        with self.assertRaises(r.Refused): self.driver.stage()
        self.assertFalse(any(c[0] == "patch" and c[1] == r.FRONTS[0] for c in self.cloud.calls[before:]))

    def test_runner_rejects_extra_member(self):
        self.plan(); self.apply_candidates()
        self.cloud.policies[r.SERVICES[0]]["bindings"][0]["members"].append("allUsers")
        with self.assertRaises(r.Refused): self.driver.stage()

    def test_incidental_revision_not_promoted(self):
        self.cloud.incidental = True
        active = self.staged()
        self.assertEqual(active["services"][r.SERVICES[0]]["incidental_revisions"], [r.SERVICES[0] + "-incidental"])
        self.assertEqual(active["services"][r.SERVICES[0]]["candidate"]["revision"], r.SERVICES[0] + "-new")

    def test_preview_exact_translation_and_refuses_pintag(self):
        self.previewed()
        stage = json.loads(self.driver.stage_path.read_text())
        self.assertTrue(stage["preview"]["try"].startswith("https://"))
        config = json.loads((HERE.parent / "hosting/guides.firebase.json").read_text())
        translated = r.translate_hosting(config, {"iyi-try": "t" + "a" * 24})
        self.assertIn("headers", translated)
        self.assertEqual(translated["rewrites"][0]["run"]["tag"], "t" + "a" * 24)
        self.assertNotIn("tag", translated["rewrites"][-1]["run"])
        config["hosting"]["rewrites"][0]["run"]["pinTag"] = True
        with self.assertRaises(r.Refused): r.translate_hosting(config, {})

    def test_proof_requires_old_and_exact_revision_binding(self):
        self.previewed()
        for phase in ("anonymous", "candidate-surface", "compat-new"):
            self.fake_proof(phase)
        self.driver.observe_live()
        with self.assertRaises(r.Refused): self.driver.mark("proven")
        self.fake_proof("compat-old")
        self.driver.mark("proven")
        self.assertEqual(self.cloud.get_object(r.ACTIVE)[0]["state"], "proven")
        self.assertEqual(self.cloud.services[r.SERVICES[0]]["customAudiences"], [])
        self.assertFalse(self.cloud.preview_channels[r.FRONTS[0]])

    def test_evidence_refuses_stale_stage_and_forged_bound(self):
        self.previewed()
        self.driver.own_active()
        targets, bound = self.driver.evidence_targets("candidate-surface")
        bound["front"] = "another-revision"
        entry = {"tx": self.driver.tx, "phase": "candidate-surface", "status": "passed", "targets": targets, "bound": bound,
                 "observations": {"try_preview": 200, "guides_preview": 200}}
        r.private_write(self.driver.evidence_path, json.dumps(entry) + "\n", append=True)
        with self.assertRaises(r.Refused): self.driver.evidence("candidate-surface")

    def test_promotion_order_audience_and_smoke(self):
        self.proven()
        with mock.patch.object(r.subprocess, "run"):
            with self.assertRaises(r.Refused): self.driver.promote(r.FRONTS[0])
            self.driver.promote(r.SERVICES[0])
            self.driver.promote(r.FRONTS[0])
            self.driver.promote(r.FRONTS[1])
        active = self.cloud.get_object(r.ACTIVE)[0]
        self.assertTrue(all(x["smoke"] == "passed" for x in active["services"].values()))
        self.assertEqual(r.serving(self.cloud.service(r.SERVICES[0])), r.SERVICES[0] + "-new")

    def test_rollback_reverse_order_and_verified_rolls_back(self):
        self.verified()
        self.cloud.calls.clear()
        verdict = self.reload().recover()
        self.assertEqual(verdict["unverifiable"], [])
        order = [c[1] for c in self.cloud.calls if c[0] == "patch" and c[1] in r.SERVICES]
        self.assertEqual(order, list(reversed(r.SERVICES)))
        self.assertIsNone(self.cloud.get_object(r.ACTIVE)[0])
        self.assertEqual(self.cloud.get_object("try-release/history/123-1.json")[0]["outcome"], "rolled-back")

    def test_unknown_third_revision_refuses_all_cloud_patches(self):
        self.promoted()
        self.cloud.services[r.FRONTS[1]]["trafficStatuses"] = [{"revision": "foreign", "percent": 100}]
        self.cloud.calls.clear()
        verdict = self.reload().recover()
        self.assertFalse(verdict["quarantine"])
        self.assertTrue(verdict["unverifiable"])
        self.assertEqual(self.cloud.get_object(r.ACTIVE)[0]["state"], "rollback-incomplete")
        self.assertFalse(any(c[0] in ("patch", "release") for c in self.cloud.calls))

    def test_commit_does_not_mutate_cloud_before_decision(self):
        self.verified()
        self.cloud.calls.clear()
        self.driver.commit()
        mutation = next(i for i, c in enumerate(self.cloud.calls) if c[0] == "put" and c[1] == r.ACTIVE and c[2]["state"] == "committed")
        self.assertFalse(any(c[0] in ("patch", "release", "delete-channel") for c in self.cloud.calls[:mutation]))
        self.assertFalse(any(c[0] in ("patch", "release", "delete-channel") for c in self.cloud.calls[mutation:]))
        self.assertEqual(self.cloud.get_object(r.CURRENT)[0]["tx"], "123-1")
        self.assertIsNone(self.cloud.get_object(r.ACTIVE)[0])

    def test_commit_lost_response_and_failed_bookkeeping_roll_forward(self):
        self.verified()
        self.cloud.fail_write.add(r.CURRENT)
        self.cloud.lost_write = True
        with contextlib.redirect_stderr(io.StringIO()): self.driver.commit()
        self.assertEqual(self.cloud.get_object(r.ACTIVE)[0]["state"], "committed")
        self.cloud.fail_write.clear(); self.cloud.calls.clear()
        result = self.reload().recover()
        self.assertEqual(result["unverifiable"], [])
        self.assertFalse(any(c[0] in ("patch", "release") for c in self.cloud.calls))
        self.assertEqual(self.cloud.get_object(r.CURRENT)[0]["tx"], "123-1")

    def test_commit_loses_cas_to_rollback(self):
        self.verified()
        def race(name, value, generation):
            self.assertEqual(value["state"], "committed")
            other, gen = self.cloud.get_object(name)
            other["state"] = "rolling-back"
            other["writer"] = {"tx": "123-1", "seq": value["writer"]["seq"], "operation": "other"}
            self.cloud.put_object(name, other, gen)
        self.cloud.before_put = race
        with self.assertRaises(r.Contention): self.driver.commit()
        self.assertEqual(self.cloud.get_object(r.ACTIVE)[0]["state"], "rolling-back")
        self.assertIsNone(self.cloud.get_object(r.CURRENT)[0])

    def test_gate_true_no_record_never_closes_one_open_front(self):
        self.cloud.policies[r.FRONTS[1]] = {"bindings": []}
        verdict = self.driver.recover()
        self.assertFalse(verdict["quarantine"])
        self.assertFalse(any(c[0] in ("patch", "release") for c in self.cloud.calls))

    def test_unreadable_gcs_never_treated_as_absence(self):
        self.cloud.fail_read.add(r.ACTIVE)
        result = self.driver.recover()
        self.assertEqual(result["reason"], "state unknown")
        self.assertFalse(result["quarantine"])
        self.assertTrue(result["unverifiable"])
        self.driver.gate = "false"
        self.assertTrue(self.driver.recover()["quarantine"])

    def test_late_patch_is_reapplied_at_most_once(self):
        self.promoted()
        target = r.FRONTS[1]
        count = [0]
        def late():
            if count[0] == 0:
                count[0] += 1
                self.cloud.services[target]["trafficStatuses"] = [{"revision": target + "-new", "percent": 100}]
        self.cloud.after_quiet = late
        self.cloud.calls.clear()
        verdict = self.reload().recover()
        self.assertFalse(verdict["unverifiable"])
        patches = [x for x in self.cloud.calls if x[0] == "patch" and x[1] == target]
        self.assertEqual(len(patches), 2)

    def test_foreign_etag_refuses_compare_then_act(self):
        self.proven()
        original = self.cloud.settle
        seen = [0]
        def race(name):
            seen[0] += 1
            result = original(name)
            if name == r.SERVICES[0] and seen[0] >= 2:
                result["etag"] = "foreign"
            return result
        self.cloud.settle = race
        with self.assertRaises((r.Contention, r.Refused)):
            with mock.patch.object(r.subprocess, "run"): self.driver.promote(r.SERVICES[0])

    def test_unrelated_failure_after_committed_history_preserves_live_release(self):
        self.verified()
        self.driver.commit()
        history_name = "try-release/history/123-1.json"
        history, generation = self.cloud.get_object(history_name)
        history["mode"] = "closed"
        self.cloud.put_object(history_name, history, generation)
        before = copy.deepcopy(self.cloud.services)
        self.cloud.calls.clear()
        verdict = self.reload().recover()
        self.assertFalse(verdict["quarantine"])
        self.assertEqual(verdict["unverifiable"], [])
        self.assertEqual(self.cloud.services, before)
        self.assertFalse(any(c[0] in ("patch", "release") for c in self.cloud.calls))

    def test_unreadable_commit_decision_never_rolls_back_journal(self):
        self.verified()
        self.cloud.fail_write.add(r.CURRENT)
        with contextlib.redirect_stderr(io.StringIO()):
            self.driver.commit()
        self.cloud.fail_read.add(r.ACTIVE)
        self.cloud.calls.clear()
        verdict = self.reload().recover()
        self.assertEqual(verdict["reason"], "commit decision unknown")
        self.assertTrue(verdict["unverifiable"])
        self.assertFalse(verdict["quarantine"])
        self.assertFalse(any(c[0] in ("patch", "release") for c in self.cloud.calls))


if __name__ == "__main__":
    unittest.main()
