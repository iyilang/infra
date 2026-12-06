#!/usr/bin/env python3
"""Measure Cloud Run behavior on the two probes and the private proof service."""
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("try_rollout", ROOT / "scripts/try-rollout.py")
rollout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rollout)

INTERNAL = "iyi-probe-internal"
PUBLIC = "iyi-probe-public"
PROOF = "iyi-try-proof"
ALLOWED = frozenset((INTERNAL, PUBLIC, PROOF))
PROBES = (INTERNAL, PUBLIC)
REVISION = rollout.REV_TYPE
LATEST = rollout.LATEST_TYPE
URL = re.compile(r"https://[a-z0-9][a-z0-9.-]*\.run\.app\Z", re.ASCII)


class MeasurementError(Exception):
    pass


def object_without_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise MeasurementError("duplicate gate key")
        result[key] = value
    return result


def enabled(root=None):
    path = (ROOT if root is None else root) / "deploy/try-measure.json"
    if not path.exists():
        return False
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=object_without_duplicates)
    except (OSError, UnicodeError, ValueError) as error:
        raise MeasurementError("invalid measurement gate") from error
    if not isinstance(value, dict) or set(value) != {"run"} or type(value["run"]) is not bool:
        raise MeasurementError("invalid measurement gate")
    return value["run"]


def require_allowed(name):
    if name not in ALLOWED:
        raise MeasurementError("service is outside the measurement allowlist")


class Cloud:
    """Keep every service operation behind the same fixed allowlist."""
    def __init__(self, cloud=None):
        self.cloud = cloud or rollout.Cloud()

    def service(self, name):
        require_allowed(name)
        return self.cloud.service(name)

    def settle(self, name):
        require_allowed(name)
        return self.cloud.settle(name)
    def revisions(self, name):
        require_allowed(name)
        if hasattr(self.cloud, "revisions"):
            return self.cloud.revisions(name)
        prefix = f"projects/{rollout.PROJECT}/locations/{rollout.REGION}/services/{name}/revisions/"
        result, page = [], None
        while True:
            query = {"pageSize": "100"}
            if page:
                query["pageToken"] = page
            value, _ = self.cloud.json("GET", rollout.RUN_BASE + "/" + name +
                                       "/revisions?" + urllib.parse.urlencode(query))
            entries = value.get("revisions", [])
            if not isinstance(entries, list):
                raise MeasurementError("invalid revision list")
            for item in entries:
                full_name = item.get("name", "") if isinstance(item, dict) else ""
                conditions = item.get("conditions", []) if isinstance(item, dict) else []
                if (full_name.startswith(prefix) and isinstance(conditions, list) and
                        any(isinstance(condition, dict) and condition.get("type") == "Ready" and
                            condition.get("state") == "CONDITION_SUCCEEDED" for condition in conditions)):
                    result.append(revision(full_name))
            page = value.get("nextPageToken")
            if not page:
                return result
            if not isinstance(page, str):
                raise MeasurementError("invalid revision page token")


    def patch(self, name, fields, etag):
        require_allowed(name)
        if not fields or set(fields) - {"traffic", "customAudiences"}:
            raise MeasurementError("unsupported service mutation")
        return self.cloud.patch(name, fields, etag)

    def wait_operation(self, operation):
        return self.cloud.wait_operation(operation)

    def stale_write(self, name, fields, etag):
        try:
            operation = self.patch(name, fields, etag)
            if not hasattr(self.cloud, "json"):
                self.cloud.wait_operation(operation)
                return False, "stale etag write was accepted"
            prefix = f"projects/{rollout.PROJECT}/locations/{rollout.REGION}/operations/"
            if not isinstance(operation, str) or not operation.startswith(prefix):
                raise MeasurementError("invalid Cloud Run operation")
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                result, _ = self.cloud.json("GET", "https://run.googleapis.com/v2/" + operation)
                if result.get("done"):
                    error = result.get("error")
                    if not error:
                        return False, "stale etag write was accepted"
                    code = error.get("code") if isinstance(error, dict) else None
                    return code == 10, f"stale etag operation error code: {code}"
                time.sleep(1)
            raise MeasurementError("stale etag operation did not finish")
        except rollout.CloudError as error:
            return error.status in (409, 412), f"stale etag HTTP status: {error.status}"


