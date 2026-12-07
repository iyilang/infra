#!/usr/bin/env python3
"""Measure rollout behavior on non-production services.

The epoch in terraform/locals.tf admits one measurement. Retry an incomplete
run by changing IYI_PROBE_EPOCH in a follow-up PR while the flag is enabled.
"""
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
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
OWNER = "iyilang.dev/try-measure-owner"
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


def target_epoch(root=None):
    text = ((ROOT if root is None else root) / "terraform/locals.tf").read_text(encoding="utf-8")
    values = []
    for name in (INTERNAL, PUBLIC):
        definitions = re.findall(rf"(?m)^\s*{name}\s*=\s*\{{([^\n]*)$", text)
        found = re.findall(r'\bIYI_PROBE_EPOCH\s*=\s*"([A-Za-z0-9._-]+)"', definitions[0]) if len(definitions) == 1 else []
        if len(found) != 1:
            raise MeasurementError(f"{name} epoch is missing or ambiguous")
        values.append(found[0])
    if values[0] != values[1]:
        raise MeasurementError("probe target epochs do not match")
    return values[0]


def owner_id():
    run = os.environ.get("GITHUB_RUN_ID", "0")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    if not re.fullmatch(r"[0-9]+", run, re.ASCII) or not re.fullmatch(r"[0-9]+", attempt, re.ASCII):
        raise MeasurementError("invalid run identity")
    return f"{run}-{attempt}"


def annotations(service):
    value = service.get("annotations") or {}
    if not isinstance(value, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in value.items()):
        raise MeasurementError("invalid service annotations")
    return value


def live_epoch(service):
    template = service.get("template") or {}
    containers = template.get("containers", []) if isinstance(template, dict) else []
    if not isinstance(containers, list):
        raise MeasurementError("invalid probe template")
    entries = []
    for container in containers:
        env = container.get("env", []) if isinstance(container, dict) else None
        if not isinstance(env, list):
            raise MeasurementError("invalid probe environment")
        entries.extend(item for item in env if isinstance(item, dict) and item.get("name") == "IYI_PROBE_EPOCH")
    if len(entries) > 1 or (entries and not isinstance(entries[0].get("value"), str)):
        raise MeasurementError("probe epoch is ambiguous")
    return entries[0]["value"] if entries else None


def epoch_needs_measurement(service, target, owner):
    marker = annotations(service).get(OWNER)
    if marker and marker != owner:
        raise MeasurementError("foreign measurement owner")
    return live_epoch(service) != target


def require_allowed(name):
    if name not in ALLOWED:
        raise MeasurementError("service is outside the measurement allowlist")


def require_operation(operation):
    prefix = f"projects/{rollout.PROJECT}/locations/{rollout.REGION}/operations/"
    if not isinstance(operation, str) or not operation.startswith(prefix):
        raise MeasurementError("invalid Cloud Run operation")


