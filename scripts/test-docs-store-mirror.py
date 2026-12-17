#!/usr/bin/env python3
"""Test current and pinned store snapshots without candidate code or cloud calls."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
from urllib.parse import parse_qs
from unittest.mock import patch
import io
import os
import sys

spec = importlib.util.spec_from_file_location('mirror', Path(__file__).with_name('docs-store-mirror.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
obj = b'export data'
index = json.dumps({'generation': 'good', 'objects': [{'path': 'exports/sha256/' + hashlib.sha256(obj).hexdigest() + '.json', 'sha256': hashlib.sha256(obj).hexdigest(), 'bytes': len(obj)}]}).encode()
path = 'exports/sha256/' + hashlib.sha256(obj).hexdigest() + '.json'
objects = {'index/good.json': index, path: obj, 'current': b'broken pointer'}
def get(name):
    if name not in objects: raise ValueError('missing object')
    return objects[name]
with tempfile.TemporaryDirectory() as d:
    out = Path(d) / 'pin'
    m.mirror(get, out, 'good')
    assert (out / 'current').read_bytes() == ('index/good.json ' + hashlib.sha256(index).hexdigest() + '\n').encode()
    assert (out / path).read_bytes() == obj
    try: m.mirror(get, Path(d) / 'bad', '')
    except ValueError: pass
    else: raise AssertionError('corrupt current accepted')
    objects[path] = b'bad'
    try: m.mirror(get, Path(d) / 'corrupt', 'good')
    except ValueError: pass
    else: raise AssertionError('bad object accepted')
    try: m.mirror(get, Path(d) / 'escape', '../good')
    except ValueError: pass
    else: raise AssertionError('bad pin accepted')

class Response(io.BytesIO):
    pass
class FakeOpener:
    def open(self, request, timeout):
        assert request.full_url == "https://sts.googleapis.com/v1/token"
        data = parse_qs(request.data.decode())
        assert set(data) == {"grant_type", "subject_token_type", "requested_token_type", "subject_token", "options"}
        assert data["grant_type"] == ["urn:ietf:params:oauth:grant-type:token-exchange"]
        assert data["subject_token_type"] == ["urn:ietf:params:oauth:token-type:access_token"]
        assert data["requested_token_type"] == ["urn:ietf:params:oauth:token-type:access_token"]
        assert data["subject_token"] == ["deployer-token"]
        assert request.headers["Content-type"] == "application/x-www-form-urlencoded"
        rules = json.loads(data["options"][0])["accessBoundary"]["accessBoundaryRules"]
        assert rules == [{"availableResource": "//storage.googleapis.com/projects/_/buckets/" + m.BUCKET,
                          "availablePermissions": ["inRole:roles/storage.objectViewer"]}]
        return Response(b'{"access_token":"limited","expires_in":3600}')
# Model the environment exported by google-github-actions/auth. The fake CLI
# proves the external-account path reaches the child; no cloud call is made.
with tempfile.TemporaryDirectory() as d:
    p = Path(d)
    credentials = p / "external.json"
    credentials.write_text(json.dumps({"type": "external_account",
        "service_account_impersonation_url": "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/example:generateAccessToken"}))
    gcloud = p / "gcloud"
    gcloud.write_text(f'''#!{sys.executable}
import json, os, sys
assert sys.argv[1:] == ["auth", "print-access-token"]
data = json.load(open(os.environ["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"]))
assert data["type"] == "external_account" and data["service_account_impersonation_url"].endswith(":generateAccessToken")
assert os.environ["GOOGLE_APPLICATION_CREDENTIALS"] == os.environ["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"]
print("deployer-token")
''')
    gcloud.chmod(0o755)
    with patch.dict(os.environ, {"PATH": str(p) + os.pathsep + os.environ["PATH"],
            "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE": str(credentials),
            "GOOGLE_APPLICATION_CREDENTIALS": str(credentials)}), patch.object(m, "OPENER", FakeOpener()):
        assert m.Reader().read_token() == "limited"
assert m.NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.test") is None