def revision(value):
    value = rollout.short_revision(value)
    if not value or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", value, re.ASCII):
        raise MeasurementError("invalid revision")
    return value


def targets(service):
    value = service.get("traffic")
    if not isinstance(value, list) or not value or any(not isinstance(x, dict) for x in value):
        raise MeasurementError("invalid traffic targets")
    return value


def statuses(service):
    value = service.get("trafficStatuses")
    if not isinstance(value, list) or not value or any(not isinstance(x, dict) for x in value):
        raise MeasurementError("invalid traffic statuses")
    return value


def audiences(service):
    value = service.get("customAudiences") or []
    if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
        raise MeasurementError("invalid custom audiences")
    return value


def serving_revision(service):
    entries = statuses(service)
    serving = [entry for entry in entries if entry.get("percent", 0) == 100 and not entry.get("tag")]
    if len(serving) != 1 or any(entry.get("tag") or
                                (entry is not serving[0] and entry.get("percent", 0) != 0)
                                for entry in entries):
        raise MeasurementError("service is not serving one untagged revision")
    return revision(serving[0].get("revision"))


def require_clean(service):
    if not isinstance(service, dict) or not service.get("etag") or audiences(service):
        raise MeasurementError("service is missing, unsettled, or has custom audiences")
    if any(target.get("tag") for target in targets(service)):
        raise MeasurementError("service has a traffic tag")
    current = serving_revision(service)
    if len(targets(service)) != 1 or targets(service)[0].get("percent", 0) != 100:
        raise MeasurementError("service does not have one traffic target")
    return current


def pinned(rev, percent=100, tag=None):
    value = {"type": REVISION, "revision": rev, "percent": percent}
    if tag:
        value["tag"] = tag
    return value


def latest():
    return {"type": LATEST, "percent": 100}


def same_traffic(actual, expected):
    def canonical(entries):
        return sorted((entry.get("type"), rollout.short_revision(entry.get("revision")) or "",
                       entry.get("percent", 0), entry.get("tag") or "") for entry in entries)
    return canonical(actual) == canonical(expected)


def plan_known(value):
    if value is None or value is False:
        return True
    if isinstance(value, list):
        return all(plan_known(item) for item in value)
    if isinstance(value, dict):
        return all(plan_known(item) for item in value.values())
    return False


def plan_measurement(plan, old_revision):
    changes = plan.get("resource_changes", []) if isinstance(plan, dict) else []
    address = 'google_cloud_run_v2_service.services["iyi-probe-internal"]'
    matches = [item for item in changes if isinstance(item, dict) and item.get("address") == address]
    if len(matches) != 1:
        return False, "internal probe is absent or duplicated in the plan"
    change = matches[0].get("change") or {}
    before = (change.get("before") or {}).get("traffic")
    after = (change.get("after") or {}).get("traffic")
    unknown = (change.get("after_unknown") or {}).get("traffic", False)
    if (change.get("actions") != ["update"] or not isinstance(before, list) or len(before) != 1 or
            before != after or not plan_known(unknown) or
            before[0].get("type") != REVISION or revision(before[0].get("revision")) != old_revision or
            before[0].get("percent") != 100 or before[0].get("tag")):
        return False, "plan did not preserve known pinned traffic during a template update"
    return True, "plan preserves known pinned traffic during a template update"


