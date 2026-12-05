#!/usr/bin/env python3
"""Transactionally stage, prove, promote, and recover the Try release."""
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
HOST_BASE = "https://firebasehosting.googleapis.com/v1beta1/sites"
GCS_BASE = f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o"
GCS_UPLOAD = f"https://storage.googleapis.com/upload/storage/v1/b/{BUCKET}/o"
ACTIVE = "try-release/active.json"
CURRENT = "try-release/current.json"
SERVICES = ("iyi-try-runner", "iyi-try", "iyi-guides")
FRONTS = ("iyi-try", "iyi-guides")
PROOF = "iyi-try-proof"
TAG_RE = re.compile(r"^t[0-9a-f]{24}[on]?$", re.ASCII)
CHANNEL_RE = re.compile(r"^c[0-9a-f]{24}$", re.ASCII)
REV_TYPE = "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION"
LATEST_TYPE = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
TRY_MEMBER = "serviceAccount:iyi-try@iyi-lang.iam.gserviceaccount.com"
DEPLOYER_MEMBER = "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"
MAX_RESPONSE = 2 * 1024 * 1024
TIMEOUT = 20
SETTLE = 60
QUIET = 10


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
    if not isinstance(value, str) or not value:
        return None
    return value.rsplit("/", 1)[-1]


def mask(value):
    if value:
        if not isinstance(value, str) or "\n" in value or "\r" in value:
            raise Refused("invalid sensitive value")
        print("::add-mask::" + value, flush=True)


def mask_record(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("tag", "tag_uri", "channel", "value", "old_url", "new_url") and isinstance(item, str):
                if TAG_RE.fullmatch(item) or CHANNEL_RE.fullmatch(item) or item.startswith("https://"):
                    mask(item)
            mask_record(item)
    elif isinstance(value, list):
        for item in value:
            mask_record(item)


def nonce(prefix="t", suffix=""):
    result = prefix + secrets.token_hex(12) + suffix
    mask(result)
    return result


def private_write(path, text, append=False):
    path = Path(path)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
    finally:
        if fd >= 0:
            os.close(fd)


def private_json(path, value):
    path = Path(path)
    temp = path.with_name(path.name + "." + secrets.token_hex(6) + ".tmp")
    try:
        private_write(temp, json.dumps(value, sort_keys=True) + "\n")
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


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
                p = subprocess.run(["gcloud", "auth", "print-access-token", "--quiet"],
                                   capture_output=True, text=True, check=True, timeout=20)
                token = p.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                raise CloudError("access token unavailable") from None
            if not token or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token):
                raise CloudError("invalid access token")
            self.token, self.token_at = token, time.monotonic()
        return self.token

    def request(self, method, url, body=None, *, auth=True, headers=None):
        request_headers = {"Accept": "application/json"}
        if auth:
            request_headers["Authorization"] = "Bearer " + self.access_token()
            request_headers["X-Goog-User-Project"] = PROJECT
        if headers:
            request_headers.update(headers)
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode()
            request_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=request_headers, method=method)
        try:
            with self.opener.open(req, timeout=TIMEOUT) as response:
                data = response.read(MAX_RESPONSE + 1)
                if len(data) > MAX_RESPONSE:
                    raise CloudError("cloud response exceeds limit")
                return response.status, dict(response.headers.items()), data
        except urllib.error.HTTPError as e:
            raise CloudError("cloud request failed", e.code) from None
        except (OSError, TimeoutError, urllib.error.URLError):
            raise CloudError("cloud request unavailable") from None

    def json(self, method, url, body=None):
        _, headers, raw = self.request(method, url, body)
        try:
            return json.loads(raw) if raw else {}, headers
        except (UnicodeError, ValueError):
            raise CloudError("cloud response is not JSON") from None

    def get_object(self, name):
        url = GCS_BASE + "/" + urllib.parse.quote(name, safe="") + "?alt=media"
        try:
            _, headers, data = self.request("GET", url)
        except CloudError as e:
            if e.status == 404:
                return None, 0
            raise
        generation = next((v for k, v in headers.items() if k.lower() == "x-goog-generation"), None)
        if not generation or not str(generation).isdigit():
            raise CloudError("object generation unavailable")
        try:
            value = json.loads(data)
        except (UnicodeError, ValueError):
            raise CloudError("object is not JSON") from None
        if not isinstance(value, dict):
            raise CloudError("object is not a JSON object")
        mask_record(value)
        return value, int(generation)

    def put_object(self, name, value, generation):
        query = urllib.parse.urlencode({"uploadType": "media", "name": name,
                                        "ifGenerationMatch": str(generation)})
        last = None
        for attempt in range(5):
            try:
                result, _ = self.json("POST", GCS_UPLOAD + "?" + query, value)
                gen = result.get("generation")
                if not str(gen).isdigit():
                    raise CloudError("object write omitted generation")
                return int(gen)
            except CloudError as e:
                last = e
                if e.status not in (429, 503) or attempt == 4:
                    raise
                time.sleep(min(2 ** attempt, 8))
        raise last

    def delete_object(self, name, generation):
        url = GCS_BASE + "/" + urllib.parse.quote(name, safe="") + "?" + urllib.parse.urlencode({"ifGenerationMatch": str(generation)})
        try:
            self.request("DELETE", url)
        except CloudError as e:
            if e.status != 404:
                raise

    def service(self, name):
        try:
            value, _ = self.json("GET", RUN_BASE + "/" + name)
        except CloudError as e:
            if e.status == 404:
                return None
            raise
        if not isinstance(value, dict):
            raise CloudError("invalid Cloud Run service")
        return value

    def iam(self, name):
        value, _ = self.json("GET", RUN_BASE + "/" + name + ":getIamPolicy?options.requestedPolicyVersion=3")
        if not isinstance(value, dict) or not isinstance(value.get("bindings", []), list):
            raise CloudError("invalid Cloud Run IAM policy")
        return value

    def patch(self, name, fields, etag):
        if not etag:
            raise Refused("service etag unavailable")
        body = {"etag": etag, **fields}
        query = urllib.parse.urlencode({"updateMask": ",".join(fields)})
        operation, _ = self.json("PATCH", RUN_BASE + "/" + name + "?" + query, body)
        op_name = operation.get("name")
        if not isinstance(op_name, str) or not op_name.startswith(f"projects/{PROJECT}/locations/{REGION}/operations/"):
            raise CloudError("invalid Cloud Run operation")
        return op_name

    def wait_operation(self, operation):
        deadline = time.monotonic() + SETTLE
        while time.monotonic() < deadline:
            result, _ = self.json("GET", "https://run.googleapis.com/v2/" + operation)
            if result.get("done"):
                if result.get("error"):
                    raise CloudError("Cloud Run operation failed")
                return
            time.sleep(1)
        raise CloudError("Cloud Run operation did not finish")

    def settle(self, name):
        deadline = time.monotonic() + SETTLE
        while time.monotonic() < deadline:
            service = self.service(name)
            if service is not None and settled(service):
                return service
            time.sleep(1)
        raise CloudError("Cloud Run service did not settle")

    def quiet(self):
        time.sleep(QUIET)

    def live_release(self, site):
        try:
            value, _ = self.json("GET", f"{HOST_BASE}/{site}/channels/live")
        except CloudError as e:
            if e.status == 404:
                return None
            raise
        release = value.get("release")
        if not isinstance(release, dict) or not isinstance(release.get("version"), dict):
            raise CloudError("live Hosting release is incomplete")
        return release["version"]

    def versions_create(self, site, labels):
        value, _ = self.json("POST", f"{HOST_BASE}/{site}/versions", {"status": "CREATED", "labels": labels})
        return value

    def version_finalize(self, name, config):
        return self.json("PATCH", "https://firebasehosting.googleapis.com/v1beta1/" + name + "?updateMask=status,config",
                         {"status": "FINALIZED", "config": config})[0]

    def channel_create(self, site, channel):
        return self.json("POST", f"{HOST_BASE}/{site}/channels?" + urllib.parse.urlencode({"channelId": channel}), {"ttl": "3600s"})[0]

    def release(self, site, channel, version):
        url = f"{HOST_BASE}/{site}/channels/{channel}/releases?" + urllib.parse.urlencode({"versionName": version})
        return self.json("POST", url, {})[0]

    def channel(self, site, channel):
        try:
            return self.json("GET", f"{HOST_BASE}/{site}/channels/{channel}")[0]
        except CloudError as e:
            if e.status == 404:
                return None
            raise

    def channels(self, site):
        result = []
        page = None
        while True:
            url = f"{HOST_BASE}/{site}/channels"
            if page:
                url += "?" + urllib.parse.urlencode({"pageToken": page})
            response, _ = self.json("GET", url)
            channels = response.get("channels", [])
            if not isinstance(channels, list):
                raise CloudError("invalid Hosting channel list")
            result.extend(channels)
            page = response.get("nextPageToken")
            if not page:
                return result

    def delete_channel(self, site, channel):
        try:
            self.request("DELETE", f"{HOST_BASE}/{site}/channels/{channel}")
        except CloudError as e:
            if e.status != 404:
                raise

    def guides_commit(self):
        url = "https://iyi-guides.web.app/guides.json?release=" + secrets.token_hex(12)
        _, _, body = self.request("GET", url, auth=False, headers={"Cache-Control": "no-cache"})
        try:
            commit = json.loads(body).get("commit")
        except (ValueError, UnicodeError, AttributeError):
            raise CloudError("live Guides commit unavailable") from None
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise CloudError("invalid live Guides commit")
        return commit


