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
            return {"items": list(users)}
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
assert not any(event[0] == "POST" for event in run([existing], True))
for users, version in (([existing], False), ([], True), ([{**existing, "databaseRoles": []}], True)):
    try:
        run(users, version)
    except RuntimeError:
        pass
    else:
        raise AssertionError("unsafe credential state accepted")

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
assert 'tasks=1 succeeded=1 failed=0' in out and 'differs' in error
run_digest['spec']['template']['spec']['containers'][0]['image'] = digest_a
assert capture_catalog(job_digest, [run_digest])[0]
run_digest['spec']['template']['spec']['containers'][0]['image'] = 'us-central1-docker.pkg.dev/iyi-lang/iyi/packs-catalog:release'
ok, _, error = capture_catalog(job_digest, [run_digest])
assert not ok and 'tag-to-digest equivalence is unverified' in error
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
print('Docs diagnostics distinguish image, execution, API, gcloud and partial-state failures without leaking credentials.')