def http_status(url, token=None):
    if not isinstance(url, str) or not URL.fullmatch(url):
        raise MeasurementError("invalid Cloud Run URL")
    headers = {"Cache-Control": "no-cache"}
    if token is not None:
        if not token or "\n" in token or "\r" in token:
            raise MeasurementError("missing identity token")
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url + "/health", headers=headers)
    opener = urllib.request.build_opener(rollout.NoRedirect())
    try:
        with opener.open(request, timeout=20) as response:
            return response.status
    except urllib.error.HTTPError as error:
        code = error.code
        error.close()
        return code
    except (OSError, TimeoutError, urllib.error.URLError):
        return None


def probe_status(url):
    if not isinstance(url, str) or not URL.fullmatch(url):
        raise MeasurementError("invalid probe URL")
    request = urllib.request.Request(url + "/public/_probe/health", headers={"Cache-Control": "no-cache"})
    opener = urllib.request.build_opener(rollout.NoRedirect())
    try:
        with opener.open(request, timeout=20) as response:
            return response.status
    except urllib.error.HTTPError as error:
        code = error.code
        error.close()
        return code
    except (OSError, TimeoutError, urllib.error.URLError):
        return None


def mask(value):
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print("::add-mask::" + value, flush=True)


def initial_report():
    return {f"M{i}": {"result": "UNMEASURED", "detail": "measurement did not complete"} for i in range(1, 7)}


