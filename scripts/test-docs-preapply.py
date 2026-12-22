#!/usr/bin/env python3
"""Pinned recovery skips the current worker; WIF supplies a fresh ID token."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap

root = Path(__file__).resolve().parent.parent
workflow = Path(sys.argv[1]) if len(sys.argv) > 1 else root / '.github/workflows/terraform.yml'
text = workflow.read_text()
def section(name):
    start = text.index('      - name: ' + name)
    end = text.find('\n      - ', start + 1)
    return text[start:end if end >= 0 else None]
def body(name):
    return textwrap.dedent(section(name).split('        run: |\n', 1)[1])
store = body('Check published docs before apply')
worker_step = section('Check pre-apply docs worker')
assert "env.TF_VAR_docs_pin_generation == ''" in worker_step
worker = body('Check pre-apply docs worker')
with tempfile.TemporaryDirectory() as d:
    p = Path(d)
    (p / 'gcloud').write_text('#!/bin/sh\necho sha256:' + 'a'*64 + '\n')
    (p / 'bash').write_text('#!/bin/sh\n[ "$1" = scripts/docs-store-proof.sh ] || exit 1\nprintf "%s" "$TF_VAR_docs_pin_generation" > "$FAKE_DIR/pin"\n')
    (p / 'curl').write_text('#!/bin/sh\ncat > "$FAKE_DIR/header"\necho called > "$FAKE_DIR/curl-called"\nexit 1\n')
    for name in ('gcloud', 'bash', 'curl'): (p / name).chmod(0o755)
    env = os.environ | {'PATH': str(p)+os.pathsep+os.environ['PATH'], 'FAKE_DIR': str(p),
          'TF_VAR_service_images': '{"iyi-docs-worker":"image"}', 'TF_VAR_docs_pin_generation': 'good',
          'IYI_DOCS_WORKER_URL': 'https://worker.run.app', 'IYI_DOCS_WORKER_TOKEN': 'fresh.token'}
    result = subprocess.run(['/bin/bash', '-e', '-o', 'pipefail', '-c', store], cwd=root, env=env, capture_output=True)
    assert result.returncode == 0, result.stderr.decode()
    assert (p / 'pin').read_text() == 'good'
    assert not (p / 'curl-called').exists(), 'store validation queried the broken worker'
    result = subprocess.run(['/bin/bash', '-e', '-o', 'pipefail', '-c', worker], cwd=root, env=env, capture_output=True)
    assert result.returncode != 0 and (p / 'curl-called').exists(), 'failed worker read was accepted'
    assert 'fresh.token' in (p / 'header').read_text(), 'action token did not reach the worker request'
    env['IYI_DOCS_WORKER_TOKEN'] = 'bad"\ninjected'
    (p / 'curl-called').unlink()
    result = subprocess.run(['/bin/bash', '-e', '-o', 'pipefail', '-c', worker], cwd=root, env=env, capture_output=True)
    assert result.returncode != 0 and not (p / 'curl-called').exists(), 'invalid token was used'

    # A worker mid-tick has an old last_tick and a live lease; an idle, silent one has neither.
    env['IYI_DOCS_WORKER_TOKEN'] = 'fresh.token'
    (p / 'curl').write_text('#!/bin/sh\ncat >/dev/null\nwhile [ $# -gt 0 ]; do [ "$1" = --output ] && printf "%s" "$STATUS_JSON" > "$2"; shift; done\nprintf 200\n')
    stale = '"last_tick": "2000-01-01T00:00:00Z", "fuse": {"ok": true}'
    cases = (('{%s, "lease": {"holder": "h", "until": "2999-01-01T00:00:00.5+00:00"}}' % stale, True),
             ('{%s, "lease": {"holder": "h", "until": "2000-01-01T00:00:00+00:00"}}' % stale, False),
             ('{%s, "lease": {"holder": "", "until": null}}' % stale, False),
             ('{"last_tick": null, "fuse": {"ok": true}, "lease": {"holder": "", "until": null}}', False),
             ('{"fuse": {"ok": false}, "lease": {"holder": "h", "until": "2999-01-01T00:00:00+00:00"}}', False),
             # A deploy that failed to attest its builder leaves every tick failing.
             ('{%s, "lease": {"holder": "", "until": null}, "builder": {"attested": false}}' % stale, True),
             ('{%s, "lease": {"holder": "", "until": null}, "builder": {"attested": true}}' % stale, False),
             ('{"fuse": {"ok": false}, "builder": {"attested": false}}', False))
    env['IYI_DOCS_PREAPPLY_WAIT'] = '0'
    for payload, healthy in cases:
        env['STATUS_JSON'] = payload
        result = subprocess.run(['/bin/bash', '-e', '-o', 'pipefail', '-c', worker], cwd=root, env=env, capture_output=True)
        assert (result.returncode == 0) is healthy, (payload, result.stderr.decode())
