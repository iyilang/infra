#!/usr/bin/env python3
"""Exercise public route identity and store isolation checks without a network."""
import importlib.util
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('smoke', Path(__file__).with_name('docs-public-smoke.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
headers = {'Content-Security-Policy': m.CSP}
routes = {'/health': b'ok', '/std': b'<title>Standard library | iyi docs</title>',
          '/packages': b'<title>Packages | iyi docs</title>',
          '/browse': b'<title>Browse documentation | iyi docs</title>'}

def execute(mutation=None):
    seen = []
    def request(path):
        seen.append(path)
        result = (200, headers, routes[path]) if path in routes else (404, {}, b'not found')
        return mutation(path, result) if mutation else result
    with patch.object(m, 'request', side_effect=request):
        m.main()
    return seen

assert execute() == ['/health', '/std', '/packages', '/browse', '/current', '/index/x.json',
                     '/exports/sha256/x.json', '/builds/x', '/attest/x']
assert any(isinstance(handler, m.NoRedirect) for handler in m.OPENER.handlers)
assert m.NoRedirect().redirect_request(None, None, 302, None, None, 'https://example.test/') is None
for target, status, body in (('/health', 200, b'not healthy'), ('/std', 200, b'<title>wrong</title>'),
                              ('/packages', 404, b'not found'), ('/browse', 302, b'redirect'),
                              ('/packages', 200, routes['/browse']), ('/current', 200, b'exposed')):
    try:
        execute(lambda path, old: (status, headers, body) if path == target else old)
    except RuntimeError:
        pass
    else:
        raise AssertionError('unsafe response accepted for ' + target)
try:
    execute(lambda path, old: (200, {}, old[2]) if path == '/browse' else old)
except RuntimeError:
    pass
else:
    raise AssertionError('missing CSP accepted')
print('Public docs smoke rejects wrong routes, titles, redirects, health and exposed store paths.')