class Cloud:
    """Keep every service operation behind the same fixed allowlist."""
    def __init__(self, cloud=None):
        self.cloud = cloud if cloud is not None else rollout.Cloud()

    @staticmethod
    def call(operation, permission, function, *args):
        try:
            return function(*args)
        except rollout.CloudError as error:
            status = error.status if type(error.status) is int and 100 <= error.status <= 599 else None
            message = f"{operation}: HTTP {status if status is not None else 'unknown'}"
            if status == 403:
                message += f"; requires {permission}"
            print(message, file=sys.stderr)
            safe = rollout.CloudError(message, status)
            safe.operation, safe.permission = operation, permission
            raise safe from None

    def service(self, name):
        require_allowed(name)
        return self.call(f"GET service {name}", "run.services.get", self.cloud.service, name)

    def settle(self, name):
        require_allowed(name)
        return self.call(f"GET service {name}", "run.services.get", self.cloud.settle, name)

    def patch(self, name, fields, etag):
        require_allowed(name)
        if not fields or set(fields) - {"traffic", "customAudiences", "annotations"}:
            raise MeasurementError("unsupported service mutation")
        if not isinstance(etag, str) or not etag:
            raise MeasurementError("service etag unavailable")
        operation, permission = f"PATCH service {name}", "run.services.update"
        if not isinstance(self.cloud, rollout.Cloud):
            return self.call(operation, permission, self.cloud.patch, name, fields, etag)
        # The release writer has a different service and field allowlist.
        query = urllib.parse.urlencode({"updateMask": ",".join(fields)})
        response, _ = self.call(operation, permission, self.cloud.json, "PATCH",
                                f"{rollout.RUN_BASE}/{name}?{query}", {"etag": etag, **fields})
        result = response.get("name") if isinstance(response, dict) else None
        require_operation(result)
        return result

    def wait_operation(self, operation):
        return self.call("GET Cloud Run operation", "run.operations.get", self.cloud.wait_operation, operation)

    def stale_write(self, name, fields, etag):
        try:
            operation = self.patch(name, fields, etag)
            if not hasattr(self.cloud, "json"):
                self.wait_operation(operation)
                return False, "stale etag write was accepted"
            require_operation(operation)
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                result, _ = self.call("GET Cloud Run operation", "run.operations.get", self.cloud.json,
                                      "GET", "https://run.googleapis.com/v2/" + operation)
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
    if (matches[0].get("mode") != "managed" or matches[0].get("type") != "google_cloud_run_v2_service" or
            matches[0].get("name") != "services" or matches[0].get("index") != INTERNAL):
        return False, "internal probe plan identity does not match its address"
    change = matches[0].get("change") or {}
    before_value, after_value = change.get("before") or {}, change.get("after") or {}
    before, after = before_value.get("traffic"), after_value.get("traffic")
    unknown = (change.get("after_unknown") or {}).get("traffic", False)
    if (change.get("actions") != ["update"] or not isinstance(before, list) or len(before) != 1 or
            not isinstance(before[0], dict) or before != after or not plan_known(unknown) or
            before[0].get("type") != REVISION or revision(before[0].get("revision")) != old_revision or
            before[0].get("percent") != 100 or before[0].get("tag") or
            not before_value.get("template") or not after_value.get("template") or
            before_value["template"] == after_value["template"]):
        return False, "plan did not preserve known pinned traffic during a template change"
    return True, "plan preserves known pinned traffic during a template change"


def observed_new_revision(old, before_latest, service):
    created = revision(service.get("latestCreatedRevision"))
    ready_value = service.get("latestReadyRevision")
    ready = revision(ready_value) if ready_value else "not reported"
    entries = statuses(service)
    old_percent = sum(item.get("percent", 0) for item in entries if revision(item.get("revision")) == old)
    new_percent = sum(item.get("percent", 0) for item in entries if revision(item.get("revision")) == created)
    passed = (same_traffic(targets(service), [pinned(old)]) and created != before_latest and
              created != old and old_percent == 100 and new_percent == 0)
    return passed, (f"old {old_percent}%, new {new_percent}%; latestCreated={created}; "
                    f"latestReady={ready}; candidate readiness not measured")


def http_status(url, token=None, path="/health"):
    if not isinstance(url, str) or not URL.fullmatch(url):
        raise MeasurementError("invalid Cloud Run URL")
    headers = {"Cache-Control": "no-cache"}
    if token is not None:
        if not token or "\n" in token or "\r" in token:
            raise MeasurementError("missing identity token")
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url + path, headers=headers)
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
    return http_status(url, path="/public/_probe/health")


def mask(value):
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print("::add-mask::" + value, flush=True)


def output(**values):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as target:
            for key, value in values.items():
                if "\n" in str(value) or "\r" in str(value):
                    raise MeasurementError("invalid step output")
                target.write(f"{key}={value}\n")


def initial_report():
    return {f"M{i}": ({"result": "UNMEASURED", "detail": "measurement did not complete"} if i in (1, 6) else
                      {"result": "NOT_REPEATED", "detail": "settled before this run"}) for i in range(1, 7)}