def settled(service):
    return (isinstance(service, dict) and service.get("reconciling", False) is False and
            str(service.get("generation", "")) != "" and
            str(service.get("observedGeneration", "")) == str(service.get("generation")))


def iam_check(service):
    return isinstance(service, dict) and service.get("invokerIamDisabled", False) is False


def valid_policy(policy):
    if not isinstance(policy, dict) or not isinstance(policy.get("bindings", []), list):
        return False
    for binding in policy.get("bindings", []):
        if (not isinstance(binding, dict) or not isinstance(binding.get("role"), str) or
                not isinstance(binding.get("members"), list) or
                any(not isinstance(m, str) for m in binding["members"])):
            return False
    return True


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


def serving(service):
    targets = []
    for target in status_entries(service):
        percent = target.get("percent", 0)
        if type(percent) is not int or percent < 0 or percent > 100:
            raise Refused("invalid traffic percentage")
        rev = short_revision(target.get("revision"))
        if percent:
            if not rev:
                raise Refused("serving revision unavailable")
            targets.append((rev, percent))
        elif target.get("tag") and not TAG_RE.fullmatch(target["tag"]):
            raise Refused("foreign traffic tag")
    if len(targets) != 1 or targets[0][1] != 100:
        raise Refused("traffic is not a single 100 percent revision")
    return targets[0][0]


def front_state(service, policy):
    if service is None:
        return "ABSENT"
    if not iam_check(service) or not valid_policy(policy):
        return "DIVERGENT"
    public = []
    for binding in policy.get("bindings", []):
        members = [m for m in binding["members"] if m in ("allUsers", "allAuthenticatedUsers")]
        if members:
            public.append((binding, members))
    if not public:
        return "CLOSED"
    if len(public) != 1:
        return "DIVERGENT"
    binding, members = public[0]
    if binding["role"] != "roles/run.invoker" or binding.get("condition") is not None or members != ["allUsers"]:
        return "DIVERGENT"
    try:
        serving(service)
    except Refused:
        return "DIVERGENT"
    return "OPEN_SINGLE" if settled(service) else "DIVERGENT"


def never_ready(service):
    terminal = service.get("terminalCondition")
    return (not service.get("uri") and not service.get("latestReadyRevision") and
            not service.get("trafficStatuses") and isinstance(terminal, dict) and
            terminal.get("type") == "Ready" and terminal.get("state") == "CONDITION_FAILED")


def runner_state(service, policy):
    if service is None:
        return "ABSENT"
    if not iam_check(service):
        return "DIVERGENT"
    if never_ready(service):
        bindings = policy.get("bindings", []) if valid_policy(policy) else None
        recovery_role = "projects/iyi-lang/roles/iyiTryRunnerRecoveryDelete"
        return ("NEVER_READY" if bindings == [{"role": recovery_role, "members": [DEPLOYER_MEMBER]}]
                else "DIVERGENT")
    if not exact_invoker(policy, TRY_MEMBER) or not settled(service):
        return "DIVERGENT"
    try:
        serving(service)
    except Refused:
        return "DIVERGENT"
    return "READY_SINGLE"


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
    if not isinstance(image, str) or not re.search(r"@sha256:[0-9a-f]{64}$", image):
        raise Refused("revision image is not a digest")
    return image


def revision_target(revision, percent=100, tag=None):
    result = {"type": REV_TYPE, "revision": revision, "percent": percent}
    if tag:
        result["tag"] = tag
    return result


def status_signature(service):
    result = []
    for entry in status_entries(service):
        percent = entry.get("percent", 0)
        tag = entry.get("tag")
        revision = short_revision(entry.get("revision"))
        if not revision or type(percent) is not int or percent < 0 or percent > 100:
            raise Refused("invalid traffic target")
        if tag and not TAG_RE.fullmatch(tag):
            raise Refused("foreign traffic tag")
        result.append((revision, percent, tag or None))
    return sorted(result, key=lambda x: (x[0], x[1], x[2] or ""))


def matches(service, expected):
    return status_signature(service) == sorted(expected, key=lambda x: (x[0], x[1], x[2] or ""))


def live_untagged(version):
    if not isinstance(version, dict) or not isinstance(version.get("config", {}), dict):
        return False
    for rewrite in version.get("config", {}).get("rewrites", []):
        run = rewrite.get("run") if isinstance(rewrite, dict) else None
        if isinstance(run, dict) and ("tag" in run or "pinTag" in run):
            return False
    return True


def version_name(version, site):
    if version is None:
        return None
    name = version.get("name") if isinstance(version, dict) else None
    if not isinstance(name, str) or not re.fullmatch(r"sites/" + re.escape(site) + r"/versions/[A-Za-z0-9_-]+", name):
        raise CloudError("Hosting version name is invalid")
    return name


def translate_hosting(config, candidates):
    if not isinstance(config, dict) or set(config) != {"hosting"} or not isinstance(config["hosting"], dict):
        raise Refused("invalid Hosting configuration")
    source = config["hosting"]
    if set(source) - {"site", "public", "headers", "rewrites", "redirects", "cleanUrls", "trailingSlash"}:
        raise Refused("unsupported Hosting configuration key")
    result = {}
    for key in ("cleanUrls", "trailingSlash"):
        if key in source:
            result[key] = source[key]
    if "headers" in source:
        result["headers"] = []
        for item in source["headers"]:
            if set(item) != {"source", "headers"} or not isinstance(item["headers"], list):
                raise Refused("unsupported Hosting header")
            headers = {}
            for header in item["headers"]:
                if set(header) != {"key", "value"} or header["key"] in headers:
                    raise Refused("invalid Hosting header")
                headers[header["key"]] = header["value"]
            result["headers"].append({"glob": item["source"], "headers": headers})
    if "redirects" in source:
        result["redirects"] = []
        for item in source["redirects"]:
            if set(item) != {"source", "destination", "type"}:
                raise Refused("unsupported Hosting redirect")
            result["redirects"].append({"glob": item["source"], "location": item["destination"], "statusCode": item["type"]})
    if "rewrites" in source:
        result["rewrites"] = []
        for item in source["rewrites"]:
            if set(item) != {"source", "run"} or not isinstance(item["run"], dict):
                raise Refused("unsupported Hosting rewrite")
            run = item["run"]
            if set(run) - {"serviceId", "region"} or not isinstance(run.get("serviceId"), str):
                raise Refused("unsupported Hosting run configuration")
            target = {"serviceId": run["serviceId"], "region": run.get("region", REGION)}
            if run["serviceId"] in candidates and candidates[run["serviceId"]]:
                target["tag"] = candidates[run["serviceId"]]
            result["rewrites"].append({"glob": item["source"], "run": target})
    return result