class Measurement:
    def __init__(self, cloud, state_path, report_path):
        self.cloud = cloud
        self.state_path = Path(state_path)
        self.report_path = Path(report_path)
        self.state = None
        self.report = initial_report()
        if self.state_path.exists():
            self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
        if self.report_path.exists():
            self.report = json.loads(self.report_path.read_text(encoding="utf-8"))

    @staticmethod
    def write_json(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)

    def save_state(self):
        self.write_json(self.state_path, self.state)

    def record(self, name, passed, detail):
        self.report[name] = {"result": "PASS" if passed else "FAIL", "detail": detail}
        self.write_json(self.report_path, self.report)

    def mark_touched(self, name):
        require_allowed(name)
        if name not in self.state["touched"]:
            self.state["touched"].append(name)
            self.save_state()

    def update(self, name, fields):
        service = self.cloud.settle(name)
        if not isinstance(service, dict) or not service.get("etag"):
            raise MeasurementError("service etag unavailable")
        self.mark_touched(name)
        operation = self.cloud.patch(name, fields, service["etag"])
        self.cloud.wait_operation(operation)
        result = self.cloud.settle(name)
        if "traffic" in fields and not same_traffic(targets(result), fields["traffic"]):
            raise MeasurementError("traffic write did not converge")
        if "customAudiences" in fields and audiences(result) != fields["customAudiences"]:
            raise MeasurementError("audience write did not converge")
        return result

    def pin(self):
        if self.state_path.exists():
            raise MeasurementError("measurement state already exists")
        services = {name: self.cloud.settle(name) for name in (INTERNAL, PUBLIC, PROOF)}
        revisions = {name: require_clean(service) for name, service in services.items()}
        proof_url = services[PROOF].get("uri")
        if not isinstance(proof_url, str) or not URL.fullmatch(proof_url):
            raise MeasurementError("invalid proof URL")
        tag = "m" + secrets.token_hex(12)
        self.state = {"touched": [], "revisions": revisions, "proof_traffic": targets(services[PROOF]),
                      "proof_url": proof_url, "tag": tag, "probe_audience": proof_url + "/measure"}
        self.save_state()
        self.write_json(self.report_path, self.report)
        for name in PROBES:
            self.update(name, {"traffic": [pinned(revisions[name])]})

    def perturb(self, plan_path):
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
        old = self.state["revisions"][INTERNAL]
        ok, detail = plan_measurement(plan, old)
        self.state["plan_ok"] = ok
        self.save_state()
        if not ok:
            self.record("M1", False, detail)
            raise MeasurementError("internal probe plan is unsuitable")
        tagged = self.update(INTERNAL, {"traffic": [pinned(old, 100, self.state["tag"])]})
        self.tagged_url(tagged, old, 100)

    def tagged_url(self, service, expected_revision, expected_percent):
        matches = [entry for entry in statuses(service) if entry.get("tag") == self.state["tag"]]
        if (len(matches) != 1 or revision(matches[0].get("revision")) != expected_revision or
                matches[0].get("percent", 0) != expected_percent):
            raise MeasurementError("tag did not resolve to the expected revision and percentage")
        uri = matches[0].get("uri")
        if not isinstance(uri, str) or not URL.fullmatch(uri):
            raise MeasurementError("invalid tag URL")
        mask(uri)
        return uri

    def prepare(self):
        old = self.state["revisions"][INTERNAL]
        service = self.cloud.settle(INTERNAL)
        created = revision(service.get("latestCreatedRevision"))
        traffic = statuses(service)
        old_percent = sum(entry.get("percent", 0) for entry in traffic if revision(entry.get("revision")) == old)
        new_percent = sum(entry.get("percent", 0) for entry in traffic if revision(entry.get("revision")) == created)
        ok = bool(self.state.get("plan_ok")) and created != old and old_percent == 100 and new_percent == 0
        self.record("M1", ok, f"plan preserved pinned traffic; old revision {old_percent}%, new revision {new_percent}%" if created != old else "no new revision was created")
        tag_removed = all(entry.get("tag") != self.state["tag"] for entry in traffic) and all(
            entry.get("tag") != self.state["tag"] for entry in targets(service))
        self.record("M2", tag_removed, "post-plan tag removed by apply" if tag_removed else "post-plan tag survived apply")

        stale_etag = service.get("etag")
        before = revision(service.get("latestCreatedRevision"))
        service = self.update(INTERNAL, {"customAudiences": [self.state["probe_audience"]]})
        after = revision(service.get("latestCreatedRevision"))
        self.record("M4", before == after, "latestCreatedRevision unchanged" if before == after else "latestCreatedRevision changed")
        rejected, detail = self.cloud.stale_write(INTERNAL, {"customAudiences": []}, stale_etag)
        self.record("M3", rejected, detail)
        self.update(INTERNAL, {"customAudiences": []})

        old_public = self.state["revisions"][PUBLIC]
        other = next((item for item in self.cloud.revisions(PUBLIC) if item != old_public), None)
        if other is None:
            self.record("M6", False, "no other ready public probe revision exists")
        else:
            public = self.update(PUBLIC, {"traffic": [pinned(old_public), pinned(other, 0, self.state["tag"])]})
            public_tag = self.tagged_url(public, other, 0)
            first = probe_status(public_tag)
            self.update(PUBLIC, {"traffic": [pinned(old_public)]})
            removed = probe_status(public_tag)
            for _ in range(5):
                if removed == 404:
                    break
                time.sleep(1)
                removed = probe_status(public_tag)
            self.record("M6", first == 200 and removed == 404, f"zero-percent revision health HTTP {first}; after tag removal HTTP {removed}")

        proof = self.cloud.settle(PROOF)
        require_clean(proof)
        proof_rev = self.state["revisions"][PROOF]
        if serving_revision(proof) != proof_rev:
            raise MeasurementError("proof revision changed during measurement")
        proof = self.update(PROOF, {"traffic": [pinned(proof_rev, 100, self.state["tag"])]})
        tag_url = self.tagged_url(proof, proof_rev, 100)
        self.state["proof_tag_url"] = tag_url
        self.save_state()
        mask(self.state["proof_url"])
        return self.state["proof_url"], tag_url

    def measure(self, service_token, tag_token):
        if not service_token or not tag_token:
            raise MeasurementError("identity tokens are unavailable")
        tag_url = self.state["proof_tag_url"]
        before = [http_status(tag_url, tag_token), http_status(tag_url, service_token), http_status(tag_url)]
        self.update(PROOF, {"customAudiences": [tag_url]})
        after = [http_status(tag_url, tag_token), http_status(tag_url, service_token), http_status(tag_url)]
        passed = before[0] in (401, 403) and before[1:] == [200, 403] and after == [200, 200, 403]
        self.record("M5", passed, f"tag/service/anonymous HTTP before: {before}; after custom audience: {after}")

    def restore(self):
        if not self.state:
            return []
        errors = []
        for name in reversed(self.state.get("touched", [])):
            try:
                require_allowed(name)
                service = self.cloud.settle(name)
                own_tag = self.state["tag"]
                if any(entry.get("tag") not in (None, "", own_tag) for entry in targets(service) + statuses(service)):
                    raise MeasurementError("foreign tag appeared")
                allowed_audiences = ([], [self.state["probe_audience"]], [self.state.get("proof_tag_url")])
                if audiences(service) not in allowed_audiences:
                    raise MeasurementError("foreign audience appeared")
                desired = self.state["proof_traffic"] if name == PROOF else [latest()]
                fields = {}
                if not same_traffic(targets(service), desired):
                    fields["traffic"] = desired
                if audiences(service):
                    fields["customAudiences"] = []
                if fields:
                    service = self.update(name, fields)
                if not same_traffic(targets(service), desired) or audiences(service):
                    raise MeasurementError("restore did not converge")
                if any(entry.get("tag") for entry in statuses(service)):
                    raise MeasurementError("restore left a tag")
                if name in PROBES and serving_revision(service) != revision(service.get("latestReadyRevision")):
                    raise MeasurementError("LATEST is not serving the latest ready revision")
            except Exception as error:
                errors.append(f"{name}: {type(error).__name__}")
        return errors

    def finish(self):
        errors = self.restore()
        detail = "; ".join(errors) if errors else (
            "probes restored to LATEST; proof tags and audiences removed"
            if self.state and self.state.get("touched") else "no measurement writes were started")
        self.report["restore"] = {"result": "FAIL" if errors else "PASS", "detail": detail}
        self.write_json(self.report_path, self.report)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as output:
                output.write("## Try platform measurements\n\n| Measurement | Result | Observation |\n|---|---|---|\n")
                for name in ("M1", "M2", "M3", "M4", "M5", "M6", "restore"):
                    result = self.report[name]
                    output.write(f"| {name} | {result['result']} | {result['detail']} |\n")
        if errors:
            raise MeasurementError("one or more services could not be restored")

    def run(self, phase, *args):
        succeeded = False
        try:
            result = getattr(self, phase)(*args)
            succeeded = True
            return result
        finally:
            if not succeeded or phase == "measure":
                errors = self.restore()
                if errors:
                    raise MeasurementError("one or more services could not be restored")


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("gate", "pin", "perturb", "prepare", "measure", "finish"):
        raise MeasurementError("expected one measurement phase")
    phase = sys.argv[1]
    if phase == "gate":
        active = enabled()
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"run={'true' if active else 'false'}\n")
        return
    # Cleanup must remain possible if the gate becomes unreadable after a write.
    if phase != "finish" and not enabled():
        raise MeasurementError("measurement gate is disabled")
    temp = Path(os.environ["RUNNER_TEMP"])
    driver = Measurement(Cloud(), temp / "iyi-try-measure-state.json", temp / "iyi-try-measure-results.json")
    if phase == "perturb":
        driver.run(phase, temp / "iyi-plan.json")
    elif phase == "prepare":
        service_url, tag_url = driver.run(phase)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"service={service_url}\ntag={tag_url}\n")
    elif phase == "measure":
        driver.run(phase, os.environ.get("IYI_MEASURE_SERVICE_TOKEN"), os.environ.get("IYI_MEASURE_TAG_TOKEN"))
    elif phase == "finish":
        driver.finish()
    else:
        driver.run(phase)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"measurement failed: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)
