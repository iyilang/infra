#!/usr/bin/env python3
"""Pin and recover Try releases. Promotion is owned by a later slice."""
import argparse
import copy
import datetime
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PROJECT = "iyi-lang"
REGION = "us-central1"
BUCKET = "iyi-lang-tfstate"
RUN_BASE = f"https://run.googleapis.com/v2/projects/{PROJECT}/locations/{REGION}/services"
GCS_BASE = f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o"
GCS_UPLOAD = f"https://storage.googleapis.com/upload/storage/v1/b/{BUCKET}/o"
ACTIVE = "try-release/active.json"
CURRENT = "try-release/current.json"
UNPIN_PREFIX = "try-release/unpin/"
SERVICES = ("iyi-try-runner", "iyi-try", "iyi-guides")
FRONTS = ("iyi-try", "iyi-guides")
PROOF = "iyi-try-proof"
TRY_MEMBER = "serviceAccount:iyi-try@iyi-lang.iam.gserviceaccount.com"
DEPLOYER_MEMBER = "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"
REV_TYPE = "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION"
LATEST_TYPE = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
TAG_RE = re.compile(r"t[0-9a-f]{24}\Z", re.ASCII)
TX_RE = re.compile(r"[0-9]+-[0-9]+\Z", re.ASCII)
SCHEMA = "iyi-try-release/v2"
CURRENT_SCHEMA = "iyi-try-release-current/v2"


class Refused(Exception):
    pass


class CloudError(Refused):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class Contention(Refused):
    pass


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def short_revision(value):
    return value.rsplit("/", 1)[-1] if isinstance(value, str) and value else None


def mask(value):
    if not isinstance(value, str) or not value or "\n" in value or "\r" in value:
        raise Refused("invalid sensitive value")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print("::add-mask::" + value, file=sys.stderr, flush=True)


