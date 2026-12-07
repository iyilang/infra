#!/usr/bin/env python3
"""Stage, release, and recover Try and Guides revisions."""
import argparse
import copy
import datetime
import json
import os
from pathlib import Path
import re
import secrets
import signal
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
RESTORE_STEPS = ("rollback-proof-template", "rollback-proof-traffic")
KEYS = ("etag", "generation", "observedGeneration", "traffic", "trafficStatuses", "template", "customAudiences")
TRY_SERVICE_ACCOUNT = "iyi-try@iyi-lang.iam.gserviceaccount.com"
TRY_MEMBER = "serviceAccount:" + TRY_SERVICE_ACCOUNT
DEPLOYER_MEMBER = "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"
REV_TYPE = "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION"
LATEST_TYPE = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
TAG_RE = re.compile(r"t[0-9a-f]{24}\Z", re.ASCII)
TX_RE = re.compile(r"[0-9]+-[0-9]+\Z", re.ASCII)
SCHEMA = "iyi-try-release/v2"
CURRENT_SCHEMA = "iyi-try-release-current/v2"
MAX_WRITER_SEQ = (1 << 63) - 1
EVENT_SHAPES = {
    "pin": (SERVICES, "traffic"),
    "tag": (SERVICES, "traffic"),
    "promote": (SERVICES, "traffic"),
    "rollback": (SERVICES, "traffic"),
    "audience": ((SERVICES[0],), "customAudiences"),
    "remove-audience": ((SERVICES[0],), "customAudiences"),
    "rollback-audience": ((SERVICES[0],), "customAudiences"),
    "proof-template": ((PROOF,), "template"),
    "proof-route": ((PROOF,), "traffic"),
    "rollback-proof-template": ((PROOF,), "template"),
    "rollback-proof-traffic": ((PROOF,), "traffic"),
}


class Refused(Exception):
    pass

class Cancelled(Refused):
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
            value = json.loads(data, object_pairs_hook=unique_object)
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
        allowed = {"traffic"}
        if name == SERVICES[0]:
            allowed.add("customAudiences")
        if name == PROOF:
            allowed.add("template")
        if name not in SERVICES + (PROOF,) or not fields or set(fields) - allowed:
            raise Refused("Cloud Run write is outside the release allowlist")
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

    def terminal(self, name):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            service = self.service(name)
            if service is not None and terminal_state(service):
                return service
            time.sleep(1)
        raise CloudError("Cloud Run service did not reach a terminal state")


def settled(service):
    return (isinstance(service, dict) and service.get("reconciling", False) is False and
            str(service.get("generation", "")) != "" and
            str(service.get("observedGeneration", "")) == str(service.get("generation")))

def terminal_state(service):
    if not isinstance(service, dict) or service.get("reconciling", False) is not False:
        return False
    generation = str(service.get("generation", ""))
    observed = str(service.get("observedGeneration", ""))
    if not re.fullmatch(r"[0-9]+", generation):
        return False
    condition = service.get("terminalCondition")
    return (observed == generation or
            (re.fullmatch(r"[0-9]+", observed) is not None and int(observed) < int(generation) and
             isinstance(condition, dict) and condition.get("state") == "CONDITION_FAILED"))



