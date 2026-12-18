#!/usr/bin/env python3
"""Exercise Docs credential admission without contacting Cloud SQL."""
import copy
import importlib.util
import io
import json
import subprocess
from contextlib import redirect_stdout
from urllib.error import HTTPError
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("docs_credentials", Path(__file__).with_name("provision-docs-db.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

# The legacy short form leaves the pipeline off and must never call Cloud SQL.
with patch("builtins.open", return_value=io.StringIO('{"public": true}')), \
     patch.object(m.packs, "api", side_effect=AssertionError("unexpected cloud call")):
    m.provision()

image = "us-central1-docker.pkg.dev/iyi-lang/iyi/packs-catalog:current"
job = {"spec": {"template": {"spec": {"template": {"spec": {"containers": [{"image": image}]}}}}}}
execution = {"metadata": {"creationTimestamp": "2026-12-16T00:00:00Z"},
             "spec": {"taskCount": 1, "template": {"spec": {"containers": [{"image": image}]}}},
             "status": {"succeededCount": 1, "completionTime": "2026-12-16T00:00:01Z"}}
assert m.current_catalog_succeeded(job, [execution])
assert m.catalog_job_image(job) == image
for mutant in ({}, {**execution, "status": {"failedCount": 1}},
               {**execution, "metadata": {}},
               {**execution, "spec": {**execution["spec"], "template": {"spec": {"containers": [{"image": "stale"}]}}}}):
    assert not m.current_catalog_succeeded(job, [mutant])
newer = copy.deepcopy(execution)
newer["metadata"]["creationTimestamp"] = "2026-12-16T00:01:00Z"
newer["status"] = {"failedCount": 1}
assert not m.current_catalog_succeeded(job, [execution, newer])

# A current job and old successful execution may agree while this apply will
# repin the catalog to a different image with a different migration set.
with patch('builtins.open', return_value=io.StringIO(json.dumps({'public':True,'pipeline':'dark','on_demand':False}))), \
     patch.dict('os.environ', {'TF_VAR_docs_pipeline_ready':'true',
                               'TF_VAR_service_images':json.dumps({'iyi-packs-catalog':image+'-next'})}), \
     patch.object(m.packs, 'api', return_value={'state':'RUNNABLE'}), \
     patch.object(m.packs, 'gcloud', return_value=json.dumps(job).encode()):
    try:
        m.provision()
    except m.DiagnosticError as error:
        assert 'catalog job differs from this run' in str(error), str(error)
    else:
        raise AssertionError('planned catalog migration drift was accepted')


def run(users=(), secret=False, on_demand=False):
    events = []
    def api(method, path, body=None):
        events.append((method, path, body))
        if path.endswith("/users") and method == "GET":
            # Cloud SQL's list response omits roles; the detail endpoint has them.
            return {"items": [{k: v for k, v in user.items() if k != "databaseRoles"} for user in users]}
        if method == "GET" and "/users/" in path:
            return next(user for user in users if user["name"] == path.rsplit("/", 1)[-1])
        if method == "POST":
            return {"name": "operation"}
        if path.startswith("/operations/"):
            return {"status": "DONE"}
        return {"state": "RUNNABLE"}
    def gcloud(*args, input_bytes=None):
        events.append(("gcloud", args, input_bytes))
        if args[:4] == ("run", "jobs", "describe", "iyi-packs-catalog"):
            return json.dumps(job).encode()
        if args[:4] == ("run", "jobs", "executions", "list"):
            return json.dumps([execution]).encode()
        return b""
    config = {"public": True, "pipeline": "on" if on_demand else "dark", "on_demand": on_demand}
    with patch("builtins.open", return_value=io.StringIO(json.dumps(config))), \
         patch.dict("os.environ", {"TF_VAR_docs_pipeline_ready": "true", "TF_VAR_service_images": json.dumps({"iyi-packs-catalog": image, "iyi-docs-worker": "different-pipeline-image"})}), \
         patch.object(m.packs, "api", api), patch.object(m.packs, "gcloud", gcloud), \
         patch.object(m.packs, "enabled_secret", return_value=secret):
        m.provision()
    return events

created = run()
user = next(event[2] for event in created if event[0] == "POST")
assert user["name"] == "docs_worker_login" and user["databaseRoles"] == ["docs_worker"]
secret_write = next(event for event in created if event[0] == "gcloud" and event[1][:3] == ("secrets", "versions", "add"))
assert user["password"].encode() in secret_write[2] and b"max_pool_size" not in secret_write[2]
both = run(on_demand=True)
created_users = [event[2] for event in both if event[0] == "POST"]
assert [(user["name"], user["databaseRoles"]) for user in created_users] == [
    ("docs_worker_login", ["docs_worker"]), ("docs_web_login", ["docs_web"])]
assert any(event[0] == "gcloud" and event[1][:4] == ("secrets", "versions", "add", "iyi-docs-database-url") for event in both)
existing = {"name": "docs_worker_login", "databaseRoles": ["docs_worker"]}
replay = run([existing], True)
assert not any(event[0] == "POST" or (event[0] == "gcloud" and event[1][:3] == ("secrets", "versions", "add")) for event in replay)
assert any(event[0] == "GET" and event[1].endswith("/users/docs_worker_login") for event in replay)
web_existing = {"name": "docs_web_login", "databaseRoles": ["docs_web"]}
replay = run([existing, web_existing], True, on_demand=True)
assert not any(event[0] == "POST" or (event[0] == "gcloud" and event[1][:3] == ("secrets", "versions", "add")) for event in replay)
assert {event[1].rsplit("/", 1)[-1] for event in replay if event[0] == "GET" and "/users/" in event[1]} == {"docs_worker_login", "docs_web_login"}
for users, version in (([existing], False), ([], True), ([{**existing, "databaseRoles": []}], True)):
    try:
        run(users, version)
    except RuntimeError:
        pass
    else:
        raise AssertionError("unsafe credential state accepted")

# The Cloud SQL list really omits role membership. Both existing login paths
# must read their individual user and perform no secret or SQL mutation.
for login, role, secret in (('docs_worker_login', 'docs_worker', 'iyi-docs-worker-database-url'),
                            ('docs_web_login', 'docs_web', 'iyi-docs-database-url')):
    listed = {'name': login, 'host': ''}
    intended = {'name': login, 'host': '', 'databaseRoles': [role]}
    with patch.object(m.packs, 'enabled_secret', return_value=True), \
         patch.object(m.packs, 'api', return_value=intended) as api, \
         patch.object(m.packs, 'gcloud', side_effect=AssertionError('unexpected secret write')):
        m.provision_login([listed], login, role, secret)
        api.assert_called_once_with('GET', '/instances/iyi-newsletter/users/' + login)

    for matches, detail, version, phrase in (
        ([listed, listed], intended, True, 'duplicate login'),
        ([{**listed, 'type':'CLOUD_IAM_USER'}], intended, True, 'non-built-in'),
        ([listed], {**intended, 'type':'CLOUD_IAM_SERVICE_ACCOUNT'}, True, 'non-built-in'),
        ([listed], {**intended, 'databaseRoles':[]}, True, 'unexpected role'),
        ([listed], {**intended, 'databaseRoles':[role, 'cloudsqlsuperuser']}, True, 'unexpected role'),
        ([listed], {'name':login}, True, 'unexpected role'),
        ([listed], {**intended, 'name':'different_user'}, True, 'unexpected role'),
        ([listed], intended, False, 'partial credential state'),
        ([], intended, True, 'partial credential state'),
    ):
        with patch.object(m.packs, 'enabled_secret', return_value=version), \
             patch.object(m.packs, 'api', return_value=detail) as api, \
             patch.object(m.packs, 'gcloud', side_effect=AssertionError('unexpected secret write')):
            try:
                m.provision_login(matches, login, role, secret)
            except m.DiagnosticError as error:
                assert phrase in str(error), str(error)
                assert 'count=' in str(error) and 'types=' in str(error) and 'roles=' in str(error)
            else:
                raise AssertionError('unsafe user state accepted')
            assert all(call.args[0] == 'GET' for call in api.call_args_list)
    with patch.object(m.packs, 'enabled_secret', side_effect=RuntimeError('Latest secret version is not enabled')), \
         patch.object(m.packs, 'api') as api:
        try:
            m.provision_login([listed], login, role, secret)
        except m.DiagnosticError as error:
            assert 'not ENABLED' in str(error)
        else:
            raise AssertionError('disabled secret version accepted')
        api.assert_not_called()

# A real mismatch between two digests is refused; a tag and digest are not
# assumed equivalent without a registry lookup.
from contextlib import redirect_stderr
import re

def capture_catalog(job_value, runs):
    out = io.StringIO()
    with redirect_stdout(out):
        try:
            m.catalog_diagnostic(job_value, runs)
        except m.DiagnosticError as error:
            return False, out.getvalue(), str(error)
    return True, out.getvalue(), ''

digest_a = 'us-central1-docker.pkg.dev/iyi-lang/iyi/packs-catalog@sha256:' + 'a' * 64
digest_b = 'us-central1-docker.pkg.dev/iyi-lang/iyi/packs-catalog@sha256:' + 'b' * 64
job_digest = copy.deepcopy(job)
job_digest['spec']['template']['spec']['template']['spec']['containers'][0]['image'] = digest_a
run_digest = copy.deepcopy(execution)
run_digest['metadata']['name'] = 'iyi-packs-catalog-ab123'
run_digest['spec']['template']['spec']['containers'][0]['image'] = digest_b
ok, out, error = capture_catalog(job_digest, [run_digest])
assert not ok and 'sha256:aaaaaaaaaaaa' in out and 'sha256:bbbbbbbbbbbb' in out
assert 'iyi-packs-catalog-ab123' in out and 'completed=2026-12-16T00:00:01Z' in out
assert 'tasks=1 succeeded=1 failed=0' in out and 'missing or malformed' in error
run_digest['spec']['template']['spec']['containers'][0]['image'] = digest_a
assert capture_catalog(job_digest, [run_digest])[0]
run_digest['spec']['template']['spec']['containers'][0]['image'] = 'us-central1-docker.pkg.dev/iyi-lang/iyi/packs-catalog:release'
ok, _, error = capture_catalog(job_digest, [run_digest])
assert not ok and 'missing or malformed' in error
run_digest['spec']['template']['spec']['containers'][0]['image'] = digest_a
run_digest['status'] = {}
ok, out, error = capture_catalog(job_digest, [run_digest])
assert not ok and 'completed=unknown' in out and 'succeeded=unknown' in out and 'not completed' in error
assert not capture_catalog(job_digest, [])[0]
run_digest['metadata']['name'] = 'secret-value-without-a-valid-name'
assert 'secret-value-without-a-valid-name' not in capture_catalog(job_digest, [run_digest])[1]

# Diagnostic stages preserve a bounded Google message, but redact token and
# generated password values even if an API echoes a request body.
password = 'opaque-generated-password-0123456789'
m._private.append(password)
fake_body = json.dumps({'error': {'message': 'Permission denied; password=' + password +
                                   ' Authorization: Bearer ya29.secret-token'}}).encode()
http = HTTPError('https://example.test', 403, 'forbidden', {}, io.BytesIO(fake_body))
try:
    with m.stage('create worker login'):
        raise http
except m.DiagnosticError as error:
    text = str(error)
    assert 'create worker login: HTTP 403' in text and 'Permission denied' in text
    assert password not in text and 'ya29.secret-token' not in text and len(text) < 600
else:
    raise AssertionError('HTTP refusal not reported')
try:
    with m.stage('add secret version'):
        raise subprocess.CalledProcessError(1, ['gcloud'], stderr=('ERROR 403 password=' + password).encode())
except m.DiagnosticError as error:
    assert 'add secret version: gcloud exit 1' in str(error)
    assert '403' in str(error) and password not in str(error)
else:
    raise AssertionError('gcloud refusal not reported')
try:
    with m.stage('check secret'):
        raise RuntimeError('Latest secret version is not enabled')
except m.DiagnosticError as error:
    assert 'has versions' in str(error) and 'not ENABLED' in str(error)
else:
    raise AssertionError('disabled version not reported')
assert m.execution_name(password) == 'unknown'
assert not re.search(r'\b' + re.escape(password) + r'\b', m.clean('password=' + password))

# The provisioner must report the observed state before refusing a partial
# credential, including when checking the secret itself fails.
output = io.StringIO()
with redirect_stdout(output), patch.object(m.packs, 'enabled_secret', return_value=False):
    try:
        m.provision_login([existing], 'docs_worker_login', 'docs_worker', 'iyi-docs-worker-database-url')
    except m.DiagnosticError as error:
        assert 'partial credential state' in str(error)
    else:
        raise AssertionError('partial credential accepted')
assert 'login_exists=true' in output.getvalue() and 'secret_has_versions=false' in output.getvalue()
output = io.StringIO()
with redirect_stdout(output), patch.object(m.packs, 'enabled_secret',
        side_effect=subprocess.CalledProcessError(1, ['gcloud'], stderr=b'ERROR: 403 permission denied')):
    try:
        m.provision_login([existing], 'docs_worker_login', 'docs_worker', 'iyi-docs-worker-database-url')
    except m.DiagnosticError as error:
        assert 'check secret version' in str(error) and '403' in str(error)
    else:
        raise AssertionError('secret permissions failure not reported')
with patch.object(m.packs, 'enabled_secret', return_value=False), patch.object(
        m.packs, 'api', side_effect=HTTPError('https://example.test', 403, 'forbidden', {},
                                             io.BytesIO(b'{\"error\":{\"message\":\"permission denied\"}}'))):
    try:
        m.provision_login([], 'docs_worker_login', 'docs_worker', 'iyi-docs-worker-database-url')
    except m.DiagnosticError as error:
        assert 'create Cloud SQL login: HTTP 403' in str(error) and 'permission denied' in str(error)
    else:
        raise AssertionError('Cloud SQL refusal not reported')

assert 'login_exists=true' in output.getvalue()

# A returned long-running operation error is diagnosed while suppressing the
# generated password, even when Google echoes it as part of its error message.
def operation_api(method, path, body=None):
    if method == 'POST':
        return {'name': 'op'}
    return {'status': 'DONE', 'error': {'errors': [{'code':'403', 'message':'Denied password=' + m._private[-1]}]}}
with patch.object(m.packs, 'enabled_secret', return_value=False), patch.object(m.packs, 'api', operation_api):
    try:
        m.provision_login([], 'docs_worker_login', 'docs_worker', 'iyi-docs-worker-database-url')
    except m.DiagnosticError as error:
        assert 'code=403' in str(error) and 'Denied' in str(error)
        assert m._private[-1] not in str(error)
    else:
        raise AssertionError('operation failure not reported')

def successful_operation(method, path, body=None):
    return {'name':'op'} if method == 'POST' else {'status':'DONE'}
with patch.object(m.packs, 'enabled_secret', return_value=False), patch.object(m.packs, 'api', successful_operation), \
     patch.object(m.packs, 'gcloud', side_effect=subprocess.CalledProcessError(
         1, ['gcloud'], stderr=b'ERROR: 403 versions.add denied')):
    try:
        m.provision_login([], 'docs_worker_login', 'docs_worker', 'iyi-docs-worker-database-url')
    except m.DiagnosticError as error:
        assert 'add secret version: gcloud exit 1' in str(error) and '403' in str(error)
        assert m._private[-1] not in str(error)
    else:
        raise AssertionError('secret version add refusal not reported')

# No fallback to an older success when the latest run is running or failed.
stale = copy.deepcopy(run_digest)
stale['status'] = {'succeededCount':1,'completionTime':'2026-12-16T00:00:01Z'}
stale['metadata']['creationTimestamp'] = '2026-12-16T00:00:00Z'
newest = copy.deepcopy(stale)
newest['metadata']['creationTimestamp'] = '2026-12-16T00:01:00Z'
newest['status'] = {}
ok, out, error = capture_catalog(job_digest, [stale, newest])
assert not ok and 'not completed' in error and 'created=2026-12-16T00:01:00Z' in out

# An index is accepted only when its authenticated bytes hash to the job image,
# the latest execution postdates the same job generation, and the execution
# uses a linux/amd64 image manifest child, not a provenance attestation.
import hashlib
oci_index = 'application/vnd.oci.image.index.v1+json'
oci_manifest = 'application/vnd.oci.image.manifest.v1+json'
child = {'mediaType': oci_manifest, 'digest': 'sha256:' + 'b' * 64,
         'platform': {'os': 'linux', 'architecture': 'amd64'}}
attestation = {'mediaType': oci_manifest, 'digest': 'sha256:' + 'c' * 64,
               'platform': {'os': 'unknown', 'architecture': 'unknown'},
               'annotations': {'vnd.docker.reference.type': 'attestation-manifest'}}
registry_root = 'us-central1-docker.pkg.dev/iyi-lang/iyi/packs-catalog@'

def index_fixture(children, media_type=oci_index):
    raw = json.dumps({'schemaVersion': 2, 'mediaType': media_type, 'manifests': children},
                     separators=(',', ':')).encode()
    return raw, registry_root + 'sha256:' + hashlib.sha256(raw).hexdigest()

def compare_fixture(children, execution_digest, updated='2026-12-15T00:00:00Z',
                    created='2026-12-16T00:00:00Z', media_type=oci_index):
    raw, source = index_fixture(children, media_type)
    j = copy.deepcopy(job_digest)
    j['metadata'] = {'generation': 8}
    j['spec']['template']['spec']['template']['spec']['containers'][0]['image'] = source
    e = copy.deepcopy(execution)
    e['metadata']['creationTimestamp'] = created
    e['spec']['template']['spec']['containers'][0]['image'] = registry_root + execution_digest
    v2 = {'generation': '8', 'updateTime': updated,
          'template': {'template': {'containers': [{'image': source}]}}}
    def registry(url, accept, max_bytes=1_048_576):
        assert url.endswith('/v2/iyi-lang/iyi/packs-catalog/manifests/' + source.split('@')[1])
        assert oci_index in accept and oci_manifest in accept
        return raw, json.loads(raw)
    with patch.object(m.packs, 'cloud_run_job_v2', return_value=v2), \
         patch.object(m.packs, '_get_json', side_effect=registry):
        return capture_catalog(j, [e])

ok, out, error = compare_fixture([child, attestation], child['digest'])
assert ok, error
assert 'platform=linux/amd64' in out and 'platform=unknown/unknown' in out
assert 'job_updated=2026-12-15T00:00:00Z' in out and 'execution_created=2026-12-16T00:00:00Z' in out
assert not compare_fixture([child, attestation], 'sha256:' + 'd' * 64)[0]
assert not compare_fixture([child], child['digest'], updated='2026-12-17T00:00:00Z')[0]
assert not compare_fixture([child], child['digest'], updated='2026-12-16T00:00:00.000000001Z',
                           created='2026-12-16T00:00:00.000000001Z')[0]
assert not compare_fixture([attestation], attestation['digest'])[0]
disguised_attestation = {**attestation, 'platform': {'os': 'linux', 'architecture': 'amd64'}}
assert not compare_fixture([disguised_attestation], attestation['digest'])[0]
assert not compare_fixture([child], child['digest'], media_type=oci_manifest)[0]
assert not compare_fixture([child], child['digest'], updated='invalid')[0]

# A matching single-image digest needs no registry lookup; a changed generation
# between the two Cloud Run reads must never be accepted.
single_job = copy.deepcopy(job_digest)
single_run = copy.deepcopy(execution)
single_run['spec']['template']['spec']['containers'][0]['image'] = digest_a
with patch.object(m.packs, '_get_json', side_effect=AssertionError('unexpected registry access')):
    assert capture_catalog(single_job, [single_run])[0]
changed = copy.deepcopy(single_job)
changed['metadata'] = {'generation': 8}
single_run['spec']['template']['spec']['containers'][0]['image'] = digest_b
with patch.object(m.packs, 'cloud_run_job_v2', return_value={'generation':'9', 'updateTime':'2026-12-15T00:00:00Z',
        'template': {'template': {'containers': [{'image':digest_a}]}}}):
    ok, _, error = capture_catalog(changed, [single_run])
    assert not ok and 'changed between v1 and v2' in error

# Registry refusals, oversized responses, digest substitutions, and wrong
# repositories fail closed. No bearer or provider response body is printed.
class FakeResponse:
    def __init__(self, data): self.data = data
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self, size): return self.data[:size]
class FakeOpener:
    def __init__(self, result): self.result = result
    def open(self, request, timeout):
        assert timeout == 30 and request.get_header('Authorization') == 'Bearer test-token'
        if isinstance(self.result, Exception): raise self.result
        return FakeResponse(self.result)
raw_index, index_image = index_fixture([child, attestation])
with patch.object(m.packs, 'gcloud', return_value=b'test-token'), \
     patch.object(m.packs.urllib.request, 'build_opener', return_value=FakeOpener(raw_index)):
    m.packs.catalog_index_contains(index_image, registry_root + child['digest'])
for response in (HTTPError('https://example', 403, 'forbidden', {}, io.BytesIO(b'test-token')),
                 HTTPError('https://example', 404, 'missing', {}, io.BytesIO(b'test-token')),
                 b'x' * (1_048_576 + 1)):
    with patch.object(m.packs, 'gcloud', return_value=b'test-token'), \
         patch.object(m.packs.urllib.request, 'build_opener', return_value=FakeOpener(response)), \
         patch.object(m.packs, 'cloud_run_job_v2', return_value={'generation':'8',
             'updateTime':'2026-12-15T00:00:00Z',
             'template': {'template': {'containers': [{'image':digest_a}]}}}):
        ok, _, error = capture_catalog(changed, [single_run])
        assert not ok and 'test-token' not in error
        assert 'HTTP 403' in error or 'HTTP 404' in error or 'size limit' in error
with patch.object(m.packs, '_get_json', return_value=(b'{}', {})):
    try:
        m.packs.catalog_index_contains(digest_a, digest_b)
    except m.packs.ImageCheckError as error:
        assert 'digest does not match' in str(error)
    else:
        raise AssertionError('manifest digest substitution accepted')
try:
    m.packs.catalog_index_contains(digest_a, digest_b.replace('/iyi/', '/other/'))
except m.packs.ImageCheckError:
    pass
else:
    raise AssertionError('cross-repository digest accepted')

print('Docs diagnostics distinguish image, execution, API, gcloud and partial-state failures without leaking credentials.')