def mask_record(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key in ("tag", "tag_uri", "value") and isinstance(child, str):
                if TAG_RE.fullmatch(child) or child.startswith("https://"):
                    mask(child)
            mask_record(child)
    elif isinstance(value, list):
        for child in value:
            mask_record(child)


def private_json(path, value):
    path = Path(path)
    temp = path.with_name(path.name + "." + secrets.token_hex(6) + ".tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate key")
        value[key] = item
    return value


def read_flag(root):
    try:
        value = json.loads((root / "deploy/try-release.json").read_text(encoding="utf-8"),
                           object_pairs_hook=unique_object)
    except (OSError, ValueError):
        raise Refused("invalid Try release flag") from None
    if not isinstance(value, dict) or set(value) != {"zero_downtime"} or type(value["zero_downtime"]) is not bool:
        raise Refused("invalid Try release flag")
    return value["zero_downtime"]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Cloud:
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect())
        self.token = None
        self.token_at = 0

    def access_token(self):
        if not self.token or time.monotonic() - self.token_at >= 300:
            try:
                result = subprocess.run(["gcloud", "auth", "print-access-token", "--quiet"],
                                        capture_output=True, text=True, check=True, timeout=20)
                token = result.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                raise CloudError("access token unavailable") from None
            if not token or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token):
                raise CloudError("invalid access token")
            self.token, self.token_at = token, time.monotonic()
        return self.token

    def request(self, method, url, body=None):
        headers = {"Accept": "application/json", "Authorization": "Bearer " + self.access_token(),
                   "X-Goog-User-Project": PROJECT}
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=20) as response:
                data = response.read(2 * 1024 * 1024 + 1)
                if len(data) > 2 * 1024 * 1024:
                    raise CloudError("cloud response exceeds limit")
                return dict(response.headers.items()), data
        except urllib.error.HTTPError as error:
            raise CloudError("cloud request failed", error.code) from None
        except (OSError, TimeoutError, urllib.error.URLError):
            raise CloudError("cloud request unavailable") from None

    def json(self, method, url, body=None):
        headers, data = self.request(method, url, body)
        try:
            return json.loads(data), headers
        except (UnicodeError, ValueError):
            raise CloudError("cloud response is not JSON") from None

    def get_object(self, name):
        try:
            headers, data = self.request("GET", GCS_BASE + "/" + urllib.parse.quote(name, safe="") + "?alt=media")
        except CloudError as error:
            if error.status == 404:
                return None, 0
            raise
        generation = next((v for k, v in headers.items() if k.lower() == "x-goog-generation"), None)
        try:
            value = json.loads(data)
        except (UnicodeError, ValueError):
            raise CloudError("object is not JSON") from None
        if not str(generation).isdigit() or not isinstance(value, dict):
            raise CloudError("object metadata or content invalid")
        mask_record(value)
        return value, int(generation)

    def list_objects(self, prefix):
        result, page = [], None
        while True:
            params = {"prefix": prefix}
            if page:
                params["pageToken"] = page
            data, _ = self.json("GET", GCS_BASE + "?" + urllib.parse.urlencode(params))
            items = data.get("items", [])
            if not isinstance(items, list) or any(not isinstance(x, dict) or not isinstance(x.get("name"), str) for x in items):
                raise CloudError("invalid object listing")
            result.extend(x["name"] for x in items)
            page = data.get("nextPageToken")
            if not page:
                return result
            if not isinstance(page, str):
                raise CloudError("invalid object cursor")

    def put_object(self, name, value, generation):
        query = urllib.parse.urlencode({"uploadType": "media", "name": name, "ifGenerationMatch": str(generation)})
        result, _ = self.json("POST", GCS_UPLOAD + "?" + query, value)
        if not str(result.get("generation")).isdigit():
            raise CloudError("object write omitted generation")
        return int(result["generation"])

    def delete_object(self, name, generation):
        url = GCS_BASE + "/" + urllib.parse.quote(name, safe="") + "?" + urllib.parse.urlencode({"ifGenerationMatch": str(generation)})
        try:
            self.request("DELETE", url)
        except CloudError as error:
            if error.status != 404:
                raise

    def service(self, name):
        try:
            value, _ = self.json("GET", RUN_BASE + "/" + name)
        except CloudError as error:
            if error.status == 404:
                return None
            raise
        if not isinstance(value, dict):
            raise CloudError("invalid Cloud Run service")
        return value

    def iam(self, name):
        value, _ = self.json("GET", RUN_BASE + "/" + name + ":getIamPolicy?options.requestedPolicyVersion=3")
        if not valid_policy(value):
            raise CloudError("invalid Cloud Run IAM policy")
        return value

    def patch(self, name, fields, etag):
        if not etag:
            raise Refused("service etag unavailable")
        query = urllib.parse.urlencode({"updateMask": ",".join(fields)})
        operation, _ = self.json("PATCH", RUN_BASE + "/" + name + "?" + query, {"etag": etag, **fields})
        op = operation.get("name")
        if not isinstance(op, str) or not op.startswith(f"projects/{PROJECT}/locations/{REGION}/operations/"):
            raise CloudError("invalid Cloud Run operation")
        return op

    def wait_operation(self, operation):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            result, _ = self.json("GET", "https://run.googleapis.com/v2/" + operation)
            if result.get("done"):
                if result.get("error"):
                    raise CloudError("Cloud Run operation failed")
                return
            time.sleep(1)
        raise CloudError("Cloud Run operation did not finish")

    def settle(self, name):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            service = self.service(name)
            if service is not None and settled(service):
                return service
            time.sleep(1)
        raise CloudError("Cloud Run service did not settle")


def settled(service):
    return (isinstance(service, dict) and service.get("reconciling", False) is False and
            str(service.get("generation", "")) != "" and
            str(service.get("observedGeneration", "")) == str(service.get("generation")))


def ready(service):
    terminal = service.get("terminalCondition")
    return (settled(service) and bool(service.get("uri")) and bool(service.get("latestReadyRevision")) and
            short_revision(service.get("latestReadyRevision")) == short_revision(service.get("latestCreatedRevision")) and
            (terminal is None or (isinstance(terminal, dict) and terminal.get("state") == "CONDITION_SUCCEEDED")))


def valid_policy(policy):
    if not isinstance(policy, dict) or not isinstance(policy.get("bindings", []), list):
        return False
    return all(isinstance(b, dict) and isinstance(b.get("role"), str) and
               isinstance(b.get("members"), list) and all(isinstance(m, str) for m in b["members"])
               for b in policy.get("bindings", []))


