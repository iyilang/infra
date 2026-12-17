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
        rules = json.loads(data["options"][0])["accessBoundary"]["accessBoundaryRules"]
        assert rules == [{"availableResource": "//storage.googleapis.com/projects/_/buckets/" + m.BUCKET,
                          "availablePermissions": ["inRole:roles/storage.objectViewer"]}]
        return Response(b'{"access_token":"limited","expires_in":3600}')
with patch.object(m.subprocess, "check_output", return_value="deployer-token"), patch.object(m, "OPENER", FakeOpener()):
    assert m.Reader().read_token() == "limited"
assert m.NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.test") is None