class Measurement:
    def __init__(self, cloud, state_path, report_path):
        self.cloud = cloud
        self.state_path = Path(state_path)
        self.report_path = Path(report_path)
        self.owner = owner_id()
        self.tag = "m" + hashlib.sha256(self.owner.encode()).hexdigest()[:24]
        self.probe_audience = "https://try-measure.invalid/" + self.owner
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
        result = passed if isinstance(passed, str) else ("PASS" if passed else "FAIL")
        self.report[name] = {"result": result, "detail": detail}
        self.write_json(self.report_path, self.report)

    def mark_touched(self, name):
        require_allowed(name)
        if self.state is not None and name not in self.state.setdefault("touched", []):
            self.state["touched"].append(name)
            self.save_state()

    def claim(self, name):
        service = self.cloud.settle(name)
        marker = annotations(service).get(OWNER)
        if marker and marker != self.owner:
            raise MeasurementError("foreign measurement owner")
        if marker == self.owner:
            return service
        require_clean(service)
        fields = dict(annotations(service))
        fields[OWNER] = self.owner
        self.mark_touched(name)
        operation = self.cloud.patch(name, {"annotations": fields}, service.get("etag"))
        self.cloud.wait_operation(operation)
        service = self.cloud.settle(name)
        if annotations(service).get(OWNER) != self.owner:
            raise MeasurementError("ownership marker did not converge")
        return service

    def update(self, name, fields):
        service = self.cloud.settle(name)
        if not isinstance(service, dict) or not service.get("etag") or annotations(service).get(OWNER) != self.owner:
            raise MeasurementError("measurement ownership is absent")
        self.check_owned_state(name, service)
        self.mark_touched(name)
        operation = self.cloud.patch(name, fields, service["etag"])
        self.cloud.wait_operation(operation)
        result = self.cloud.settle(name)
        if annotations(result).get(OWNER) != self.owner:
            raise MeasurementError("measurement ownership changed")
        if "traffic" in fields and not same_traffic(targets(result), fields["traffic"]):
            raise MeasurementError("traffic write did not converge")
        if "customAudiences" in fields and audiences(result) != fields["customAudiences"]:
            raise MeasurementError("audience write did not converge")
        return result

    def pin(self):
        if self.state_path.exists():
            raise MeasurementError("measurement state already exists")
        services = {name: self.cloud.settle(name) for name in (INTERNAL, PUBLIC, PROOF)}
        for service in services.values():
            marker = annotations(service).get(OWNER)
            if marker and marker != self.owner:
                raise MeasurementError("foreign measurement owner")
        revisions = {name: require_clean(service) for name, service in services.items()}
        before_latest = revision(services[INTERNAL].get("latestCreatedRevision"))
        if not same_traffic(targets(services[PUBLIC]), [latest()]):
            raise MeasurementError("public probe must remain on LATEST")
        proof_url = services[PROOF].get("uri")
        if not isinstance(proof_url, str) or not URL.fullmatch(proof_url):
            raise MeasurementError("invalid proof URL")
        self.state = {"touched": [], "revisions": revisions, "before_latest": before_latest,
                      "proof_url": proof_url, "tag": self.tag, "probe_audience": self.probe_audience}
        self.save_state()
        self.write_json(self.report_path, self.report)
        output(run="true", old=revisions[INTERNAL], before_latest=before_latest, public_old=revisions[PUBLIC])
        self.claim(INTERNAL)
        self.update(INTERNAL, {"traffic": [pinned(revisions[INTERNAL])]})

    def perturb(self, plan_path):
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
        old = self.state["revisions"][INTERNAL]
        ok, detail = plan_measurement(plan, old)
        self.state["plan_ok"] = ok
        self.save_state()
        if not ok:
            self.record("M1", False, detail)
            output(plan_ok="false", tagged="false")
            return
        output(plan_ok="true", tagged="false")

    def tagged_url(self, service, expected_revision, expected_percent):
        matches = [entry for entry in statuses(service) if entry.get("tag") == self.tag]
        if (len(matches) != 1 or revision(matches[0].get("revision")) != expected_revision or
                matches[0].get("percent", 0) != expected_percent):
            raise MeasurementError("tag did not resolve to the expected revision and percentage")
        uri = matches[0].get("uri")
        if not isinstance(uri, str) or not URL.fullmatch(uri):
            raise MeasurementError("invalid tag URL")
        mask(uri)
        return uri

    def observe(self, old, before_latest, plan_ok, tagged):
        try:
            if plan_ok == "false":
                self.record("M1", False, "the saved plan did not preserve known pinned traffic during a template change")
            elif plan_ok == "true":
                try:
                    service = self.cloud.settle(INTERNAL)
                    passed, detail = observed_new_revision(revision(old), revision(before_latest), service)
                    self.record("M1", passed, detail)
                except rollout.CloudError as error:
                    self.record("M1", "UNMEASURED", str(error))
            if tagged == "true":
                service = self.cloud.settle(INTERNAL)
                removed = all(item.get("tag") != self.tag for item in targets(service) + statuses(service))
                self.record("M2", removed, "post-plan tag removed by apply" if removed else "post-plan tag survived apply")
            try:
                public = self.cloud.settle(PUBLIC)
                current = require_clean(public)
                previous_value = os.environ.get("IYI_MEASURE_PUBLIC_OLD") or (self.state or {}).get("revisions", {}).get(PUBLIC)
                previous = revision(previous_value) if previous_value else None
                latest_created = revision(public.get("latestCreatedRevision"))
                if annotations(public).get(OWNER) not in (None, "", self.owner):
                    self.record("M6", "UNMEASURED", "public probe ownership is foreign")
                elif not same_traffic(targets(public), [latest()]):
                    self.record("M6", "UNMEASURED", "public probe is not configured for LATEST")
                elif not previous or previous == latest_created or current != latest_created:
                    self.record("M6", "UNMEASURED", "public service exposed no distinct serving candidate revision")
                else:
                    self.state = self.state or {"touched": []}
                    self.state["public_previous"] = previous
                    self.state["public_latest"] = latest_created
                    self.save_state()
            except rollout.CloudError as error:
                self.record("M6", "UNMEASURED", str(error))
        finally:
            errors = self.restore()
            if errors:
                raise MeasurementError("initial restore failed: " + "; ".join(errors))

    def measure_internal(self):
        service = self.claim(INTERNAL)
        require_clean(service)
        stale_etag = service.get("etag")
        before = revision(service.get("latestCreatedRevision"))
        service = self.update(INTERNAL, {"customAudiences": [self.probe_audience]})
        after = revision(service.get("latestCreatedRevision"))
        self.record("M4", before == after, "latestCreatedRevision unchanged" if before == after else "latestCreatedRevision changed")
        if service.get("etag") == stale_etag:
            self.record("M3", "INCONCLUSIVE", "etag did not rotate after the audience change")
        else:
            rejected, detail = self.cloud.stale_write(INTERNAL, {"customAudiences": []}, stale_etag)
            self.record("M3", rejected, detail)
        self.update(INTERNAL, {"customAudiences": []})

    def measure_public(self):
        claimed = False
        try:
            previous = (self.state or {}).get("public_previous")
            expected_latest = (self.state or {}).get("public_latest")
            if not previous or not expected_latest:
                if self.report["M6"]["result"] != "UNMEASURED" or self.report["M6"]["detail"] == "measurement did not complete":
                    self.record("M6", "UNMEASURED", "no distinct public revision was observed before restore")
                return
            claimed = True
            public = self.claim(PUBLIC)
            current = require_clean(public)
            if (not same_traffic(targets(public), [latest()]) or current != expected_latest or previous == current or
                    revision(public.get("latestCreatedRevision")) != expected_latest or
                    revision(public.get("latestReadyRevision")) != current):
                self.record("M6", "UNMEASURED", "public service no longer serves the observed latest revision")
                return
            public = self.update(PUBLIC, {"traffic": [latest(), pinned(previous, 0, self.tag)]})
            public_tag = self.tagged_url(public, previous, 0)
            first = probe_status(public_tag)
            self.update(PUBLIC, {"traffic": [latest()]})
            removed = probe_status(public_tag)
            for _ in range(5):
                if removed == 404:
                    break
                time.sleep(1)
                removed = probe_status(public_tag)
            self.record("M6", first == 200 and removed == 404, f"zero-percent revision health HTTP {first}; after tag removal HTTP {removed}")
        except rollout.CloudError as error:
            self.record("M6", "UNMEASURED", str(error))
        finally:
            if claimed and PUBLIC in (self.state or {}).get("touched", []):
                try:
                    self.restore_one(PUBLIC)
                except Exception as error:
                    detail = str(error) if isinstance(error, (MeasurementError, rollout.CloudError)) else type(error).__name__
                    self.record("M6", "FAIL", f"{PUBLIC}: cleanup residual: {detail}")
                    raise MeasurementError(f"{PUBLIC}: cleanup residual: {detail}") from error

    def prepare(self):
        proof = self.claim(PROOF)
        proof_rev = require_clean(proof)
        proof_url = proof.get("uri")
        if not isinstance(proof_url, str) or not URL.fullmatch(proof_url):
            raise MeasurementError("invalid proof URL")
        traffic = copy.deepcopy(targets(proof))
        traffic[0]["tag"] = self.tag
        proof = self.update(PROOF, {"traffic": traffic})
        tag_url = self.tagged_url(proof, proof_rev, 100)
        self.state = self.state or {"touched": []}
        self.state["proof_tag_url"] = tag_url
        self.save_state()
        mask(proof_url)
        return proof_url, tag_url

    def measure(self, service_token, tag_token):
        if not service_token or not tag_token:
            raise MeasurementError("identity tokens are unavailable")
        tag_url = self.state["proof_tag_url"]
        before = [http_status(tag_url, tag_token), http_status(tag_url, service_token), http_status(tag_url)]
        self.update(PROOF, {"customAudiences": [tag_url]})
        after = [http_status(tag_url, tag_token), http_status(tag_url, service_token), http_status(tag_url)]
        passed = before[0] in (401, 403) and before[1:] == [200, 403] and after == [200, 200, 403]
        self.record("M5", passed, f"tag/service/anonymous HTTP before: {before}; after custom audience: {after}")

    def owned_audience(self, name, service):
        actual = audiences(service)
        if not actual:
            return False
        if name == INTERNAL:
            return actual == [self.probe_audience]
        if name != PROOF:
            return False
        tagged_uri = next((item.get("uri") for item in statuses(service) if item.get("tag") == self.tag), None)
        base = service.get("uri")
        derived = "https://" + self.tag + "---" + base.removeprefix("https://") if isinstance(base, str) and URL.fullmatch(base) else None
        return len(actual) == 1 and actual[0] in (tagged_uri, derived)

    def check_owned_state(self, name, service):
        if any(item.get("tag") not in (None, "", self.tag) for item in targets(service) + statuses(service)):
            raise MeasurementError("foreign tag")
        if audiences(service) and not self.owned_audience(name, service):
            raise MeasurementError("foreign audience")

    def restore_one(self, name):
        for attempt in range(3):
            service = self.cloud.settle(name)
            marker = annotations(service).get(OWNER)
            if marker and marker != self.owner:
                raise MeasurementError("foreign measurement owner")
            self.check_owned_state(name, service)
            tagged = any(item.get("tag") == self.tag for item in targets(service) + statuses(service))
            if marker != self.owner and not tagged and not self.owned_audience(name, service):
                return
            current = targets(service)
            if name in PROBES:
                desired = [latest()]
            else:
                desired = []
                for entry in current:
                    item = copy.deepcopy(entry)
                    if item.get("tag") == self.tag:
                        item.pop("tag", None)
                        if item.get("percent", 0) == 0:
                            continue
                    desired.append(item)
            fields = {}
            if not same_traffic(current, desired):
                fields["traffic"] = desired
            if audiences(service):
                fields["customAudiences"] = []
            if marker == self.owner:
                remaining = dict(annotations(service))
                remaining.pop(OWNER)
                fields["annotations"] = remaining
            if not fields:
                return
            try:
                operation = self.cloud.patch(name, fields, service.get("etag"))
                self.cloud.wait_operation(operation)
            except rollout.CloudError as error:
                if error.status in (409, 412) and attempt < 2:
                    continue
                raise
            after = self.cloud.settle(name)
            if annotations(after).get(OWNER) or audiences(after) or any(item.get("tag") for item in targets(after) + statuses(after)):
                raise MeasurementError("restore did not converge")
            if name in PROBES and (not same_traffic(targets(after), [latest()]) or
                                   serving_revision(after) != revision(after.get("latestReadyRevision"))):
                raise MeasurementError("LATEST is not serving the latest ready revision")
            return
        raise MeasurementError("restore conflicted")

    def restore(self, timeout=45):
        errors = []
        deadline = time.monotonic() + timeout

        def expire(signum, frame):
            raise TimeoutError("cleanup deadline")

        previous = signal.signal(signal.SIGALRM, expire)
        signal.setitimer(signal.ITIMER_REAL, timeout)
        try:
            for name in (PROOF, PUBLIC, INTERNAL):
                if time.monotonic() >= deadline:
                    errors.append(f"{name}: cleanup deadline")
                    continue
                try:
                    self.restore_one(name)
                except Exception as error:
                    detail = str(error) if isinstance(error, MeasurementError) else type(error).__name__
                    errors.append(f"{name}: {detail}")
            return errors
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    def finish(self, expect_results=True):
        errors = self.restore()
        failures = [name for name in ("M1", "M6")
                    if self.report[name]["result"] != "PASS"] if expect_results else []
        for item in os.environ.get("IYI_MEASURE_STEP_OUTCOMES", "").split(","):
            name, _, outcome = item.partition(":")
            if outcome == "failure":
                failures.append(name)
        self.report["restore"] = {"result": "FAIL" if errors else "PASS",
                                  "detail": "; ".join(errors) if errors else "no residual owned tags, audiences, or markers"}
        self.write_json(self.report_path, self.report)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as target:
                target.write("## Try platform measurements\n\n| Measurement | Result | Observation |\n|---|---|---|\n")
                for name in ("M1", "M2", "M3", "M4", "M5", "M6", "restore"):
                    result = self.report[name]
                    target.write(f"| {name} | {result['result']} | {result['detail']} |\n")
        if errors or failures:
            raise MeasurementError(f"measurement verdict: failed {', '.join(failures) or 'none'}; residual {', '.join(errors) or 'none'}")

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
                    raise MeasurementError("cleanup failed: " + "; ".join(errors))