def exact_invoker(policy, member):
    if not valid_policy(policy):
        return False
    bindings = policy.get("bindings", [])
    return (len(bindings) == 1 and bindings[0].get("role") == "roles/run.invoker" and
            bindings[0].get("condition") is None and bindings[0].get("members") == [member])


def status_entries(service):
    entries = service.get("trafficStatuses", [])
    if not isinstance(entries, list) or any(not isinstance(x, dict) for x in entries):
        raise Refused("invalid traffic status")
    return entries


def signature(service):
    result = []
    for entry in status_entries(service):
        percent, tag = entry.get("percent", 0), entry.get("tag")
        revision = short_revision(entry.get("revision"))
        if not revision or type(percent) is not int or not 0 <= percent <= 100:
            raise Refused("invalid traffic target")
        if tag and (not isinstance(tag, str) or not TAG_RE.fullmatch(tag)):
            raise Refused("foreign traffic tag")
        if tag:
            mask(tag)
            if entry.get("uri"):
                mask(entry["uri"])
        result.append((revision, percent, tag or None))
    return sorted(result, key=lambda item: (item[0], item[1], item[2] or ""))


def serving(service):
    targets = [(revision, percent) for revision, percent, _ in signature(service) if percent]
    if len(targets) != 1 or targets[0][1] != 100:
        raise Refused("traffic is not a single 100 percent revision")
    return targets[0][0]


def front_state(service, policy):
    if service is None:
        return "ABSENT"
    if service.get("invokerIamDisabled", False) is not False or not valid_policy(policy):
        return "DIVERGENT"
    bindings = policy.get("bindings", [])
    if any(binding.get("condition") is not None for binding in bindings):
        return "DIVERGENT"
    public = [(binding["role"], member) for binding in bindings for member in binding["members"]
              if member in ("allUsers", "allAuthenticatedUsers")]
    if not public:
        return "CLOSED"
    if public != [("roles/run.invoker", "allUsers")] or not ready(service):
        return "DIVERGENT"
    try:
        serving(service)
    except Refused:
        return "DIVERGENT"
    return "OPEN_SINGLE"


def private_service(service, policy, member):
    if service is None or service.get("invokerIamDisabled", False) is not False:
        return False
    if not ready(service) or not exact_invoker(policy, member):
        return False
    try:
        serving(service)
    except Refused:
        return False
    return True


def template_of(service):
    template = copy.deepcopy(service.get("template"))
    if not isinstance(template, dict):
        raise Refused("revision template unavailable")
    template.pop("revision", None)
    def check(value):
        if isinstance(value, dict):
            if "valueSource" in value:
                raise Refused("secret references in revision template")
            for child in value.values():
                check(child)
        elif isinstance(value, list):
            for child in value:
                check(child)
    check(template)
    return template


def image_of(template):
    containers = template.get("containers")
    if not isinstance(containers, list) or len(containers) != 1 or not isinstance(containers[0], dict):
        raise Refused("revision container unavailable")
    image = containers[0].get("image")
    if not isinstance(image, str) or not re.search(r"@sha256:[0-9a-f]{64}\Z", image):
        raise Refused("revision image is not a digest")
    return image


def revision_target(revision):
    return {"type": REV_TYPE, "revision": revision, "percent": 100}


def latest_target():
    return {"type": LATEST_TYPE, "percent": 100}


def desired_fields(service, fields):
    for key, value in fields.items():
        if key == "traffic":
            if service.get("traffic") != value:
                return False
            if value == [latest_target()]:
                latest = short_revision(service.get("latestReadyRevision"))
                if not latest or signature(service) != [(latest, 100, None)]:
                    return False
            elif signature(service) != [(value[0]["revision"], 100, None)]:
                return False
        elif service.get(key, []) != value:
            return False
    return True


def verdict(quarantine=False, reason="ok", problems=None):
    return {"quarantine": quarantine, "reason": reason, "unverifiable": problems or []}


