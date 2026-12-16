#!/usr/bin/env python3
"""Verify the authenticated origin gate refuses bad health, CSP and redirects."""
import importlib.util
import io
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('origin', Path(__file__).with_name('docs-origin-check.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
class Response(io.BytesIO):
    status = 200
    headers = {'Content-Security-Policy': m.CSP}
class Opener:
    def open(self, request, timeout):
        assert request.get_header('Authorization') == 'Bearer token'
        return Response(b'ok')
with patch.object(m.subprocess, 'check_output', return_value='token'), patch.object(m, 'build_opener', return_value=Opener()):
    m.check('https://docs-1.run.app')
    try: m.check('https://docs.run.app.evil.test')
    except ValueError: pass
    else: raise AssertionError('invalid origin accepted')
    Response.headers = {'Content-Security-Policy': 'unsafe'}
    try: m.check('https://docs-1.run.app')
    except ValueError: pass
    else: raise AssertionError('wrong CSP accepted')
assert m.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://evil.test') is None