def interrupted(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    raise InterruptedError(f"signal {signum}")


def main():
    phases = ("pin", "perturb", "observe", "measure_internal", "measure_public", "prepare", "measure", "restore", "finish", "report")
    if len(sys.argv) != 2 or sys.argv[1] not in phases:
        raise MeasurementError("expected one measurement phase")
    phase = sys.argv[1]
    if phase not in ("restore", "finish", "report") and not enabled():
        raise MeasurementError("measurement gate is disabled")
    temp = Path(os.environ["RUNNER_TEMP"])
    driver = Measurement(Cloud(), temp / "iyi-try-measure-state.json", temp / "iyi-try-measure-results.json")
    previous = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        if phase == "pin":
            probes = {name: driver.cloud.settle(name) for name in (INTERNAL, PUBLIC)}
            target = target_epoch()
            pending = {name: live_epoch(service) != target for name, service in probes.items()}
            if not all(pending.values()):
                output(run="false")
                if any(pending.values()):
                    print("Measurement skipped: partial probe epoch state; Terraform will reconcile it.")
                else:
                    print("Measurement skipped: both probe epochs have already been consumed.")
                return
            output(run="true")
            for service in probes.values():
                epoch_needs_measurement(service, target, driver.owner)
            marker = annotations(driver.cloud.settle(PROOF)).get(OWNER)
            if marker and marker != driver.owner:
                raise MeasurementError(f"{PROOF}: foreign measurement owner")
            driver.run("pin")
        elif phase == "perturb":
            driver.run(phase, temp / "iyi-plan.json")
        elif phase == "observe":
            driver.run(phase, os.environ.get("IYI_MEASURE_OLD", ""), os.environ.get("IYI_MEASURE_LATEST", ""),
                       os.environ.get("IYI_MEASURE_PLAN_OK", ""), os.environ.get("IYI_MEASURE_TAGGED", ""))
        elif phase == "prepare":
            service_url, tag_url = driver.run(phase)
            output(service=service_url, tag=tag_url)
        elif phase == "measure":
            driver.run(phase, os.environ.get("IYI_MEASURE_SERVICE_TOKEN"), os.environ.get("IYI_MEASURE_TAG_TOKEN"))
        elif phase == "restore":
            errors = driver.restore()
            if errors:
                raise MeasurementError("cleanup failed: " + "; ".join(errors))
        elif phase == "finish":
            driver.finish(os.environ.get("IYI_MEASURE_EXPECT_RESULTS") == "true")
        elif phase == "report":
            driver.write_json(driver.report_path, driver.report)
        else:
            driver.run(phase)
    except BaseException as error:
        if isinstance(error, rollout.CloudError):
            print("UNMEASURED: " + str(error), file=sys.stderr)
        errors = driver.restore()
        if errors:
            print("cleanup residual: " + "; ".join(errors), file=sys.stderr)
        raise
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"measurement failed: {error}", file=sys.stderr)
        sys.exit(1)