class Rollout:
    def __init__(self, cloud, env=None, root=None):
        self.cloud = cloud
        self.env = dict(os.environ if env is None else env)
        self.root = Path(root) if root else Path(__file__).resolve().parent.parent
        temp = Path(self.env.get("RUNNER_TEMP", "/tmp"))
        self.stage_path = temp / "iyi-try-stage.json"
        self.evidence_path = temp / "iyi-try-evidence.jsonl"
        self.journal_path = temp / "iyi-try-journal.jsonl"
        self.tx = self.env.get("GITHUB_RUN_ID", "") + "-" + self.env.get("GITHUB_RUN_ATTEMPT", "")
        self.sha = self.env.get("GITHUB_SHA", "")
        self.gate = self.env.get("IYI_TRY_PUBLIC", "")
        self.ready = self.env.get("TF_VAR_try_accounts_ready", "false") == "true"
        self.record = None
        self.generation = 0
        self.journal_only = False

    def authorize(self):
        if (self.env.get("GITHUB_ACTIONS") != "true" or self.env.get("GITHUB_REPOSITORY") != "iyilang/infra" or
                self.env.get("GITHUB_EVENT_NAME") != "push" or self.env.get("GITHUB_REF") != "refs/heads/main" or
                self.env.get("IYI_PROJECT_ID") != PROJECT or not re.fullmatch(r"[0-9]+-[0-9]+", self.tx) or
                not re.fullmatch(r"[0-9a-f]{40}", self.sha)):
            raise Refused("main push authorization required")

    def gate_value(self):
        if self.gate not in ("true", "false"):
            raise Refused("public gate is unknown")
        return self.gate == "true"

    def classify(self):
        if not self.ready:
            return "disabled", False
        if not self.gate_value():
            return "closed", True
        fronts = []
        for name in FRONTS:
            svc = self.cloud.service(name)
            fronts.append(front_state(svc, self.cloud.iam(name) if svc is not None else None))
        svc = self.cloud.service(SERVICES[0])
        runner = runner_state(svc, self.cloud.iam(SERVICES[0]) if svc is not None else None)
        if runner == "DIVERGENT":
            raise Refused("runner state is divergent")
        if fronts == ["OPEN_SINGLE", "OPEN_SINGLE"]:
            return "zero-downtime", False
        if all(state in ("ABSENT", "CLOSED") for state in fronts):
            return "closed", True
        raise Refused("front state is mixed or divergent")

    def load_active(self, required=True):
        record, generation = self.cloud.get_object(ACTIVE)
        if record is None:
            if required:
                raise Refused("no active release")
            self.record, self.generation = None, 0
            return None
        if record.get("schema") != "iyi-try-release/v1" or not isinstance(record.get("services"), dict):
            raise Refused("active release is malformed")
        self.record, self.generation = record, generation
        return record

    def own_active(self):
        record = self.load_active()
        if record.get("tx") != self.tx or record.get("sha") != self.sha:
            raise Refused("active release belongs to another run")
        return record

    def save(self):
        if self.journal_only:
            return
        desired = self.record
        writer = desired.get("writer", {})
        desired["writer"] = {"tx": self.tx, "seq": int(writer.get("seq", 0)) + 1,
                             "operation": secrets.token_hex(16)}
        desired["updated_at"] = now()
        try:
            generation = self.cloud.put_object(ACTIVE, desired, self.generation)
        except CloudError as e:
            if e.status not in (None, 412, 429, 503):
                raise
            actual, generation = self.cloud.get_object(ACTIVE)
            if actual is None or actual.get("writer") != desired["writer"]:
                raise Contention("release record contention") from None
        self.generation = generation

    def intent(self, step, service, detail=None):
        event = {"seq": len(self.record["events"]) + 1, "step": step, "service": service,
                 "status": "intent", "at": now()}
        if detail:
            event.update(copy.deepcopy(detail))
        self.record["events"].append(event)
        private_write(self.journal_path, json.dumps({"tx": self.record["tx"], "record": self.record}, sort_keys=True) + "\n", append=True)
        self.save()
        return event["seq"]

    def event(self, seq, status, **fields):
        for event in self.record["events"]:
            if event.get("seq") == seq:
                event.update(status=status, **fields)
                self.save()
                return
        raise Refused("release event is missing")

    def patch(self, name, fields, step, expected):
        service = self.cloud.settle(name)
        if not expected.get("etag") or service.get("etag") != expected["etag"]:
            raise Contention("Cloud Run service changed before mutation")
        seq = self.intent(step, name, {"generation_before": service.get("generation"),
                                      "etag_before": service.get("etag"), "fields": fields})
        op = self.cloud.patch(name, fields, service.get("etag"))
        self.event(seq, "intent", operation=op)
        self.cloud.wait_operation(op)
        self.cloud.settle(name)
        self.event(seq, "done")
        return self.cloud.service(name)

    def snapshot(self, name, service, current):
        revision = serving(service)
        existing = current.get("services", {}).get(name) if current else None
        if isinstance(existing, dict) and short_revision(existing.get("revision")) == revision:
            template = copy.deepcopy(existing.get("template"))
            if not isinstance(template, dict):
                raise Refused("stored revision template unavailable")
            template_of({"template": template})
            image = image_of(template)
            if image != existing.get("image"):
                raise Refused("stored image differs from template")
            return {"revision": revision, "template": template, "image": image,
                    "source_commit": existing.get("source_commit")}, False
        if not settled(service) or short_revision(service.get("latestCreatedRevision")) != revision:
            raise Refused("cannot adopt a non-latest serving revision")
        template = template_of(service)
        return {"revision": revision, "template": template, "image": image_of(template), "source_commit": None}, bool(existing)

    def bookkeeping(self):
        record = self.record
        if record.get("state") != "committed" or not isinstance(record.get("current_after"), dict):
            raise Refused("commit decision is missing")
        current_after = record["current_after"]
        current, gen = self.cloud.get_object(CURRENT)
        if current is None or current.get("tx") != record["tx"]:
            self.cloud.put_object(CURRENT, current_after, gen)
        elif current != current_after:
            raise Refused("committed current record differs")
        history_name = "try-release/history/" + record["tx"] + ".json"
        history = copy.deepcopy(record)
        history["outcome"] = "committed"
        try:
            self.cloud.put_object(history_name, history, 0)
        except CloudError as e:
            if e.status != 412:
                raise
            existing, _ = self.cloud.get_object(history_name)
            if existing != history:
                raise Contention("history record contention") from None
        self.cloud.delete_object(ACTIVE, self.generation)
        self.record, self.generation = None, 0

    def preflight(self):
        if not self.ready:
            return
        active = self.load_active(False)
        if active:
            if active.get("state") == "committed":
                self.bookkeeping()
            else:
                verdict = self.recover_active()
                if verdict["unverifiable"]:
                    raise Refused("previous release requires operator recovery")
        mode, _ = self.classify()
        current, _ = self.cloud.get_object(CURRENT)
        if current is not None and not isinstance(current.get("services"), dict):
            raise Refused("current release is malformed")
        records = {}
        adopted = False
        for name in SERVICES:
            service = self.cloud.service(name)
            previous = None
            if service is not None and not (name == SERVICES[0] and never_ready(service)):
                previous, changed = self.snapshot(name, service, current)
                adopted = adopted or changed or current is None
            records[name] = {"previous": previous, "candidate": None, "first_run": previous is None,
                             "incidental_revisions": [], "custom_audience": None,
                             "promotion": {"status": "none", "operation": None}, "smoke": "none",
                             "rollback": {"status": "none"}}
        hosting = {}
        for site in FRONTS:
            version = self.cloud.live_release(site)
            if version is not None and not live_untagged(version):
                raise Refused("live Hosting contains a tagged rewrite")
            hosting[site] = {"previous_version": version_name(version, site), "deployed_version": None,
                             "status": "none", "preview": None}
        manifest = json.loads((self.root / "deploy/images.json").read_text(encoding="utf-8"))
        previous_commit = current.get("guides_commit") if current else None
        if previous_commit is None and mode == "zero-downtime":
            previous_commit = self.cloud.guides_commit()
        self.record = {"schema": "iyi-try-release/v1", "tx": self.tx, "sha": self.sha, "mode": mode,
                       "gate": self.gate_value(), "state": "planned", "outcome": None,
                       "writer": {"tx": self.tx, "seq": 0}, "created_at": now(), "updated_at": now(),
                       "adopted": adopted, "services": records, "hosting": hosting, "proof_service": None,
                       "attestation": {"protocol_marker": None, "try_commit": manifest["try"]["commit"],
                                       "try_runner_commit": manifest["try-runner"]["commit"],
                                       "guides_commit": {"pinned": manifest["guides"]["commit"],
                                                         "previous": previous_commit,
                                                         "distinguishes": manifest["guides"]["commit"] != previous_commit}},
                       "evidence": [], "events": []}
        self.generation = 0
        self.save()
        for name in SERVICES:
            item = self.record["services"][name]
            if item["previous"] is None:
                continue
            service = self.cloud.settle(name)
            target = item["previous"]["revision"]
            if serving(service) != target:
                raise Refused("serving revision changed before pin")
            for entry in status_entries(service):
                tag = entry.get("tag")
                if tag and not TAG_RE.fullmatch(tag):
                    raise Refused("foreign traffic tag")
            self.patch(name, {"traffic": [revision_target(target)]}, "pin", service)
            if serving(self.cloud.service(name)) != target:
                raise Refused("serving revision changed while pinning")
        self.cleanup_previews()
        runner = self.cloud.service(SERVICES[0])
        if runner is not None and not never_ready(runner) and runner.get("customAudiences"):
            audiences = runner["customAudiences"]
            if not isinstance(audiences, list) or any(not self.tag_url(a) for a in audiences):
                raise Refused("foreign runner audience")
            self.patch(SERVICES[0], {"customAudiences": []}, "audience", runner)

    @staticmethod
    def tag_url(value):
        return isinstance(value, str) and bool(re.fullmatch(r"https://t[0-9a-f]{24}[on]?---[a-z0-9-]+\.a\.run\.app/?", value))

    def check_mode(self):
        mode, _ = self.classify()
        if mode != self.record["mode"]:
            raise Refused("release mode changed")

    def assert_runner(self):
        svc = self.cloud.service(SERVICES[0])
        if not iam_check(svc) or not exact_invoker(self.cloud.iam(SERVICES[0]), TRY_MEMBER):
            raise Refused("runner IAM is not private to Try")

    def assert_proof(self):
        svc = self.cloud.service(PROOF)
        if not iam_check(svc) or not exact_invoker(self.cloud.iam(PROOF), DEPLOYER_MEMBER):
            raise Refused("proof service IAM is not private to deployer")
        return svc

    def stage(self):
        if not self.ready:
            return
        record = self.own_active()
        if record["state"] != "planned":
            raise Refused("release is not planned")
        if record["mode"] == "zero-downtime":
            self.check_mode()
            self.assert_runner()
        try:
            images = json.loads(self.env["TF_VAR_service_images"])
        except (KeyError, ValueError):
            raise Refused("service image map unavailable") from None
        for name in SERVICES:
            item = self.record["services"][name]
            service = self.cloud.settle(name)
            prev = item["previous"]
            live = serving(service)
            if prev and live != prev["revision"]:
                raise Refused("serving revision changed during apply")
            created = short_revision(service.get("latestCreatedRevision"))
            if not created or short_revision(service.get("latestReadyRevision")) != created:
                raise Refused("candidate revision is not ready")
            template = template_of(service)
            image = image_of(template)
            if image != images.get(name):
                raise Refused("candidate image differs from resolved digest")
            candidate_needed = prev is None or created != prev["revision"]
            if candidate_needed and prev and template == prev["template"]:
                raise Refused("candidate template is unchanged")
            if not candidate_needed:
                item["promotion"]["status"] = "skipped"
                self.save()
                continue
            if prev is None and created != live:
                raise Refused("first-run candidate is not serving")
            commit_key = {"iyi-try": "try", "iyi-guides": "guides", "iyi-try-runner": "try_runner"}[name]
            commit = (self.record["attestation"]["guides_commit"]["pinned"] if name == "iyi-guides" else
                      self.record["attestation"][commit_key + "_commit"])
            candidate = {"revision": created, "image": image, "template": template, "tag": None,
                         "tag_uri": None, "source_commit": commit}
            item["candidate"] = candidate
            self.save()
            if self.record["mode"] == "closed":
                if live != created:
                    self.patch(name, {"traffic": [revision_target(created)]}, "promote", service)
                item = self.record["services"][name]
                item["promotion"]["status"] = "done"
                self.save()
                continue
            if prev is None:
                candidate["tag_uri"] = service.get("uri")
                candidate["tag"] = None
                self.save()
                continue
            tag = nonce()
            candidate["tag"] = tag
            self.save()
            updated = self.patch(name, {"traffic": [revision_target(prev["revision"]), revision_target(created, 0, tag)]}, "tag", service)
            if not matches(updated, [(prev["revision"], 100, None), (created, 0, tag)]):
                raise Refused("candidate routing was not staged")
            target = next((x for x in status_entries(updated) if x.get("tag") == tag), None)
            uri = target.get("uri") if target else None
            if not self.tag_url(uri):
                raise Refused("candidate tag URL unavailable")
            mask(uri)
            self.record["services"][name]["candidate"]["tag_uri"] = uri
            self.save()
            if name == SERVICES[0]:
                before = short_revision(updated.get("latestCreatedRevision"))
                self.record["services"][name]["custom_audience"] = {"value": uri, "status": "intent"}
                self.save()
                changed = self.patch(name, {"customAudiences": [uri]}, "audience", updated)
                if changed.get("customAudiences") != [uri]:
                    raise Refused("runner candidate audience was not applied")
                after = short_revision(changed.get("latestCreatedRevision"))
                if after != before:
                    if any(short_revision(t.get("revision")) == after and t.get("percent", 0) for t in status_entries(changed)):
                        raise Refused("incidental runner revision is serving")
                    self.record["services"][name]["incidental_revisions"].append(after)
                self.record["services"][name]["custom_audience"]["status"] = "added"
                self.save()
        if self.record["mode"] == "zero-downtime" and self.record["services"][SERVICES[0]]["candidate"]:
            self.stage_proof()
        self.record["state"] = "staged"
        self.save()
        self.write_stage()

    def stage_proof(self):
        proof = self.assert_proof()
        if not settled(proof):
            proof = self.cloud.settle(PROOF)
        idle = serving(proof)
        self.record["proof_service"] = {"idle_revision": idle, "revisions": {"old": None, "new": None}}
        self.save()
        proof = self.patch(PROOF, {"traffic": [revision_target(idle)]}, "pin", proof)
        runner = self.record["services"][SERVICES[0]]["candidate"]
        front = self.record["services"]["iyi-try"]
        old = front["previous"]
        new = front["candidate"] or old
        if not old or not new or not runner or not runner.get("tag_uri"):
            raise Refused("proof images are unavailable")
        templates = [("new", new), ("old", old)] if old["template"] != new["template"] else [("new", new)]
        targets = [revision_target(idle)]
        for label, source in templates:
            template = copy.deepcopy(source["template"])
            template["revision"] = f"iyi-try-proof-{self.tx}-{label[0]}"
            template["serviceAccount"] = "iyi-try@iyi-lang.iam.gserviceaccount.com"
            template["scaling"] = {"maxInstanceCount": 1}
            container = template["containers"][0]
            env = container.setdefault("env", [])
            if not isinstance(env, list):
                raise Refused("invalid proof environment")
            env[:] = [x for x in env if x.get("name") != "RUNNER_URL"]
            env.append({"name": "RUNNER_URL", "value": runner["tag_uri"]})
            tag = nonce(suffix=label[0])
            revision = template["revision"]
            details = {"revision": revision, "image": source["image"], "tag": tag, "tag_uri": None}
            self.record["proof_service"]["revisions"][label] = details
            self.save()
            targets.append(revision_target(revision, 0, tag))
            updated = self.patch(PROOF, {"template": template, "traffic": targets}, "proof-revision", proof)
            proof = updated
            if short_revision(updated.get("latestReadyRevision")) != revision:
                raise Refused("proof revision was not ready")
            match = next((x for x in status_entries(updated) if x.get("tag") == tag and short_revision(x.get("revision")) == revision), None)
            uri = match.get("uri") if match else None
            if not self.tag_url(uri):
                raise Refused("proof tag URL unavailable")
            mask(uri)
            self.record["proof_service"]["revisions"][label]["tag_uri"] = uri
            self.save()

    def write_stage(self):
        stage = {"tx": self.tx, "mode": self.record["mode"]}
        for key, name in (("front", "iyi-try"), ("guides", "iyi-guides"), ("runner", "iyi-try-runner")):
            item = self.record["services"][name]
            candidate, previous = item["candidate"], item["previous"]
            service = self.cloud.service(name)
            stage[key] = {"candidate": bool(candidate), "tag_url": candidate.get("tag_uri") if candidate else None,
                          "canonical": service.get("uri") if service else None,
                          "revision": (candidate or previous or {}).get("revision"),
                          "live_revision": (previous or candidate or {}).get("revision")}
        gc = self.record["attestation"]["guides_commit"]
        stage["guides"].update(commit=gc["pinned"], previous_commit=gc["previous"])
        proof = self.record.get("proof_service")
        old = proof["revisions"]["old"] if proof else None
        new = proof["revisions"]["new"] if proof else None
        proof_svc = self.cloud.service(PROOF) if proof else None
        stage["proof"] = {"canonical": proof_svc.get("uri") if proof_svc else None,
                          "old_url": old.get("tag_uri") if old else None,
                          "new_url": new.get("tag_uri") if new else None,
                          "old_revision": old.get("revision") if old else None,
                          "new_revision": new.get("revision") if new else None}
        stage["preview"] = {"try": None, "guides": None}
        stage["fixtures_commit"] = self.record["attestation"]["try_runner_commit"]
        private_json(self.stage_path, stage)

    def read_stage(self):
        try:
            stage = json.loads(self.stage_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise Refused("release stage file unavailable") from None
        if stage.get("tx") != self.record["tx"] or stage.get("mode") != self.record["mode"]:
            raise Refused("release stage does not match transaction")
        for key, name in (("front", "iyi-try"), ("guides", "iyi-guides"), ("runner", "iyi-try-runner")):
            item = self.record["services"][name]
            expected = item["candidate"] or item["previous"] or {}
            data = stage.get(key)
            if (not isinstance(data, dict) or data.get("revision") != expected.get("revision") or
                    data.get("live_revision") != (item["previous"] or item["candidate"] or {}).get("revision") or
                    data.get("candidate") != bool(item["candidate"]) or
                    data.get("tag_url") != (item["candidate"] or {}).get("tag_uri")):
                raise Refused("stage target differs from transaction")
        guides = self.record["attestation"]["guides_commit"]
        if (stage["guides"].get("commit") != guides["pinned"] or
                stage["guides"].get("previous_commit") != guides["previous"] or
                stage.get("fixtures_commit") != self.record["attestation"]["try_runner_commit"]):
            raise Refused("stage commit differs from transaction")
        return stage

    def preview(self):
        if not self.ready:
            return
        record = self.own_active()
        if record["mode"] != "zero-downtime" or record["state"] != "staged":
            raise Refused("preview requires staged zero-downtime release")
        stage = self.read_stage()
        candidates = {name: (record["services"][name]["candidate"] or {}).get("tag") for name in FRONTS}
        for site, file, key in (("iyi-try", "try.firebase.json", "try"), ("iyi-guides", "guides.firebase.json", "guides")):
            config = translate_hosting(json.loads((self.root / "hosting" / file).read_text()), candidates)
            channel = nonce("c")
            self.record["hosting"][site]["preview"] = {"channel": channel, "version": None}
            self.save()
            seq = self.intent("preview", site, {"channel": channel})
            version = self.cloud.versions_create(site, {"release": self.tx.replace("-", "_")})
            name = version_name(version, site)
            self.record["hosting"][site]["preview"]["version"] = name
            self.save()
            self.cloud.version_finalize(name, config)
            info = self.cloud.channel_create(site, channel)
            url = info.get("url")
            parsed = urllib.parse.urlsplit(url) if isinstance(url, str) else None
            host = parsed.hostname if parsed else None
            expected_host = re.escape(site + "--" + channel) + r"(?:-[a-z0-9]+)?\.web\.app"
            if (info.get("name") != f"sites/{site}/channels/{channel}" or not parsed or parsed.scheme != "https" or
                    not host or not re.fullmatch(expected_host, host) or parsed.netloc != host or
                    parsed.path not in ("", "/") or parsed.query or parsed.fragment):
                raise Refused("Hosting preview channel identity is invalid")
            mask(url)
            self.cloud.release(site, channel, name)
            readback = self.cloud.channel(site, channel)
            release = (readback or {}).get("release", {}).get("version", {})
            if (not readback or readback.get("name") != info["name"] or readback.get("url") != url or
                    release.get("name") != name or release.get("config") != config):
                raise Refused("Hosting preview configuration differs")
            stage["preview"][key] = url
            self.event(seq, "done")
        private_json(self.stage_path, stage)
        self.add_evidence("preview-config", {"try_preview": 200, "guides_preview": 200})

    def cleanup_previews(self):
        for site in FRONTS:
            for channel in self.cloud.channels(site):
                name = channel.get("name", "").rsplit("/", 1)[-1]
                if CHANNEL_RE.fullmatch(name):
                    mask(name)
                    if self.record:
                        seq = self.intent("cleanup", site, {"channel": name})
                    self.cloud.delete_channel(site, name)
                    if self.cloud.channel(site, name) is not None:
                        raise Refused("preview channel still exists")
                    if self.record:
                        self.event(seq, "done")

    def evidence_targets(self, phase):
        targets, bound = {}, {}
        for key, name in (("front", "iyi-try"), ("guides", "iyi-guides"), ("runner", "iyi-try-runner")):
            item = self.record["services"][name]
            use_candidate = bool(item["candidate"])
            if phase == "live-old-target" or (phase == "candidate-surface" and key == "runner") or (phase == "compat-old" and key == "front"):
                use_candidate = False
            if phase.startswith("compat-") and key == "runner":
                use_candidate = True
            chosen = item["candidate"] if use_candidate else (item["previous"] or item["candidate"])
            if chosen is None:
                raise Refused("evidence target revision is missing")
            targets[key] = "candidate" if use_candidate else "live"
            bound[key] = chosen["revision"]
        if phase in ("compat-old", "compat-new"):
            proof = self.record.get("proof_service")
            revision = proof["revisions"].get(phase[7:]) if proof else None
            if not revision:
                raise Refused("compatibility proof target is missing")
            bound["proof"] = revision["revision"]
        return targets, bound

    def evidence_bound(self, phase):
        return self.evidence_targets(phase)[1]

    def add_evidence(self, phase, observations, write_line=True):
        targets, bound = self.evidence_targets(phase)
        entry = {"phase": phase, "status": "passed", "targets": targets, "bound": bound,
                 "observations": observations, "at": now()}
        self.record["evidence"] = [e for e in self.record["evidence"] if e.get("phase") != phase] + [entry]
        self.save()
        if write_line:
            private_write(self.evidence_path, json.dumps(entry, sort_keys=True) + "\n", append=True)

    def verify_staged_targets(self):
        for name in SERVICES:
            item = self.record["services"][name]
            previous, candidate = item["previous"], item["candidate"]
            service = self.cloud.settle(name)
            if previous:
                expected = [(previous["revision"], 100, None)]
                if candidate:
                    expected.append((candidate["revision"], 0, candidate["tag"]))
            elif candidate:
                expected = [(candidate["revision"], 100, None)]
            else:
                raise Refused("staged serving revision is unavailable")
            if not matches(service, expected):
                raise Refused("staged traffic no longer matches")
            if candidate and candidate.get("tag"):
                target = next((x for x in status_entries(service) if x.get("tag") == candidate["tag"]), None)
                if not target or target.get("uri") != candidate.get("tag_uri"):
                    raise Refused("staged tag endpoint changed")
                if name == SERVICES[0] and service.get("customAudiences", []) != [candidate["tag_uri"]]:
                    raise Refused("runner proof audience changed")
        proof = self.record.get("proof_service")
        if proof:
            service = self.assert_proof()
            expected = [(proof["idle_revision"], 100, None)]
            for revision in proof["revisions"].values():
                if revision:
                    expected.append((revision["revision"], 0, revision["tag"]))
                    target = next((x for x in status_entries(service) if x.get("tag") == revision["tag"]), None)
                    if not target or target.get("uri") != revision["tag_uri"]:
                        raise Refused("proof tag endpoint changed")
            if not matches(service, expected):
                raise Refused("proof service traffic changed")

    def evidence(self, phase):
        if not self.ready:
            return
        record = self.own_active()
        if record["state"] != "staged" or record["mode"] != "zero-downtime":
            raise Refused("evidence requires staged zero-downtime release")
        stage = self.read_stage()
        self.verify_staged_targets()
        candidates = {name: (record["services"][name]["candidate"] or {}).get("tag") for name in FRONTS}
        for site, key in (("iyi-try", "try"), ("iyi-guides", "guides")):
            preview = record["hosting"][site].get("preview")
            channel = self.cloud.channel(site, preview["channel"]) if preview else None
            version = (channel or {}).get("release", {}).get("version", {})
            config = translate_hosting(json.loads((self.root / "hosting" / (key + ".firebase.json")).read_text()), candidates)
            if (not channel or stage.get("preview", {}).get(key) != channel.get("url") or
                    channel.get("name") != f"sites/{site}/channels/{preview['channel']}" or
                    version.get("name") != preview["version"] or version.get("config") != config):
                raise Refused("preview stage differs from transaction")
        for key, name in (("front", "iyi-try"), ("guides", "iyi-guides"), ("runner", "iyi-try-runner")):
            if stage[key].get("canonical") != self.cloud.service(name).get("uri"):
                raise Refused("canonical stage endpoint changed")
        proof = record.get("proof_service")
        if proof:
            for label in ("old", "new"):
                revision = proof["revisions"].get(label)
                if stage.get("proof", {}).get(label + "_revision") != (revision or {}).get("revision") or stage.get("proof", {}).get(label + "_url") != (revision or {}).get("tag_uri"):
                    raise Refused("proof stage differs from transaction")
        expected = {
            "anonymous": {"try_preview": 200, "guides_preview": 200, "front_tag": 200, "guides_tag": 200, "runner_canonical": 403},
            "candidate-surface": {"try_preview": 200, "guides_preview": 200},
            "compat-old": {"health": 200, "versions": 200, "limits": 200, "hello": 200, "hostile": 200},
            "compat-new": {"health": 200, "versions": 200, "limits": 200, "hello": 200, "hostile": 200},
        }
        if phase not in expected:
            raise Refused("unknown evidence phase")
        if phase == "anonymous" and record["services"][SERVICES[0]]["candidate"]:
            expected[phase]["runner_tag"] = 403
        try:
            lines = self.evidence_path.read_text(encoding="utf-8").splitlines()
            entry = json.loads(lines[-1])
        except (OSError, ValueError, IndexError):
            raise Refused("proof evidence is unavailable") from None
        targets, bound = self.evidence_targets(phase)
        if (entry.get("tx") != record["tx"] or entry.get("phase") != phase or entry.get("status") != "passed" or
                entry.get("targets") != targets or entry.get("bound") != bound or
                entry.get("observations") != expected[phase]):
            raise Refused("proof evidence does not match the staged revisions")
        self.add_evidence(phase, entry["observations"], write_line=False)

    def observe_live(self):
        if not self.ready:
            return
        record = self.own_active()
        if record["state"] != "staged" or record["mode"] != "zero-downtime":
            raise Refused("live observation requires staged release")
        for name in SERVICES:
            item = record["services"][name]
            service = self.cloud.service(name)
            if item["previous"] is None:
                continue
            expected = [(item["previous"]["revision"], 100, None)]
            if item["candidate"]:
                expected.append((item["candidate"]["revision"], 0, item["candidate"]["tag"]))
            if not matches(service, expected):
                raise Refused("staged traffic no longer matches")
        for site in FRONTS:
            if not live_untagged(self.cloud.live_release(site)):
                raise Refused("live Hosting has a tagged rewrite")
        commits = record["attestation"]["guides_commit"]
        if commits["distinguishes"] and self.cloud.guides_commit() != commits["previous"]:
            raise Refused("live Guides commit changed before promotion")
        self.add_evidence("live-old-target", {"live": 200})

    def cleanup_proof(self):
        self.cleanup_previews()
        proof = self.record.get("proof_service")
        if proof:
            self.assert_proof()
            service = self.cloud.settle(PROOF)
            allowed = {proof["idle_revision"]} | {x["revision"] for x in proof["revisions"].values() if x}
            if any(short_revision(x.get("revision")) not in allowed for x in status_entries(service)):
                raise Refused("unknown proof service revision")
            if not matches(service, [(proof["idle_revision"], 100, None)]):
                service = self.patch(PROOF, {"traffic": [revision_target(proof["idle_revision"])]}, "cleanup", service)
            if not matches(service, [(proof["idle_revision"], 100, None)]):
                raise Refused("proof tags were not removed")
        item = self.record["services"][SERVICES[0]]
        audience = item.get("custom_audience")
        if audience and audience.get("status") != "removed":
            service = self.cloud.settle(SERVICES[0])
            current = service.get("customAudiences", [])
            if current not in ([], [audience["value"]]):
                raise Refused("unexpected runner audience")
            if current:
                before = short_revision(service.get("latestCreatedRevision"))
                service = self.patch(SERVICES[0], {"customAudiences": []}, "audience", service)
                after = short_revision(service.get("latestCreatedRevision"))
                if after != before and after not in item["incidental_revisions"]:
                    if any(short_revision(x.get("revision")) == after and x.get("percent", 0) for x in status_entries(service)):
                        raise Refused("incidental revision is serving")
                    item["incidental_revisions"].append(after)
            if service.get("customAudiences", []):
                raise Refused("runner audience was not removed")
            item["custom_audience"]["status"] = "removed"
            self.save()

    def mark(self, value):
        if not self.ready:
            return
        record = self.own_active()
        if value == "proven":
            if record["state"] != "staged":
                raise Refused("release is not staged")
            if record["mode"] == "zero-downtime":
                required = {"preview-config", "anonymous", "candidate-surface", "live-old-target"}
                if record["services"][SERVICES[0]]["candidate"]:
                    required.add("compat-new")
                    if record["proof_service"]["revisions"]["old"]:
                        required.add("compat-old")
                evidence = {x.get("phase"): x for x in record["evidence"]}
                for phase in required:
                    entry = evidence.get(phase, {})
                    if entry.get("status") != "passed" or entry.get("bound") != self.evidence_bound(phase):
                        raise Refused("required revision-bound evidence is missing")
                self.verify_staged_targets()
                self.cleanup_proof()
            self.record["state"] = "proven"
            self.save()
        elif value == "verified":
            if record["mode"] != "zero-downtime" or record["state"] != "hosting":
                raise Refused("release cannot be marked verified")
            self.check_candidates()
            self.record["state"] = "verified"
            self.save()
        else:
            raise Refused("unknown release mark")

    def check_candidates(self):
        for name in SERVICES:
            item = self.record["services"][name]
            target = item["candidate"] or item["previous"]
            if target and not matches(self.cloud.service(name), [(target["revision"], 100, None)]):
                raise Refused("candidate is not the sole serving revision")

    def promote(self, name):
        if not self.ready:
            return
        record = self.own_active()
        if record["mode"] != "zero-downtime" or record["state"] not in ("proven", "promoting"):
            raise Refused("promotion requires proven release")
        if name not in SERVICES:
            raise Refused("unknown promotion service")
        self.check_mode()
        self.assert_runner()
        for prior in SERVICES[:SERVICES.index(name)]:
            other = record["services"][prior]
            if other["promotion"]["status"] not in ("done", "skipped") or (other["candidate"] and other["smoke"] != "passed"):
                raise Refused("promotion is out of order")
        item = record["services"][name]
        candidate, previous = item["candidate"], item["previous"]
        self.record["state"] = "promoting"
        self.save()
        if not candidate:
            item["promotion"]["status"] = "skipped"
            self.save()
            return
        if name == SERVICES[0] and self.cloud.service(name).get("customAudiences", []):
            raise Refused("runner audience remains during promotion")
        service = self.cloud.settle(name)
        staged = ([(previous["revision"], 100, None), (candidate["revision"], 0, candidate["tag"])] if previous else
                  [(candidate["revision"], 100, None)])
        final = [(candidate["revision"], 100, None)]
        if matches(service, staged):
            self.record["services"][name]["promotion"]["status"] = "intent"
            self.save()
            self.patch(name, {"traffic": [revision_target(candidate["revision"])]}, "promote", service)
        elif not matches(service, final):
            raise Refused("promotion traffic differs from staged state")
        if not matches(self.cloud.service(name), final):
            raise Refused("candidate traffic did not converge")
        self.record["services"][name]["promotion"]["status"] = "done"
        self.save()
        try:
            subprocess.run(["bash", str(self.root / "scripts/try-live-smoke.sh"), name],
                           env=self.env, check=True, timeout=190)
        except (OSError, subprocess.SubprocessError):
            self.record["services"][name]["smoke"] = "failed"
            self.save()
            raise Refused("post-promotion smoke failed") from None
        self.record["services"][name]["smoke"] = "passed"
        self.save()

    def hosting(self, action):
        if not self.ready:
            return
        record = self.own_active()
        if action == "begin":
            expected = "promoting" if record["mode"] == "zero-downtime" else "proven"
            if record["state"] not in (expected, "proven"):
                raise Refused("Hosting deploy is out of order")
            if record["mode"] == "zero-downtime":
                for item in record["services"].values():
                    if item["promotion"]["status"] not in ("done", "skipped") or (item["candidate"] and item["smoke"] != "passed"):
                        raise Refused("Hosting deploy precedes promotion")
            for site in FRONTS:
                if version_name(self.cloud.live_release(site), site) != record["hosting"][site]["previous_version"]:
                    raise Refused("live Hosting changed before deployment")
            for site in FRONTS:
                self.record["hosting"][site]["status"] = "intent"
                self.intent("hosting", site)
            self.record["state"] = "hosting"
            self.save()
        elif action == "end":
            if record["state"] != "hosting":
                raise Refused("Hosting deploy was not started")
            for site in FRONTS:
                version = self.cloud.live_release(site)
                if not live_untagged(version):
                    raise Refused("live Hosting has a tagged rewrite")
                self.record["hosting"][site].update(deployed_version=version_name(version, site), status="done")
                self.save()
        else:
            raise Refused("unknown Hosting operation")

    def check_clean(self):
        for name in SERVICES + (PROOF,):
            service = self.cloud.service(name)
            if service is None:
                continue
            for entry in status_entries(service):
                if entry.get("tag"):
                    raise Refused("Cloud Run tag remains")
            if name == SERVICES[0] and service.get("customAudiences", []):
                raise Refused("runner audience remains")
        for site in FRONTS:
            for channel in self.cloud.channels(site):
                if CHANNEL_RE.fullmatch(channel.get("name", "").rsplit("/", 1)[-1]):
                    raise Refused("preview channel remains")
            if not live_untagged(self.cloud.live_release(site)):
                raise Refused("live Hosting has a tagged rewrite")

    def commit(self):
        if not self.ready:
            return
        record = self.own_active()
        expected = "verified" if record["mode"] == "zero-downtime" else "hosting"
        if record["state"] != expected or any(x["status"] != "done" for x in record["hosting"].values()):
            raise Refused("release has not passed its pre-commit checks")
        self.check_candidates()
        self.check_clean()
        current = {"schema": "iyi-try-release-current/v1", "tx": record["tx"], "sha": record["sha"],
                   "committed_at": now(), "adopted": record.get("adopted", False), "services": {},
                   "hosting": {site: {"live_version": record["hosting"][site]["deployed_version"]} for site in FRONTS},
                   "guides_commit": record["attestation"]["guides_commit"]["pinned"]}
        for name in SERVICES:
            item = record["services"][name]
            chosen = item["candidate"] or item["previous"]
            if chosen:
                current["services"][name] = {k: copy.deepcopy(chosen.get(k)) for k in ("revision", "image", "template", "source_commit")}
        # A lost decision response makes the local journal unsafe for rollback.
        private_write(self.journal_path, json.dumps({"tx": record["tx"], "decision_pending": True}) + "\n", append=True)
        self.record["current_after"] = current
        self.record["state"] = "committed"
        self.save()
        try:
            self.bookkeeping()
        except (CloudError, Refused, OSError):
            print("::warning::Release is committed; bookkeeping remains for recovery.", file=sys.stderr)

    def history_rollback(self):
        history = copy.deepcopy(self.record)
        history["outcome"] = "rolled-back"
        name = "try-release/history/" + history["tx"] + ".json"
        try:
            self.cloud.put_object(name, history, 0)
        except CloudError as e:
            if e.status != 412:
                raise
            old, _ = self.cloud.get_object(name)
            if old != history:
                raise Contention("rollback history contention") from None
        self.cloud.delete_object(ACTIVE, self.generation)
        self.record = None
        self.generation = 0

    def recover_active(self):
        record = self.record
        if record.get("state") == "committed":
            self.bookkeeping()
            return {"quarantine": False, "reason": "committed bookkeeping completed", "unverifiable": []}
        if record.get("state") not in ("planned", "staged", "proven", "promoting", "hosting", "verified", "rolling-back", "rollback-incomplete"):
            raise Refused("unknown release state")
        self.record["state"] = "rolling-back"
        self.save()
        problems = []
        observed = {}
        unknown = False
        for name in SERVICES:
            item = self.record["services"][name]
            if not item.get("previous"):
                continue
            try:
                service = self.cloud.settle(name)
                live = serving(service)
                allowed = {item["previous"]["revision"]}
                if item.get("candidate"):
                    allowed.add(item["candidate"]["revision"])
                allowed.update(item.get("incidental_revisions", []))
                observed[name] = live
                if live not in allowed:
                    problems.append(name + ": unknown serving revision")
                    unknown = True
            except (Refused, CloudError):
                problems.append(name + ": traffic unavailable")
        if unknown:
            self.record["state"] = "rollback-incomplete"
            for problem in problems:
                self.record["events"].append({"seq": len(self.record["events"]) + 1, "step": "rollback", "service": problem,
                                              "status": "failed", "at": now()})
            self.save()
            return {"quarantine": False, "reason": "unknown third revision", "unverifiable": problems}
        hosting_changed = False
        hosting_bad = False
        for site in reversed(FRONTS):
            item = self.record["hosting"][site]
            if item.get("status") not in ("intent", "done", "rolled-back"):
                continue
            try:
                live = version_name(self.cloud.live_release(site), site)
                previous, deployed = item.get("previous_version"), item.get("deployed_version")
                if live != previous:
                    if not previous or not deployed or live != deployed:
                        raise Refused("unknown live Hosting version")
                    hosting_changed = True
                    self.intent("rollback", site, {"previous_version": previous})
                    self.cloud.release(site, "live", previous)
                    self.cloud.quiet()
                    live = version_name(self.cloud.live_release(site), site)
                    if live == deployed:
                        self.cloud.release(site, "live", previous)
                        self.cloud.quiet()
                        live = version_name(self.cloud.live_release(site), site)
                    if live != previous:
                        raise Refused("Hosting rollback did not settle")
                item["status"] = "rolled-back"
                self.save()
            except (CloudError, Refused):
                problems.append(site + ": Hosting rollback unverifiable")
                hosting_bad = True
        for name in reversed(SERVICES):
            item = self.record["services"][name]
            previous = item.get("previous")
            if previous is None or name not in observed:
                continue
            try:
                service = self.cloud.settle(name)
                candidate = item.get("candidate")
                previous_rev = previous["revision"]
                final = [(previous_rev, 100, None)]
                staged = [(previous_rev, 100, None)]
                if candidate and candidate.get("tag"):
                    staged.append((candidate["revision"], 0, candidate["tag"]))
                promoted = [(candidate["revision"], 100, None)] if candidate else []
                if not matches(service, final):
                    if not matches(service, staged) and not (promoted and matches(service, promoted)):
                        raise Refused("unknown rollback traffic")
                    item["rollback"]["status"] = "intent"
                    self.save()
                    self.patch(name, {"traffic": [revision_target(previous_rev)]}, "rollback", service)
                self.cloud.quiet()
                service = self.cloud.settle(name)
                if not matches(service, final):
                    if not matches(service, staged) and not (promoted and matches(service, promoted)):
                        raise Refused("unknown late traffic")
                    self.patch(name, {"traffic": [revision_target(previous_rev)]}, "rollback", service)
                    self.cloud.quiet()
                    service = self.cloud.settle(name)
                    if not matches(service, final):
                        raise Refused("late traffic did not settle")
                item["rollback"]["status"] = "done"
                observed[name] = serving(service)
                self.save()
            except (CloudError, Refused):
                item["rollback"]["status"] = "unverifiable"
                problems.append(name + ": traffic rollback unverifiable")
                self.save()
        try:
            self.cleanup_proof()
        except (CloudError, Refused):
            problems.append("temporary resource cleanup unverifiable")
        if hosting_changed and not hosting_bad:
            for site in FRONTS:
                try:
                    version = version_name(self.cloud.live_release(site), site)
                    if version:
                        self.cloud.release(site, "live", version)
                except (CloudError, Refused):
                    pass
        quarantine = self.record.get("mode") == "closed" or hosting_bad
        if problems and not quarantine:
            for name, revision in observed.items():
                item = self.record["services"][name]
                previous = item.get("previous") or {}
                if revision != previous.get("revision") and item.get("smoke") != "passed":
                    quarantine = True
        if problems:
            self.record["state"] = "rollback-incomplete"
            self.save()
        elif not self.journal_only:
            self.history_rollback()
        return {"quarantine": quarantine, "reason": "rollback incomplete" if problems else "rollback completed", "unverifiable": problems}

    def recover(self):
        if not self.ready:
            return {"quarantine": False, "reason": "disabled", "unverifiable": []}
        try:
            record = self.load_active(False)
        except CloudError:
            force_quarantine = self.gate != "true"
            try:
                lines = self.journal_path.read_text(encoding="utf-8").splitlines()
                entries = [json.loads(line) for line in lines if line]
                own = [entry for entry in entries if entry.get("tx") == self.tx]
                if any(entry.get("decision_pending") for entry in own):
                    return {"quarantine": force_quarantine, "reason": "commit decision unknown", "unverifiable": ["state unknown"]}
                saved = next(x["record"] for x in reversed(own) if "record" in x)
                if not any(x.get("step") in ("promote", "hosting") for x in saved.get("events", [])):
                    return {"quarantine": force_quarantine, "reason": "journal has no promotion intent", "unverifiable": []}
                self.record, self.journal_only = saved, True
                verdict = self.recover_active()
                verdict["quarantine"] = force_quarantine or verdict["quarantine"]
                return verdict
            except (OSError, ValueError, KeyError, StopIteration):
                return {"quarantine": force_quarantine, "reason": "state unknown", "unverifiable": ["state unknown"]}
        if record:
            verdict = self.recover_active()
            verdict["quarantine"] = self.gate != "true" or verdict["quarantine"]
            return verdict
        history, _ = self.cloud.get_object("try-release/history/" + self.tx + ".json")
        if history:
            committed = history.get("outcome") == "committed"
            return {"quarantine": self.gate != "true" or (not committed and history.get("mode") == "closed"),
                    "reason": "release already recorded", "unverifiable": []}
        if self.gate != "true":
            return {"quarantine": True, "reason": "public gate is closed", "unverifiable": []}
        states = []
        for name in FRONTS:
            service = self.cloud.service(name)
            try:
                states.append(front_state(service, self.cloud.iam(name) if service is not None else None))
            except CloudError:
                states.append("DIVERGENT")
        return {"quarantine": all(x in ("CLOSED", "ABSENT") for x in states),
                "reason": "no active release", "unverifiable": []}

    def status(self):
        active, _ = self.cloud.get_object(ACTIVE)
        current, _ = self.cloud.get_object(CURRENT)
        result = {"active": active.get("tx") if active else None, "state": active.get("state") if active else None,
                  "current": current.get("tx") if current else None, "services": {}, "hosting": {}}
        for name in SERVICES + (PROOF,):
            service = self.cloud.service(name)
            if service is None:
                result["services"][name] = None
                continue
            try:
                live = serving(service)
            except Refused:
                live = None
            result["services"][name] = {"serving": live, "current": (current or {}).get("services", {}).get(name, {}).get("revision"),
                                        "tags": sum(bool(TAG_RE.fullmatch(x.get("tag", ""))) for x in status_entries(service)),
                                        "audiences": len(service.get("customAudiences", []))}
        for site in FRONTS:
            result["hosting"][site] = {"untagged": live_untagged(self.cloud.live_release(site)),
                                       "channels": sum(bool(CHANNEL_RE.fullmatch(x.get("name", "").rsplit("/", 1)[-1])) for x in self.cloud.channels(site))}
        return result


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("classify", "preflight", "stage", "preview", "preview-cleanup", "observe-live", "commit"):
        sub.add_parser(name)
    mark = sub.add_parser("mark")
    mark.add_argument("value", choices=("proven", "verified"))
    evidence = sub.add_parser("evidence")
    evidence.add_argument("phase", choices=("anonymous", "candidate-surface", "compat-old", "compat-new"))
    promotion = sub.add_parser("promote")
    promotion.add_argument("service", choices=SERVICES)
    hosting = sub.add_parser("hosting")
    hosting.add_argument("action", choices=("begin", "end"))
    recovery = sub.add_parser("recover")
    recovery.add_argument("--verdict", required=True)
    status = sub.add_parser("status")
    status.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    rollout = Rollout(Cloud())
    verdict = None
    try:
        if args.command not in ("classify", "status"):
            rollout.authorize()
        if args.command == "classify":
            mode, quarantine = rollout.classify()
            path = rollout.env.get("GITHUB_OUTPUT")
            if not path:
                raise Refused("GITHUB_OUTPUT is unavailable")
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"mode={mode}\nquarantine={'true' if quarantine else 'false'}\n")
            print("release mode:", mode)
        elif args.command == "preflight":
            rollout.preflight()
        elif args.command == "stage":
            rollout.stage()
        elif args.command == "preview":
            rollout.preview()
        elif args.command == "preview-cleanup":
            if rollout.ready:
                rollout.own_active()
                rollout.cleanup_previews()
        elif args.command == "observe-live":
            rollout.observe_live()
        elif args.command == "mark":
            rollout.mark(args.value)
        elif args.command == "evidence":
            rollout.evidence(args.phase)
        elif args.command == "promote":
            rollout.promote(args.service)
        elif args.command == "hosting":
            rollout.hosting(args.action)
        elif args.command == "commit":
            rollout.commit()
        elif args.command == "recover":
            verdict = rollout.recover()
            private_json(args.verdict, verdict)
            if verdict["unverifiable"]:
                return 1
        elif args.command == "status":
            result = rollout.status()
            print(json.dumps(result, sort_keys=True) if args.json else json.dumps(result, sort_keys=True, indent=2))
        return 0
    except (Refused, CloudError, OSError, ValueError, KeyError, TypeError) as error:
        if args.command == "recover" and verdict is None:
            try:
                private_json(args.verdict, {"quarantine": rollout.gate != "true", "reason": "state unknown", "unverifiable": ["recovery failed"]})
            except OSError:
                pass
        print("release refused:", str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
