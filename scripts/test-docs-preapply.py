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