def ready(service):
    terminal = service.get("terminalCondition")
    return (settled(service) and bool(service.get("uri")) and bool(service.get("latestReadyRevision")) and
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


def validate_template(template):
    if not isinstance(template, dict):
        raise Refused("revision template unavailable")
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


def template_of(service):
    template = copy.deepcopy(service.get("template"))
    if not isinstance(template, dict):
        raise Refused("revision template unavailable")
    template.pop("revision", None)
    validate_template(template)
    return template


def image_of(template):
    containers = template.get("containers")
    if not isinstance(containers, list) or len(containers) != 1 or not isinstance(containers[0], dict):
        raise Refused("revision container unavailable")
    image = containers[0].get("image")
    if not isinstance(image, str) or not re.search(r"@sha256:[0-9a-f]{64}\Z", image):
        raise Refused("revision image is not a digest")
    return image


def validate_template_environment(template):
    for container in template["containers"]:
        env = container.get("env", [])
        if (not isinstance(env, list) or
                any(not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or
                    not entry["name"] or ("value" in entry and not isinstance(entry["value"], str))
                    for entry in env)):
            raise Refused("active release template environment is malformed")


def revision_target(revision, percent=100, tag=None):
    result = {"type": REV_TYPE, "revision": revision, "percent": percent}
    if tag:
        result["tag"] = tag
    return result


def latest_target():
    return {"type": LATEST_TYPE, "percent": 100}


def desired_fields(service, fields):
    for key, value in fields.items():
        if key == "traffic":
            def normalise(target):
                return (target.get("type"), short_revision(target.get("revision")),
                        target.get("percent", 0), target.get("tag") or None)
            actual = service.get("traffic")
            if not isinstance(actual, list) or sorted(map(normalise, actual), key=str) != sorted(map(normalise, value), key=str):
                return False
            if value == [latest_target()]:
                latest = short_revision(service.get("latestReadyRevision"))
                expected = [(latest, 100, None)]
            else:
                expected = [(short_revision(target.get("revision")), target.get("percent", 0),
                             target.get("tag") or None) for target in value]
            observed = [item for item in signature(service) if item[1] or item[2]]
            if sorted(observed, key=str) != sorted(expected, key=str):
                return False
        elif key == "template":
            if template_of(service) != template_of({"template": value}):
                return False
        elif service.get(key, []) != value:
            return False
    return True


def never_ready_runner(service):
    """A newly created runner whose first reconciliation failed. It has served nothing."""
    condition = service.get("terminalCondition") if isinstance(service, dict) else None
    return (isinstance(service, dict) and service.get("reconciling", False) is False and
            re.fullmatch(r"[1-9][0-9]*", str(service.get("generation", ""))) is not None and
            service.get("observedGeneration") in (None, "") and
            not service.get("uri") and not service.get("latestReadyRevision") and
            service.get("trafficStatuses", []) == [] and service.get("customAudiences", []) == [] and
            service.get("traffic", []) in ([], [latest_target()]) and
            isinstance(condition, dict) and condition.get("state") == "CONDITION_FAILED")


def verdict(quarantine=False, reason="ok", problems=None):
    return {"quarantine": quarantine, "reason": reason, "unverifiable": problems or []}

def validate_active_record(record):
    """Refuse malformed persisted state before a recovery path can write anything."""
    def fields(value, *required):
        if not isinstance(value, dict) or not all(key in value for key in required):
            raise Refused("active release is malformed")

    def exact(value, *required, optional=()):
        fields(value, *required)
        if any(key not in required and key not in optional for key in value):
            raise Refused("active release contains unknown fields")

    def text(value):
        return isinstance(value, str) and bool(value)

    def saved_template(value):
        validate_template(value)
        image = image_of(value)
        validate_template_environment(value)
        return image

    def revision(value):
        fields(value, "revision", "image", "template")
        if not text(value["revision"]) or saved_template(value["template"]) != value["image"]:
            raise Refused("active release revision is malformed")

    def traffic(value):
        if not isinstance(value, list):
            raise Refused("active release traffic is malformed")
        for target in value:
            fields(target, "type")
            kind = target["type"]
            if (kind not in (REV_TYPE, LATEST_TYPE) or
                    (kind == REV_TYPE and not text(target.get("revision"))) or
                    ("percent" in target and (type(target["percent"]) is not int or
                                              not 0 <= target["percent"] <= 100)) or
                    ("tag" in target and
                     (not isinstance(target["tag"], str) or not TAG_RE.fullmatch(target["tag"])))):
                raise Refused("active release traffic target is malformed")

    exact(record, "schema", "tx", "sha", "state", "created_at", "updated_at", "services",
           "policies", "runner_audience", "post_apply_captured", "proof", "events", "writer", "current_after")
    if (record["schema"] != SCHEMA or not isinstance(record["tx"], str) or
            not TX_RE.fullmatch(record["tx"]) or not isinstance(record["sha"], str) or
            not re.fullmatch(r"[0-9a-f]{40}", record["sha"]) or
            record["state"] not in ("planned", "staged", "releasing", "rolling-back",
                                    "rollback-incomplete", "committed") or
            not text(record["created_at"]) or not text(record["updated_at"]) or
            type(record["post_apply_captured"]) is not bool):
        raise Refused("active release is malformed")

    services = record["services"]
    if not isinstance(services, dict) or set(services) != set(SERVICES):
        raise Refused("active release services are malformed")
    for name, item in services.items():
        exact(item, "previous", "observed", "candidate", "incidental", "status", "rollback")
        revision(item["previous"])
        observed = item["observed"]
        fields(observed, "latest_created", "serving", "moved_by_apply")
        if (any(value is not None and not text(value)
                for value in (observed["latest_created"], observed["serving"])) or
                type(observed["moved_by_apply"]) is not bool or
                not isinstance(item["incidental"], list) or
                any(not text(value) for value in item["incidental"]) or
                item["status"] not in ("none", "skipped", "staged", "proven", "promoted", "smoked")):
            raise Refused("active release service is malformed")
        rollback = item["rollback"]
        fields(rollback, "status")
        if rollback["status"] not in ("none", "done"):
            raise Refused("active release rollback is malformed")
        candidate = item["candidate"]
        advanced = item["status"] in ("staged", "proven", "promoted", "smoked")
        if candidate is None:
            if advanced:
                raise Refused("active release candidate is missing")
        else:
            fields(candidate, "revision", "image", "template", "tag", "tag_uri")
            tag, uri = candidate["tag"], candidate["tag_uri"]
            if (not text(candidate["revision"]) or
                    (candidate["image"] is None) != (candidate["template"] is None) or
                    (tag is not None and (not isinstance(tag, str) or not TAG_RE.fullmatch(tag))) or
                    (uri is not None and (not text(uri) or tag is None or not re.fullmatch(
                        rf"https://{re.escape(tag)}---{re.escape(name)}-[a-z0-9.-]+\.run\.app/?", uri))) or
                    (advanced and (candidate["template"] is None or tag is None or uri is None))):
                raise Refused("active release candidate is malformed")
            if candidate["template"] is not None:
                revision(candidate)

    policies = record["policies"]
    if (not isinstance(policies, dict) or set(policies) != set(SERVICES + (PROOF,)) or
            any(not valid_policy(policy) for policy in policies.values())):
        raise Refused("active release policies are malformed")
    audience = record["runner_audience"]
    if audience is not None:
        fields(audience, "value", "status")
        if not text(audience["value"]) or audience["status"] not in ("intent", "added", "removed"):
            raise Refused("active release audience is malformed")
    proof = record["proof"]
    exact(proof, "revision", "image", "status", "previous", optional=("template",))
    fields(proof["previous"], "template", "traffic")
    if (not text(proof["revision"]) or not text(proof["image"]) or
            proof["status"] not in ("none", "intent", "created", "staged") or
            not isinstance(proof["previous"]["template"], dict) or
            (proof["status"] != "none" and not isinstance(proof.get("template"), dict))):
        raise Refused("active release proof is malformed")
    if proof["previous"]["traffic"] is not None:
        traffic(proof["previous"]["traffic"])
    previous_image = saved_template(proof["previous"]["template"])
    if proof["status"] == "none":
        proof_image = previous_image
    else:
        proof_image = saved_template(proof["template"])
    if proof_image != proof["image"]:
        raise Refused("active release proof image is malformed")

    writer = record["writer"]
    exact(writer, "tx", "seq", "operation")
    if (not isinstance(writer["tx"], str) or not TX_RE.fullmatch(writer["tx"]) or
            type(writer["seq"]) is not int or not 0 <= writer["seq"] < MAX_WRITER_SEQ or
            not text(writer["operation"])):
        raise Refused("active release writer is malformed")
    if not isinstance(record["events"], list):
        raise Refused("active release events are malformed")
    for index, event in enumerate(record["events"], 1):
        fields(event, "seq", "step", "service", "status", "etag_before", "fields", "at")
        if (type(event["seq"]) is not int or event["seq"] != index or
                not isinstance(event["step"], str) or event["step"] not in EVENT_SHAPES or
                event["status"] not in ("intent", "done") or
                not text(event["etag_before"]) or not isinstance(event["fields"], dict) or
                not text(event["at"])):
            raise Refused("active release event is malformed")
        allowed_services, field = EVENT_SHAPES[event["step"]]
        changes = event["fields"]
        if event["service"] not in allowed_services or len(changes) != 1 or field not in changes:
            raise Refused("active release event fields are malformed")
        if field == "traffic":
            traffic(changes[field])
        elif field == "customAudiences":
            if not isinstance(changes[field], list) or any(not text(value) for value in changes[field]):
                raise Refused("active release event audience is malformed")
        else:
            saved_template(changes[field])

    target = record["current_after"]
    if record["state"] == "committed":
        fields(target, "schema", "kind", "tx", "sha", "services")
        if (target["schema"] != CURRENT_SCHEMA or target["kind"] != "committed" or
                target["tx"] != record["tx"] or target["sha"] != record["sha"] or
                not isinstance(target["services"], dict) or set(target["services"]) != set(SERVICES)):
            raise Refused("committed current record is malformed")
        for name, item in target["services"].items():
            revision(item)
            chosen = services[name]["candidate"] or services[name]["previous"]
            if any(item[key] != chosen[key] for key in ("revision", "image", "template")):
                raise Refused("committed current record differs from the release")
    elif target is not None:
        raise Refused("active release commit target is malformed")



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
        validate_active_record(record)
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

    def patch(self, name, fields, step, expected, admitted_policy=None, guard=None, accept_failed=False):
        if accept_failed and (name != PROOF or step not in RESTORE_STEPS):
            raise Refused("failed-state writes are limited to proof restoration")
        allowed = {"traffic"}
        if name == SERVICES[0]:
            allowed.add("customAudiences")
        if name == PROOF:
            allowed.add("template")
        if name not in SERVICES + (PROOF,) or not fields or set(fields) - allowed:
            raise Refused("Cloud Run write is outside the release allowlist")
        read = self.cloud.terminal if accept_failed else self.cloud.settle
        service = read(name)
        etag = expected.get("etag")
        if not etag:
            raise Contention("Cloud Run service etag is unavailable")
        for key in KEYS:
            if service.get(key) != expected.get(key):
                raise Contention("Cloud Run service changed before mutation")
        if desired_fields(service, fields):
            return service
        policy = self.cloud.iam(name)
        if admitted_policy is not None and policy != admitted_policy:
            raise Contention("Cloud Run IAM differs from the admitted policy")
        event = self.intent(step, name, fields, etag)
        # Cloud Run does not enforce etags as a CAS. The main concurrency group
        # is the writer lock; re-read IAM and service after saving the intent.
        if self.cloud.iam(name) != policy:
            raise Contention("Cloud Run IAM changed after mutation intent")
        if guard is not None:
            guard()
        fresh = read(name)
        for key in KEYS:
            if fresh.get(key) != service.get(key):
                raise Contention("Cloud Run service changed after mutation intent")
        try:
            operation = self.cloud.patch(name, fields, etag)
            self.cloud.wait_operation(operation)
        except CloudError as error:
            if error.status is not None:
                raise
            updated = self.cloud.settle(name)
            if not desired_fields(updated, fields):
                raise
        else:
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
            validate_template_environment(template)
            if image != existing.get("image"):
                raise Refused("stored image differs from template")
            return {"revision": revision, "image": image, "template": template}
        if not ready(service) or short_revision(service.get("latestCreatedRevision")) != revision:
            raise Refused("cannot adopt a non-latest serving revision")
        template = template_of(service)
        image = image_of(template)
        validate_template_environment(template)
        return {"revision": revision, "image": image, "template": template}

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
        proof_image = image_of(proof_template)
        validate_template_environment(proof_template)
        policies = {name: self.cloud.iam(name) for name in SERVICES + (PROOF,)}
        self.record = {"schema": SCHEMA, "tx": self.tx, "sha": self.sha, "state": "planned",
                       "created_at": now(), "updated_at": now(), "services": records, "policies": policies,
                       "runner_audience": None, "post_apply_captured": False,
                       "proof": {"revision": short_revision(proof.get("latestReadyRevision")),
                                 "image": proof_image, "status": "none",
                                 "previous": {"template": proof_template,
                                              "traffic": ([latest_target()] if proof.get("traffic") is None
                                                          else copy.deepcopy(proof["traffic"]))}},
                       "events": [], "writer": {"tx": self.tx, "seq": 0}, "current_after": None}
        self.require_policies()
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

    def service_url(self, name):
        service = self.cloud.settle(name)
        uri = service.get("uri", "")
        parsed = urllib.parse.urlsplit(uri)
        if (parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith(".run.app") or
                parsed.username or parsed.password or parsed.port or parsed.path not in ("", "/") or
                parsed.query or parsed.fragment):
            raise Refused("Cloud Run service URL is invalid")
        return uri.rstrip("/")

    def candidate_tag(self, name):
        item = self.record["services"][name]
        candidate = item.get("candidate")
        if not isinstance(candidate, dict) or not TAG_RE.fullmatch(str(candidate.get("tag", ""))):
            raise Refused("candidate tag is missing")
        service = self.cloud.settle(name)
        self.validate_rollback(name, service, item)
        wanted = [revision_target(item["previous"]["revision"]),
                  revision_target(candidate["revision"], 0, candidate["tag"])]
        if not desired_fields(service, {"traffic": wanted}):
            raise Refused("candidate tag no longer routes to the recorded revision")
        matches = [entry for entry in status_entries(service)
                   if entry.get("tag") == candidate["tag"] and
                   short_revision(entry.get("revision")) == candidate["revision"] and
                   entry.get("percent", 0) == 0]
        if len(matches) != 1:
            raise Refused("candidate tag has no unique traffic status")
        uri = matches[0].get("uri", "")
        pattern = rf"https://{re.escape(candidate['tag'])}---{re.escape(name)}-[a-z0-9.-]+\.run\.app/?"
        if not isinstance(uri, str) or not re.fullmatch(pattern, uri):
            raise Refused("candidate tag URL is invalid")
        uri = uri.rstrip("/")
        mask(candidate["tag"])
        mask(uri)
        if candidate.get("tag_uri") not in (None, uri):
            raise Refused("candidate tag URL changed")
        return service, uri

    def require_policies(self, serving=None):
        admitted = self.record.get("policies") if self.record else None
        if not isinstance(admitted, dict) or set(admitted) != set(SERVICES + (PROOF,)):
            raise Refused("admitted IAM policies are unavailable")
        policies = {name: self.cloud.iam(name) for name in SERVICES + (PROOF,)}
        if policies != admitted:
            raise Refused("Cloud Run IAM differs from the admitted policies")
        for name in FRONTS:
            service = self.cloud.settle(name)
            if front_state(service, policies[name]) != "OPEN_SINGLE":
                raise Refused("frontend is not public and ready")
            if serving is not None and not desired_fields(service, {"traffic": [revision_target(serving[name])]}):
                raise Refused("service does not serve its committed revision")
        runner = self.cloud.settle(SERVICES[0])
        if not private_service(runner, policies[SERVICES[0]], TRY_MEMBER):
            raise Refused("runner is not private to Try")
        if serving is not None and (not desired_fields(runner, {"traffic": [revision_target(serving[SERVICES[0]])]}) or
                                    runner.get("customAudiences", []) != []):
            raise Refused("service does not serve its committed revision")
        proof = self.cloud.settle(PROOF)
        if not private_service(proof, policies[PROOF], DEPLOYER_MEMBER):
            raise Refused("proof service is not private to the deployer")
        if proof.get("customAudiences", []) or any(tag for _, _, tag in signature(proof)):
            raise Refused("proof service has an unexpected audience or tag")

    def stage_proof(self):
        runner = self.record["services"][SERVICES[0]]["candidate"]
        if not runner or not runner.get("tag_uri"):
            raise Refused("runner candidate URL is unavailable")
        self.require_policies()
        proof = self.cloud.settle(PROOF)
        previous_front = self.record["services"]["iyi-try"]["previous"]
        template = copy.deepcopy(previous_front["template"])
        template["serviceAccount"] = TRY_SERVICE_ACCOUNT
        template["scaling"] = {"maxInstanceCount": 1}
        containers = template.get("containers")
        if not isinstance(containers, list) or len(containers) != 1:
            raise Refused("proof template has invalid containers")
        env = containers[0].setdefault("env", [])
        if not isinstance(env, list) or any(not isinstance(entry, dict) for entry in env):
            raise Refused("proof template has invalid environment")
        env[:] = [entry for entry in env if entry.get("name") != "RUNNER_URL"]
        env.append({"name": "RUNNER_URL", "value": runner["tag_uri"]})
        if image_of(template) != previous_front["image"]:
            raise Refused("proof image is not the previous Try image")
        self.record["proof"].update(image=previous_front["image"], template=copy.deepcopy(template), status="intent")
        self.save()
        if not desired_fields(proof, {"template": template}):
            proof = self.patch(PROOF, {"template": template}, "proof-template", proof)
        if not ready(proof):
            raise Refused("proof revision failed to reconcile")
        revision = short_revision(proof.get("latestCreatedRevision"))
        if not revision:
            raise Refused("proof revision is unavailable")
        self.record["proof"].update(revision=revision, status="created")
        self.save()
        if not desired_fields(proof, {"traffic": [revision_target(revision)]}):
            proof = self.patch(PROOF, {"traffic": [revision_target(revision)]}, "proof-route", proof)
        if (not ready(proof) or serving(proof) != revision or
                image_of(template_of(proof)) != previous_front["image"] or
                not exact_invoker(self.cloud.iam(PROOF), DEPLOYER_MEMBER)):
            raise Refused("proof revision did not reach the private service")
        self.record["proof"]["status"] = "staged"
        self.save()

    def requested_images(self):
        try:
            images = json.loads(self.env["TF_VAR_service_images"])
        except (KeyError, ValueError):
            raise Refused("service image map unavailable") from None
        if not isinstance(images, dict):
            raise Refused("service image map is invalid")
        return images

    def check_staged(self):
        images = self.requested_images()
        self.require_policies()
        for name in SERVICES:
            item = self.record["services"][name]
            candidate = item.get("candidate")
            if candidate:
                if item.get("status") != "staged":
                    raise Refused("staged candidate is incomplete")
                service, uri = self.candidate_tag(name)
                if (candidate.get("tag_uri") != uri or
                        short_revision(service.get("latestCreatedRevision")) != candidate.get("revision") or
                        template_of(service) != candidate.get("template") or
                        image_of(candidate["template"]) != candidate.get("image") or
                        images.get(name) != candidate.get("image")):
                    raise Refused("staged candidate no longer matches its recorded revision")
                if name == SERVICES[0]:
                    audience = self.record.get("runner_audience")
                    if (not isinstance(audience, dict) or audience.get("value") != uri or
                            audience.get("status") != "added" or service.get("customAudiences", []) != [uri]):
                        raise Refused("staged runner audience is incomplete")
                    self.check_compat_binding(uri)
            else:
                service = self.cloud.settle(name)
                if (item.get("status") != "skipped" or
                        not desired_fields(service, {"traffic": [revision_target(item["previous"]["revision"])]}) or
                        template_of(service) != item["previous"]["template"]):
                    raise Refused("staged skipped service changed")
                self.validate_rollback(name, service, item)
                if images.get(name) != item["previous"]["image"]:
                    raise Refused("staged skipped service image changed")

    def stage(self):
        if not self.ready:
            return
        record = self.own_active()
        if record.get("state") == "staged":
            if not self.enabled or not self.gate_value():
                raise Refused("zero-downtime release is not enabled")
            self.check_staged()
            return
        if record.get("state") != "planned":
            raise Refused("release is not planned")

        # One CAS makes the entire post-apply snapshot durable before any
        # checks or writes can leave recovery with only some candidates.
        observed = {}
        for name in SERVICES:
            service = self.cloud.service(name)
            if not isinstance(service, dict):
                raise Refused("service disappeared during apply")
            item = record["services"][name]
            previous = item["previous"]["revision"]
            created = short_revision(service.get("latestCreatedRevision"))
            targets = [(revision, percent) for revision, percent, _ in signature(service) if percent]
            live = targets[0][0] if len(targets) == 1 and targets[0][1] == 100 else None
            item["observed"] = {"latest_created": created, "serving": live,
                                "moved_by_apply": bool(created and created != previous and live == created)}
            candidate = item.get("candidate")
            if created and created != previous:
                if candidate and candidate.get("revision") != created:
                    raise Refused("candidate revision changed after recording")
                if not candidate:
                    item["candidate"] = {"revision": created, "image": None, "template": None,
                                         "tag": None, "tag_uri": None}
            observed[name] = service
        record["post_apply_captured"] = True
        self.save()

        if not self.enabled or not self.gate_value():
            raise Refused("zero-downtime release is not enabled")
        images = self.requested_images()

        for name in SERVICES:
            service = observed[name]
            item = record["services"][name]
            previous = item["previous"]
            created = item["observed"]["latest_created"]
            if not created or not settled(service):
                raise Refused("post-apply service has not settled")
            template = template_of(service)
            image = image_of(template)
            validate_template_environment(template)
            candidate = item.get("candidate")
            if candidate:
                candidate["template"], candidate["image"] = template, image
                self.save()
            if item["observed"]["serving"] != previous["revision"]:
                raise Refused("serving revision changed during apply")
            if image != images.get(name):
                raise Refused("candidate image differs from the resolved digest")
            if not candidate:
                if template != previous["template"]:
                    raise Refused("template changed without a new revision")
                item["status"] = "skipped"
                self.save()
                continue
            if template == previous["template"]:
                if created not in item["incidental"]:
                    item["incidental"].append(created)
                item["candidate"] = None
                item["status"] = "skipped"
                self.save()
                continue
            self.validate_rollback(name, service, item)

        self.require_policies()
        for name in SERVICES:
            item = record["services"][name]
            candidate = item.get("candidate")
            if not candidate:
                continue
            if not candidate.get("tag"):
                candidate["tag"] = "t" + secrets.token_hex(12)
                mask(candidate["tag"])
                self.save()
            service = self.cloud.settle(name)
            self.validate_rollback(name, service, item)
            targets = [revision_target(item["previous"]["revision"]),
                       revision_target(candidate["revision"], 0, candidate["tag"])]
            if not desired_fields(service, {"traffic": targets}):
                service = self.patch(name, {"traffic": targets}, "tag", service)
            _, uri = self.candidate_tag(name)
            candidate["tag_uri"] = uri
            item["status"] = "staged"
            self.save()
            if name == SERVICES[0]:
                audience = record.get("runner_audience")
                if audience and audience.get("value") != uri:
                    raise Refused("runner audience changed")
                record["runner_audience"] = {"value": uri, "status": "intent"}
                self.save()
                current, _ = self.candidate_tag(name)
                if current.get("customAudiences", []) not in ([], [uri]):
                    raise Refused("unexpected runner audience")
                before = short_revision(current.get("latestCreatedRevision"))
                if current.get("customAudiences", []) != [uri]:
                    current = self.patch(name, {"customAudiences": [uri]}, "audience", current)
                after = short_revision(current.get("latestCreatedRevision"))
                if after != before:
                    if after and after not in item["incidental"]:
                        item["incidental"].append(after)
                        self.save()
                    raise Refused("runner audience unexpectedly created a revision")
                record["runner_audience"]["status"] = "added"
                self.save()
        if record["services"][SERVICES[0]]["candidate"]:
            self.stage_proof()
        record["state"] = "staged"
        self.save()

    def run_helper(self, script, args, extra, timeout):
        env = dict(self.env)
        env.update(extra)
        if script != "try-compat-proof.sh":
            env.pop("IYI_TRY_COMPAT_TOKEN", None)
        process = None
        status = None
        cancelled = timed_out = failed = False
        signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        previous = {sig: signal.getsignal(sig) for sig in signals}

        def cancel(signum, frame):
            nonlocal cancelled
            cancelled = True
            if process is not None and process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        for sig in signals:
            signal.signal(sig, cancel)
        try:
            if cancelled:
                raise Cancelled(script + " cancelled")
            try:
                process = subprocess.Popen(["bash", str(self.root / "scripts" / script), *args],
                                           cwd=self.root, env=env, start_new_session=True)
                if cancelled:
                    cancel(None, None)
                try:
                    status = process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                    timed_out = True
            except OSError:
                failed = True
        finally:
            try:
                if process is not None and process.returncode is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler if handler is not None else signal.SIG_DFL)
        if cancelled:
            raise Cancelled(script + " cancelled")
        if timed_out:
            raise Refused(script + " timed out")
        if failed or status:
            raise Refused(script + " failed")

    def check_compat_binding(self, uri):
        proof = self.cloud.settle(PROOF)
        recorded = self.record["proof"]
        template = template_of(proof)
        containers = template.get("containers", [])
        env = containers[0].get("env", []) if len(containers) == 1 else []
        runner_urls = [entry.get("value") for entry in env
                       if isinstance(entry, dict) and entry.get("name") == "RUNNER_URL"]
        if (recorded.get("status") != "staged" or serving(proof) != recorded.get("revision") or
                short_revision(proof.get("latestCreatedRevision")) != recorded.get("revision") or
                template != recorded.get("template") or runner_urls != [uri] or
                template.get("serviceAccount") != TRY_SERVICE_ACCOUNT or
                image_of(template) != self.record["services"]["iyi-try"]["previous"]["image"] or
                not exact_invoker(self.cloud.iam(PROOF), DEPLOYER_MEMBER)):
            raise Refused("old-front compatibility proof is not bound to the runner candidate")

    def prove_candidate(self, name, uri):
        runner = self.service_url(SERVICES[0])
        front = self.service_url("iyi-try")
        if name == SERVICES[0]:
            self.check_compat_binding(uri)
            if not self.env.get("IYI_TRY_COMPAT_TOKEN"):
                raise Refused("compatibility identity is unavailable")
            self.run_helper("try-compat-proof.sh", [], {
                "IYI_TRY_PROOF_SERVICE_URL": self.service_url(PROOF),
                "IYI_TRY_RUNNER_TAG_URL": uri,
            }, 330)
            self.check_compat_binding(uri)
        else:
            extra = {"IYI_TRY_PROOF_MODE": "direct", "IYI_TRY_PROOF_TOKEN": "",
                     "IYI_GUIDES_PROOF_TOKEN": "", "IYI_TRY_SMOKE_SECTIONS": "try" if name == "iyi-try" else "guides",
                     "IYI_TRY_DIRECT_URL": uri if name == "iyi-try" else front,
                     "IYI_TRY_RUNNER_REFUSE_URLS": runner, "IYI_GUIDES_API_URL": front}
            extra["IYI_TRY_PROOF_URL" if name == "iyi-try" else "IYI_GUIDES_PROOF_URL"] = uri
            self.run_helper("smoke.sh", [], extra, 330)
        self.candidate_tag(name)

    def check_release_traffic(self, name):
        for service_name in SERVICES:
            self.validate_rollback(service_name, self.cloud.settle(service_name),
                                   self.record["services"][service_name])
        for prior in SERVICES[:SERVICES.index(name)]:
            item = self.record["services"][prior]
            if item.get("status") not in ("smoked", "skipped"):
                raise Refused("release is out of order")
            chosen = item.get("candidate") or item["previous"]
            service = self.cloud.settle(prior)
            if (not desired_fields(service, {"traffic": [revision_target(chosen["revision"])]}) or
                    (prior == SERVICES[0] and service.get("customAudiences", []))):
                raise Refused("earlier release changed after its smoke")

    def release(self, name):
        if not self.ready:
            return
        if name not in SERVICES:
            raise Refused("unknown release service")
        record = self.own_active()
        if record.get("state") not in ("staged", "releasing") or not self.enabled or not self.gate_value():
            raise Refused("release is not staged")
        self.require_policies()
        self.check_release_traffic(name)
        item = record["services"][name]
        candidate = item.get("candidate")
        if not candidate:
            if item.get("status") != "skipped" or not desired_fields(
                    self.cloud.settle(name), {"traffic": [revision_target(item["previous"]["revision"])]}):
                raise Refused("unchanged service was not safely skipped")
            return
        if item.get("status") not in ("staged", "proven", "promoted", "smoked"):
            raise Refused("service has not been staged")
        record["state"] = "releasing"
        self.save()
        if item["status"] == "staged":
            _, uri = self.candidate_tag(name)
            self.prove_candidate(name, uri)
            self.require_policies()
            self.check_release_traffic(name)
            item["status"] = "proven"
            self.save()
        if item["status"] == "proven":
            self.require_policies()
            self.check_release_traffic(name)
            service = self.cloud.settle(name)
            final = {"traffic": [revision_target(candidate["revision"])]}
            if not desired_fields(service, final):
                service, _ = self.candidate_tag(name)
                if name == SERVICES[0]:
                    audience = record.get("runner_audience")
                    expected = audience.get("value") if isinstance(audience, dict) else None
                    if not expected or service.get("customAudiences", []) not in ([], [expected]):
                        raise Refused("unexpected runner audience")
                    if service.get("customAudiences", []):
                        service = self.patch(name, {"customAudiences": []}, "remove-audience", service,
                                             admitted_policy=record["policies"][name])
                    audience["status"] = "removed"
                    self.save()
                    if service.get("customAudiences", []):
                        raise Refused("runner audience remains")
                def dependencies():
                    self.require_policies()
                    self.check_release_traffic(name)
                dependencies()
                service, _ = self.candidate_tag(name)
                service = self.patch(name, final, "promote", service,
                                     admitted_policy=record["policies"][name], guard=dependencies)
            elif not any(event.get("service") == name and event.get("step") == "promote"
                         for event in record["events"]):
                raise Refused("promotion occurred without a saved intent")
            if name == SERVICES[0] and service.get("customAudiences", []):
                raise Refused("runner was promoted with an audience")
            if not desired_fields(service, final):
                raise Refused("candidate was not promoted")
            item["status"] = "promoted"
            self.save()
        if item["status"] == "promoted":
            self.run_helper("try-live-smoke.sh", [name], {
                "IYI_TRY_DIRECT_URL": self.service_url("iyi-try"),
                "IYI_TRY_RUNNER_URL": self.service_url(SERVICES[0]),
                "IYI_GUIDES_API_URL": self.service_url("iyi-try"),
                "IYI_GUIDES_DIRECT_URL": self.service_url("iyi-guides"),
            }, 210)
            if not desired_fields(self.cloud.settle(name), {"traffic": [revision_target(candidate["revision"])]}):
                raise Refused("promoted traffic changed during smoke")
            item["status"] = "smoked"
            self.save()
        if item["status"] == "smoked" and not desired_fields(
                self.cloud.settle(name), {"traffic": [revision_target(candidate["revision"])]}):
            raise Refused("smoked service no longer serves its candidate")

    def commit(self):
        if not self.ready:
            return
        record = self.load_active(False)
        if record is None:
            history, _ = self.cloud.get_object("try-release/history/" + self.tx + ".json")
            current, _ = self.cloud.get_object(CURRENT)
            if (not isinstance(history, dict) or history.get("schema") != SCHEMA or
                    history.get("tx") != self.tx or history.get("sha") != self.sha or
                    history.get("state") != "committed" or history.get("outcome") != "committed" or
                    not isinstance(current, dict) or current.get("schema") != CURRENT_SCHEMA or
                    current.get("kind") != "committed" or current.get("tx") != self.tx or
                    current.get("sha") != self.sha or current != history.get("current_after")):
                raise Refused("no matching committed release")
            return
        if record.get("tx") != self.tx or record.get("sha") != self.sha:
            raise Refused("active release belongs to another run")
        if record.get("state") == "committed":
            self.bookkeeping()
            return
        if record.get("state") not in ("staged", "releasing"):
            raise Refused("release cannot be committed")
        self.require_policies()
        for name in SERVICES:
            item = record["services"][name]
            if item.get("status") not in ("smoked", "skipped"):
                raise Refused("a service has not passed its own release")
            if (item.get("status") == "skipped") != (item.get("candidate") is None):
                raise Refused("service outcome contradicts its candidate")
            chosen = item.get("candidate") or item["previous"]
            service = self.cloud.settle(name)
            if not desired_fields(service, {"traffic": [revision_target(chosen["revision"])]}):
                raise Refused("service does not have one untagged serving revision")
            if any(tag for _, _, tag in signature(service)):
                raise Refused("a release tag remains")
            if name == SERVICES[0] and service.get("customAudiences", []):
                raise Refused("runner audience remains")
        target = {"schema": CURRENT_SCHEMA, "kind": "committed", "tx": record["tx"], "sha": record["sha"],
                  "services": {}}
        for name in SERVICES:
            item = record["services"][name]
            chosen = item.get("candidate") or item["previous"]
            target["services"][name] = {key: copy.deepcopy(chosen[key]) for key in ("revision", "image", "template")}
        self.require_policies(serving={name: (record["services"][name].get("candidate") or
                                              record["services"][name]["previous"])["revision"]
                                       for name in SERVICES})
        record["current_after"] = target
        record["state"] = "committed"
        self.save()
        self.bookkeeping()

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

    def restore_failed_proof(self):
        restoring = any(event.get("service") == PROOF and event.get("step") in RESTORE_STEPS
                        for event in self.record["events"])
        service = self.cloud.terminal(PROOF)
        if ready(service) and not restoring:
            return
        proof = self.record.get("proof")
        previous = proof.get("previous") if isinstance(proof, dict) else None
        if (not isinstance(previous, dict) or not isinstance(previous.get("template"), dict) or
                "traffic" not in previous or
                (previous["traffic"] is not None and not isinstance(previous["traffic"], list)) or
                proof.get("status") == "none"):
            raise Refused("failed proof service has no saved previous specification")
        previous_traffic = [latest_target()] if previous["traffic"] is None else previous["traffic"]
        intended = proof.get("template")
        if not isinstance(intended, dict) or template_of(service) not in (intended, previous["template"]):
            raise Refused("failed proof service template is not owned by this release")
        known_traffic = [previous_traffic]
        if short_revision(proof.get("revision")):
            known_traffic.append([revision_target(short_revision(proof["revision"]))])
        current_traffic = service.get("traffic")
        if (current_traffic if current_traffic is not None else [latest_target()]) not in known_traffic:
            raise Refused("failed proof service traffic is not owned by this release")
        admitted = (self.record.get("policies") or {}).get(PROOF)
        if not exact_invoker(admitted, DEPLOYER_MEMBER):
            raise Refused("admitted proof policy is not private")

        def private():
            proof_service = self.cloud.service(PROOF)
            if (self.cloud.iam(PROOF) != admitted or proof_service is None or
                    proof_service.get("invokerIamDisabled", False) is not False or
                    proof_service.get("customAudiences", []) or
                    any(tag for _, _, tag in signature(proof_service))):
                raise Refused("proof service is no longer private")

        for step, field, value in (("rollback-proof-template", "template", previous["template"]),
                                   ("rollback-proof-traffic", "traffic", previous_traffic)):
            if not desired_fields(service, {field: value}):
                private()
                service = self.patch(PROOF, {field: value}, step, service, admitted_policy=admitted,
                                     guard=private, accept_failed=True)
        final = self.cloud.settle(PROOF)
        if (not ready(final) or not desired_fields(final, {"template": previous["template"],
                                                           "traffic": previous_traffic})):
            raise Refused("restored proof service is not ready")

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
            if self.record.get("post_apply_captured") is False:
                # A process may die after apply but before stage's first CAS.
                # Reconstruct only the current latest-created revision. Unknown
                # tags, split traffic or any other revision still fail closed.
                captured = {}
                for name in SERVICES:
                    service = self.cloud.settle(name)
                    item = copy.deepcopy(self.record["services"][name])
                    previous = item["previous"]["revision"]
                    created = short_revision(service.get("latestCreatedRevision"))
                    live = serving(service)
                    if not created or live not in (previous, created):
                        raise Refused("unknown third revision")
                    item["observed"] = {"latest_created": created, "serving": live,
                                        "moved_by_apply": created != previous and live == created}
                    candidate = item.get("candidate")
                    if candidate and candidate.get("revision") != created:
                        raise Refused("candidate revision changed after recording")
                    if created != previous and not candidate:
                        item["candidate"] = {"revision": created, "image": None, "template": None,
                                             "tag": None, "tag_uri": None}
                    self.validate_rollback(name, service, item)
                    captured[name] = item
                for name in SERVICES:
                    self.record["services"][name] = captured[name]
                self.record["post_apply_captured"] = True
                self.save()
            for name in SERVICES:
                service = self.cloud.settle(name)
                self.validate_rollback(name, service, self.record["services"][name])
                services[name] = service
            proof = self.cloud.service(PROOF)
            if (proof is None or proof.get("invokerIamDisabled", False) is not False or
                    not exact_invoker(self.cloud.iam(PROOF), DEPLOYER_MEMBER)):
                raise Refused("proof service is not private")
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
        if not problems:
            try:
                self.restore_failed_proof()
            except (CloudError, Refused) as error:
                problems.append(PROOF + ": " + str(error))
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
        record = self.load_active(False)
        pending = self.reconcile_unpins()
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
        active_record_present = active is not None
        if active and active.get("state") == "committed":
            self.bookkeeping()
            active = None
        plans, expected_etags = [], {}
        for name in SERVICES:
            service = self.cloud.service(name)
            if service is None:
                continue
            if name == SERVICES[0]:
                if (not active_record_present and service.get("invokerIamDisabled", False) is False and
                        never_ready_runner(service)):
                    continue
                condition = service.get("terminalCondition")
                if (isinstance(condition, dict) and condition.get("state") == "CONDITION_FAILED" and
                        not service.get("latestReadyRevision") and service.get("trafficStatuses", []) == []):
                    raise Refused("failed runner has no ready revision or observed traffic")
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
            policy = self.cloud.iam(service_name)
            step = {"service": service_name, "fields": fields, "etag_before": service["etag"], "status": "intent"}
            pending["steps"].append(step)
            generation = self.write_cas(name, pending, generation)
            if any(x not in ("CLOSED", "ABSENT") for x in self.fronts()):
                raise Refused("front opened after unpin intent")
            if self.cloud.iam(service_name) != policy:
                raise Contention("Cloud Run IAM changed after unpin intent")
            fresh = self.cloud.settle(service_name)
            for key in ("etag", "traffic", "trafficStatuses", "template", "customAudiences"):
                if fresh.get(key) != service.get(key):
                    raise Contention("Cloud Run service changed after unpin intent")
            self.validate_unpin_service(service_name, fresh, active)
            try:
                operation = self.cloud.patch(service_name, fields, fresh["etag"])
                self.cloud.wait_operation(operation)
            except CloudError as error:
                if error.status is not None:
                    raise
                updated = self.cloud.settle(service_name)
                if not desired_fields(updated, fields):
                    raise
            else:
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
    for name in ("classify", "begin", "unpin", "stage", "commit"):
        sub.add_parser(name)
    release = sub.add_parser("release")
    release.add_argument("service", choices=SERVICES)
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
        elif args.command == "stage":
            rollout.stage()
        elif args.command == "release":
            rollout.release(args.service)
        elif args.command == "commit":
            rollout.commit()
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