class Rollout:
    def __init__(self, cloud, env=None, root=None):
        self.cloud = cloud
        self.env = dict(os.environ if env is None else env)
        self.root = Path(root) if root else Path(__file__).resolve().parent.parent
        self.enabled = read_flag(self.root)
        self.tx = self.env.get("GITHUB_RUN_ID", "") + "-" + self.env.get("GITHUB_RUN_ATTEMPT", "")
        self.sha = self.env.get("GITHUB_SHA", "")
        self.gate = self.env.get("IYI_TRY_PUBLIC", "")
        self.ready = self.env.get("TF_VAR_try_accounts_ready", "false") == "true"
        self.record, self.generation = None, 0

    def authorize(self):
        if (self.env.get("GITHUB_ACTIONS") != "true" or self.env.get("GITHUB_REPOSITORY") != "iyilang/infra" or
                self.env.get("GITHUB_EVENT_NAME") != "push" or self.env.get("GITHUB_REF") != "refs/heads/main" or
                self.env.get("IYI_PROJECT_ID") != PROJECT or not TX_RE.fullmatch(self.tx) or
                not re.fullmatch(r"[0-9a-f]{40}", self.sha)):
            raise Refused("main push authorization required")

    def gate_value(self):
        if self.gate not in ("true", "false"):
            raise Refused("public gate is unknown")
        return self.gate == "true"

    def fronts(self):
        result = []
        for name in FRONTS:
            service = self.cloud.service(name)
            result.append(front_state(service, self.cloud.iam(name) if service is not None else None))
        return result

    def classify(self):
        if not self.ready:
            return "disabled", False
        gate = self.gate_value()
        if not self.enabled or not gate:
            return "closed", True
        fronts = self.fronts()
        if all(state in ("CLOSED", "ABSENT") for state in fronts):
            return "closed", True
        active, _ = self.cloud.get_object(ACTIVE)
        if active is not None:
            raise Refused("active release requires reconciliation")
        if self.unpin_names():
            raise Refused("unpin requires reconciliation")
        if fronts != ["OPEN_SINGLE", "OPEN_SINGLE"]:
            return "closed", True
        runner = self.cloud.service(SERVICES[0])
        proof = self.cloud.service(PROOF)
        if (not private_service(runner, self.cloud.iam(SERVICES[0]) if runner else None, TRY_MEMBER) or
                not private_service(proof, self.cloud.iam(PROOF) if proof else None, DEPLOYER_MEMBER)):
            return "closed", True
        if any(tag for name in SERVICES + (PROOF,) for _, _, tag in signature(self.cloud.service(name))):
            return "closed", True
        if runner.get("customAudiences", []) or proof.get("customAudiences", []):
            return "closed", True
        return "zero-downtime", False

    def load_active(self, required=True):
        record, generation = self.cloud.get_object(ACTIVE)
        if record is None:
            self.record, self.generation = None, 0
            if required:
                raise Refused("no active release")
            return None
        if (record.get("schema") != SCHEMA or not TX_RE.fullmatch(str(record.get("tx", ""))) or
                not isinstance(record.get("services"), dict) or set(record["services"]) != set(SERVICES) or
                not isinstance(record.get("events"), list)):
            raise Refused("active release is malformed")
        self.record, self.generation = record, generation
        return record

    def own_active(self):
        record = self.load_active()
        if record.get("tx") != self.tx or record.get("sha") != self.sha:
            raise Refused("active release belongs to another run")
        return record

    def write_cas(self, name, value, generation):
        previous = value.get("writer", {})
        value["writer"] = {"tx": self.tx, "seq": int(previous.get("seq", 0)) + 1,
                           "operation": secrets.token_hex(16)}
        try:
            return self.cloud.put_object(name, value, generation)
        except CloudError as error:
            if error.status is not None:
                raise
            actual, actual_generation = self.cloud.get_object(name)
            if actual != value or actual.get("writer") != value["writer"]:
                raise Contention("release record contention") from None
            return actual_generation

    def save(self):
        self.record["updated_at"] = now()
        self.generation = self.write_cas(ACTIVE, self.record, self.generation)

    def intent(self, step, service, fields, etag):
        event = {"seq": len(self.record["events"]) + 1, "step": step, "service": service,
                 "status": "intent", "etag_before": etag, "fields": copy.deepcopy(fields), "at": now()}
        self.record["events"].append(event)
        self.save()
        return event

    def patch(self, name, fields, step, expected):
        service = self.cloud.settle(name)
        etag = expected.get("etag")
        if not etag or service.get("etag") != etag:
            raise Contention("Cloud Run service changed before mutation")
        event = self.intent(step, name, fields, etag)
        operation = self.cloud.patch(name, fields, etag)
        self.cloud.wait_operation(operation)
        updated = self.cloud.settle(name)
        if not desired_fields(updated, fields):
            raise Refused("Cloud Run write did not reach desired state")
        event["status"] = "done"
        self.save()
        return updated

    def snapshot(self, name, service, current):
        revision = serving(service)
        existing = current.get("services", {}).get(name) if current else None
        if isinstance(existing, dict) and short_revision(existing.get("revision")) == revision:
            template = template_of({"template": existing.get("template")})
            image = image_of(template)
            if image != existing.get("image"):
                raise Refused("stored image differs from template")
            return {"revision": revision, "image": image, "template": template}
        if not ready(service) or short_revision(service.get("latestCreatedRevision")) != revision:
            raise Refused("cannot adopt a non-latest serving revision")
        template = template_of(service)
        return {"revision": revision, "image": image_of(template), "template": template}

    def begin(self):
        if not self.ready:
            return
        if self.classify()[0] != "zero-downtime":
            raise Refused("release cannot be pinned")
        current, current_gen = self.cloud.get_object(CURRENT)
        if current is not None and (current.get("schema") != CURRENT_SCHEMA or not isinstance(current.get("services"), dict)):
            raise Refused("current release is malformed")
        records, observed = {}, {}
        for name in SERVICES:
            service = self.cloud.service(name)
            previous = self.snapshot(name, service, current)
            observed[name] = service
            records[name] = {"previous": previous,
                             "observed": {"latest_created": short_revision(service.get("latestCreatedRevision")),
                                          "serving": previous["revision"], "moved_by_apply": False},
                             "candidate": None, "incidental": [], "status": "none", "rollback": {"status": "none"}}
        proof = self.cloud.service(PROOF)
        proof_template = template_of(proof)
        self.record = {"schema": SCHEMA, "tx": self.tx, "sha": self.sha, "state": "planned",
                       "created_at": now(), "updated_at": now(), "services": records,
                       "runner_audience": None,
                       "proof": {"revision": short_revision(proof.get("latestReadyRevision")),
                                 "image": image_of(proof_template), "status": "none"},
                       "events": [], "writer": {"tx": self.tx, "seq": 0}, "current_after": None}
        self.generation = 0
        self.save()
        adopted = {"schema": CURRENT_SCHEMA, "kind": "adopted", "tx": self.tx, "sha": self.sha,
                   "services": {name: copy.deepcopy(records[name]["previous"]) for name in SERVICES}}
        if current is None or current.get("services") != adopted["services"]:
            self.write_cas(CURRENT, adopted, current_gen)
        for name in SERVICES:
            target = records[name]["previous"]["revision"]
            service = self.cloud.settle(name)
            if serving(service) != target or service.get("etag") != observed[name].get("etag"):
                raise Contention("serving revision changed before pin")
            if not desired_fields(service, {"traffic": [revision_target(target)]}):
                self.patch(name, {"traffic": [revision_target(target)]}, "pin", service)

    def history(self, outcome):
        name = "try-release/history/" + self.record["tx"] + ".json"
        value = copy.deepcopy(self.record)
        value["outcome"] = outcome
        existing, _ = self.cloud.get_object(name)
        if existing is None:
            self.cloud.put_object(name, value, 0)
        elif existing != value:
            raise Contention("history record contention")
        self.cloud.delete_object(ACTIVE, self.generation)
        self.record, self.generation = None, 0

    def bookkeeping(self):
        if self.record.get("state") != "committed" or not isinstance(self.record.get("current_after"), dict):
            raise Refused("commit decision is missing")
        target = self.record["current_after"]
        if (target.get("schema") != CURRENT_SCHEMA or target.get("kind") != "committed" or
                target.get("tx") != self.record["tx"] or not isinstance(target.get("services"), dict) or
                set(target["services"]) != set(SERVICES)):
            raise Refused("committed current record is malformed")
        current, generation = self.cloud.get_object(CURRENT)
        if current != target:
            previous = {name: self.record["services"][name]["previous"] for name in SERVICES}
            if current is not None and current.get("services") != previous:
                raise Contention("current release changed before bookkeeping")
            self.cloud.put_object(CURRENT, target, generation)
        self.history("committed")

    def validate_rollback(self, name, service, item):
        previous = item.get("previous")
        if not isinstance(previous, dict) or not short_revision(previous.get("revision")):
            raise Refused("previous revision missing")
        candidate = item.get("candidate")
        candidates = {previous["revision"]}
        if isinstance(candidate, dict) and candidate.get("revision"):
            candidates.add(candidate["revision"])
        incidental = item.get("incidental", [])
        if not isinstance(incidental, list) or any(not isinstance(x, str) for x in incidental):
            raise Refused("invalid incidental revisions")
        for revision, percent, tag in signature(service):
            if revision not in candidates and (percent or revision not in incidental):
                raise Refused("unknown third revision")
            if tag and (not isinstance(candidate, dict) or tag != candidate.get("tag") or revision != candidate.get("revision")):
                raise Refused("unknown traffic tag")
        serving(service)
        if name == SERVICES[0]:
            audiences = service.get("customAudiences", [])
            saved = self.record.get("runner_audience")
            allowed = saved.get("value") if isinstance(saved, dict) else None
            if audiences not in ([], [allowed] if allowed else []):
                raise Refused("unknown runner audience")

    def recover_active(self):
        if self.record.get("state") == "committed":
            self.bookkeeping()
            return verdict(reason="committed bookkeeping completed")
        history_name = "try-release/history/" + self.record["tx"] + ".json"
        recorded, _ = self.cloud.get_object(history_name)
        if recorded is not None:
            outcome = recorded.get("outcome")
            expected = copy.deepcopy(self.record)
            expected["outcome"] = outcome
            if outcome not in ("rolled-back", "superseded") or recorded != expected:
                raise Contention("release history differs from active release")
            self.cloud.delete_object(ACTIVE, self.generation)
            self.record, self.generation = None, 0
            return verdict(reason="rollback completed" if outcome == "rolled-back" else "superseded bookkeeping completed")
        if self.record.get("state") not in ("planned", "staged", "releasing", "rolling-back", "rollback-incomplete"):
            raise Refused("unknown release state")
        services = {}
        try:
            for name in SERVICES:
                service = self.cloud.settle(name)
                self.validate_rollback(name, service, self.record["services"][name])
                services[name] = service
            proof = self.cloud.service(PROOF)
            if proof is None or not private_service(proof, self.cloud.iam(PROOF), DEPLOYER_MEMBER):
                raise Refused("proof service is not private and ready")
            if any(tag for _, _, tag in signature(proof)) or proof.get("customAudiences", []):
                raise Refused("unknown proof service state")
        except (Refused, CloudError) as error:
            self.record["state"] = "rollback-incomplete"
            self.save()
            return verdict(False, "rollback unverifiable", [str(error)])
        self.record["state"] = "rolling-back"
        self.save()
        problems = []
        for name in reversed(SERVICES):
            try:
                service = self.cloud.settle(name)
                item = self.record["services"][name]
                self.validate_rollback(name, service, item)
                fields = {"traffic": [revision_target(item["previous"]["revision"])]}
                if not desired_fields(service, fields):
                    self.patch(name, fields, "rollback", service)
                if name == SERVICES[0]:
                    service = self.cloud.settle(name)
                    self.validate_rollback(name, service, item)
                    if service.get("customAudiences", []):
                        self.patch(name, {"customAudiences": []}, "rollback-audience", service)
                item["rollback"]["status"] = "done"
                self.save()
            except (CloudError, Refused) as error:
                problems.append(name + ": " + str(error))
                break
        if problems:
            self.record["state"] = "rollback-incomplete"
            self.save()
            quarantine = not self.gate_value()
            if not quarantine:
                try:
                    observations = {}
                    for service_name in SERVICES:
                        service = self.cloud.settle(service_name)
                        entry = self.record["services"][service_name]
                        self.validate_rollback(service_name, service, entry)
                        observations[service_name] = serving(service)
                    quarantine = any(
                        observations[service_name] != self.record["services"][service_name]["previous"]["revision"]
                        and self.record["services"][service_name]["status"] != "smoked"
                        for service_name in SERVICES
                    )
                except (CloudError, Refused):
                    quarantine = False
            return verdict(quarantine, "rollback incomplete", problems)
        self.history("rolled-back")
        return verdict(reason="rollback completed")

    def recover(self, job=False):
        if not self.ready:
            return verdict(reason="disabled")
        self.gate_value()
        record = self.load_active(False)
        if record:
            if record.get("tx") != self.tx or record.get("sha") != self.sha:
                raise Refused("active release belongs to another run")
            committed = record.get("state") == "committed"
            result = self.recover_active()
            if not result["unverifiable"] and (not self.gate_value() or (not committed and not self.enabled)):
                result["quarantine"] = True
            return result
        history, _ = self.cloud.get_object("try-release/history/" + self.tx + ".json")
        if history and history.get("outcome") == "committed":
            return verdict(reason="release already committed")
        mode = self.env.get("IYI_TRY_MODE", "")
        if mode not in ("", "closed", "zero-downtime", "disabled"):
            raise Refused("release mode is unknown")
        return verdict(mode == "closed" or not self.enabled or not self.gate_value(), "no active release")

    def unpin_names(self):
        names = self.cloud.list_objects(UNPIN_PREFIX)
        for name in names:
            tx = name[len(UNPIN_PREFIX):-5] if name.startswith(UNPIN_PREFIX) and name.endswith(".json") else ""
            if not TX_RE.fullmatch(tx):
                raise Refused("invalid unpin intent object")
        return names

    def reconcile_unpins(self):
        remaining = []
        for name in self.unpin_names():
            item, generation = self.cloud.get_object(name)
            if item is None:
                continue
            if (item.get("schema") != "iyi-try-unpin/v1" or
                    name != UNPIN_PREFIX + str(item.get("tx")) + ".json" or not isinstance(item.get("steps"), list)):
                raise Refused("invalid unpin intent")
            complete = True
            for step in item["steps"]:
                if (not isinstance(step, dict) or step.get("service") not in SERVICES or
                        step.get("fields") not in ({"traffic": [latest_target()]}, {"customAudiences": []}) or
                        ("customAudiences" in step["fields"] and step["service"] != SERVICES[0])):
                    raise Refused("invalid unpin step")
                service = self.cloud.service(step["service"])
                if service is None or not settled(service) or not desired_fields(service, step["fields"]):
                    complete = False
            if complete and all(x in ("CLOSED", "ABSENT") for x in self.fronts()):
                self.cloud.delete_object(name, generation)
            else:
                remaining.append(name)
        return remaining

    def reconcile(self):
        if not self.ready:
            return verdict(reason="disabled")
        self.gate_value()
        pending = self.reconcile_unpins()
        record = self.load_active(False)
        result = self.recover_active() if record else verdict(reason="no active release")
        if pending and not result["unverifiable"]:
            return verdict(True, "incomplete unpin requires closed convergence")
        return result

    def validate_unpin_service(self, name, service, active):
        if not settled(service):
            raise Refused("service is not settled")
        candidate = active["services"][name].get("candidate") if active else None
        for revision, _, tag in signature(service):
            if tag and (not isinstance(candidate, dict) or candidate.get("revision") != revision or
                        candidate.get("tag") != tag):
                raise Refused("unknown traffic tag")
        if name == SERVICES[0] and service.get("customAudiences", []):
            saved = active.get("runner_audience") if active else None
            value = saved.get("value") if isinstance(saved, dict) else None
            if not value or service["customAudiences"] != [value]:
                raise Refused("unknown runner audience")

    def unpin(self):
        if not self.ready:
            return
        if any(x not in ("CLOSED", "ABSENT") for x in self.fronts()):
            raise Refused("both fronts must be closed before unpin")
        active = self.load_active(False)
        if active and active.get("state") == "committed":
            self.bookkeeping()
            active = None
        plans, expected_etags = [], {}
        for name in SERVICES:
            service = self.cloud.service(name)
            if service is None:
                continue
            self.validate_unpin_service(name, service, active)
            if not status_entries(service) and short_revision(service.get("latestReadyRevision")):
                raise Refused("ready service has no observed traffic")
            expected_etags[name] = service.get("etag")
            if status_entries(service) and not desired_fields(service, {"traffic": [latest_target()]}):
                plans.append((name, {"traffic": [latest_target()]}))
            if name == SERVICES[0] and service.get("customAudiences", []):
                plans.append((name, {"customAudiences": []}))
        # This short-lived CAS object is the durable intent when closed mode has no active release.
        name = UNPIN_PREFIX + self.tx + ".json"
        existing, generation = self.cloud.get_object(name)
        if existing is not None:
            raise Refused("this run already has an incomplete unpin")
        pending = {"schema": "iyi-try-unpin/v1", "tx": self.tx, "steps": [], "writer": {"tx": self.tx, "seq": 0}}
        if plans:
            generation = self.write_cas(name, pending, 0)
        for service_name, fields in plans:
            if any(x not in ("CLOSED", "ABSENT") for x in self.fronts()):
                raise Refused("front opened during unpin")
            service = self.cloud.settle(service_name)
            if not service.get("etag") or service["etag"] != expected_etags[service_name]:
                raise Contention("Cloud Run service changed since unpin preflight")
            self.validate_unpin_service(service_name, service, active)
            step = {"service": service_name, "fields": fields, "etag_before": service["etag"], "status": "intent"}
            pending["steps"].append(step)
            generation = self.write_cas(name, pending, generation)
            operation = self.cloud.patch(service_name, fields, service["etag"])
            self.cloud.wait_operation(operation)
            updated = self.cloud.settle(service_name)
            if not desired_fields(updated, fields):
                raise Refused("unpin write did not reach desired state")
            expected_etags[service_name] = updated.get("etag")
            step["status"] = "done"
            generation = self.write_cas(name, pending, generation)
        if plans:
            self.cloud.delete_object(name, generation)
        if self.reconcile_unpins():
            raise Refused("previous unpin remains incomplete")
        if active:
            self.history("superseded")

    def status(self):
        active, _ = self.cloud.get_object(ACTIVE)
        current, _ = self.cloud.get_object(CURRENT)
        result = {"active": active.get("tx") if active else None, "state": active.get("state") if active else None,
                  "current": current.get("tx") if current else None, "services": {}}
        for name in SERVICES + (PROOF,):
            service = self.cloud.service(name)
            if service is None:
                result["services"][name] = None
                continue
            try:
                live = serving(service)
            except Refused:
                live = None
            result["services"][name] = {"serving": live,
                "current": (current or {}).get("services", {}).get(name, {}).get("revision"),
                "tags": sum(bool(x.get("tag")) for x in status_entries(service)),
                "audiences": len(service.get("customAudiences", []))}
        return result


