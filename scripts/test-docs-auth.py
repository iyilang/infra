#!/usr/bin/env python3
"""Check first-request IAM retry, identity diagnostics, and redaction."""
import base64
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from contextlib import redirect_stderr
from unittest.mock import patch

import docs_auth

root = Path(__file__).resolve().parent.parent
origin = 'https://builder-123.run.app'
email = 'iyi-deployer@iyi-lang.iam.gserviceaccount.com'
def token(**changes):
    claims = {'aud': origin, 'iss': 'https://accounts.google.com', 'email': email, 'exp': int(time.time()) + 3600} | changes
    enc = lambda data: base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip('=')
    return enc({'alg': 'RS256'}) + '.' + enc(claims) + '.signature'

policy = {'bindings': [{'role': 'roles/run.invoker', 'members': ['serviceAccount:' + email]}]}
class Completed:
    stdout = json.dumps(policy).encode()
log = io.StringIO()
valid_token = token()
with redirect_stderr(log), patch.object(docs_auth.subprocess, 'run', return_value=Completed()):
    docs_auth.diagnose(valid_token, origin, 'iyi-docs-builder-c', email)
assert 'unverified claims' in log.getvalue() and 'binding: unconditional' in log.getvalue()
assert valid_token not in log.getvalue()
for change in ({'aud': 'https://wrong.run.app'}, {'email': 'other@iyi-lang.iam.gserviceaccount.com'},
               {'exp': 1}, {'iss': 'https://bad.example'}):
    try:
        with redirect_stderr(io.StringIO()), patch.object(docs_auth.subprocess, 'run', return_value=Completed()):
            docs_auth.diagnose(token(**change), origin, 'iyi-docs-builder-c', email)
    except RuntimeError:
        pass
    else:
        raise AssertionError('invalid token claims accepted')

for binding, expected_state in (({'role':'roles/run.invoker', 'members':['serviceAccount:' + email], 'condition':{'title':'limited'}}, 'conditional'),
                                ({'role':'roles/run.viewer', 'members':['serviceAccount:' + email]}, 'absent')):
    output = io.StringIO()
    with redirect_stderr(output), patch.object(docs_auth.subprocess, 'run',
            return_value=type('Result', (), {'stdout': json.dumps({'bindings':[binding]}).encode()})()):
        docs_auth.diagnose(valid_token, origin, 'iyi-docs-builder-c', email)
    assert 'binding: ' + expected_state in output.getvalue()
output = io.StringIO()
with redirect_stderr(output), patch.object(docs_auth.subprocess, 'run', side_effect=subprocess.TimeoutExpired('gcloud', 20)):
    docs_auth.diagnose(valid_token, origin, 'iyi-docs-builder-c', email)
assert 'binding: unavailable' in output.getvalue()

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    (tmp / 'gcloud').write_text('#!/bin/sh\nprintf \'%s\\n\' \'%s\'\n' % ('%s', json.dumps(policy)))
    (tmp / 'gcloud').chmod(0o755)
    (tmp / 'sleep').write_text('#!/bin/sh\nexit 0\n')
    (tmp / 'sleep').chmod(0o755)
    env = os.environ | {'PATH': str(tmp) + os.pathsep + os.environ['PATH'],
                        'IYI_DEPLOYER_SERVICE_ACCOUNT': email, 'IYI_DOCS_AUTH_RETRY_TIMEOUT': '1',
                        'TEST_TOKEN': token(), 'COUNT_FILE': str(tmp / 'count')}
    script = '''set -eu
source scripts/docs-auth-retry.sh
origin=https://builder-123.run.app
token=$TEST_TOKEN
status=$INITIAL_STATUS
fetch_status() { echo called >> "$COUNT_FILE"; status=200; }
docs_retry_first_403 iyi-docs-builder-c /live /dev/null 10
[[ "$status" == 200 ]]
'''
    def run(**values):
        (tmp / 'count').unlink(missing_ok=True)
        result = subprocess.run(['bash', '-c', script], cwd=root, env=env | values, capture_output=True, text=True)
        calls = (tmp / 'count').read_text().splitlines() if (tmp / 'count').exists() else []
        assert env['TEST_TOKEN'] not in result.stdout + result.stderr
        return result, calls
    result, calls = run(INITIAL_STATUS='403')
    assert result.returncode == 0 and calls == ['called'] and 'aud=' + origin in result.stderr
    result, calls = run(INITIAL_STATUS='401')
    assert result.returncode != 0 and not calls and 'claims' not in result.stderr
    result, calls = run(INITIAL_STATUS='403', IYI_DOCS_AUTH_RETRY_TIMEOUT='0')
    assert result.returncode != 0 and not calls and 'remained 403' in result.stderr
    result, calls = run(INITIAL_STATUS='403', TEST_TOKEN=token(aud='https://wrong.run.app'))
    assert result.returncode != 0 and not calls
print('Docs invocation retry and identity diagnostics passed.')