def main(argv=None, *, cloud=None, env=None, root=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("classify", "begin", "unpin"):
        sub.add_parser(name)
    reconcile = sub.add_parser("reconcile")
    reconcile.add_argument("--verdict")
    recovery = sub.add_parser("recover")
    recovery.add_argument("--verdict", required=True)
    recovery.add_argument("--job", action="store_true")
    status = sub.add_parser("status")
    status.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = None
    try:
        rollout = Rollout(Cloud() if cloud is None else cloud, env, root)
        if args.command not in ("classify", "status"):
            rollout.authorize()
        if args.command == "classify":
            mode, quarantine = rollout.classify()
            path = rollout.env.get("GITHUB_OUTPUT")
            if not path:
                raise Refused("GITHUB_OUTPUT is unavailable")
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(f"mode={mode}\nquarantine={'true' if quarantine else 'false'}\n")
            print("release mode:", mode)
        elif args.command == "begin":
            rollout.begin()
        elif args.command == "unpin":
            rollout.unpin()
        elif args.command in ("recover", "reconcile"):
            result = rollout.recover(args.job) if args.command == "recover" else rollout.reconcile()
            if args.verdict:
                private_json(args.verdict, result)
            else:
                print(json.dumps(result, sort_keys=True))
            if result["unverifiable"]:
                return 1
        elif args.command == "status":
            print(json.dumps(rollout.status(), sort_keys=True, indent=None if args.json else 2))
        return 0
    except (Refused, OSError, ValueError, KeyError, TypeError) as error:
        if args.command in ("recover", "reconcile") and args.verdict and result is None:
            try:
                private_json(args.verdict, verdict(False, "state unknown", ["recovery failed"]))
            except OSError:
                pass
        print("release refused:", str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
