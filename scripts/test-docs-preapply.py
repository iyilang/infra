#!/usr/bin/env python3
"""A generation pin must not depend on the broken current FUSE view."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap

root = Path(__file__).resolve().parent.parent
workflow = Path(sys.argv[1]) if len(sys.argv) > 1 else root / '.github/workflows/terraform.yml'
text = workflow.read_text()
start = text.index('      - name: Check published docs before apply')
end = text.index('      - name: Apply checked plan', start)
section = text[start:end]
body = textwrap.dedent(section.split('        run: |\n', 1)[1])
with tempfile.TemporaryDirectory() as d:
    p = Path(d)
    (p / 'gcloud').write_text('#!/bin/sh\nif [ "$1" = auth ]; then echo token >> "$FAKE_DIR/mints"; echo fresh; else echo sha256:' + 'a'*64 + '; fi\n')
    (p / 'bash').write_text('#!/bin/sh\n[ "$1" = scripts/docs-store-proof.sh ] || exit 1\nprintf "%s" "$TF_VAR_docs_pin_generation" > "$FAKE_DIR/pin"\necho mirror >> "$FAKE_DIR/mints"\n')
    (p / 'curl').write_text('#!/bin/sh\ncat >/dev/null\necho called > "$FAKE_DIR/curl-called"\nexit 1\n')
    for name in ('gcloud', 'bash', 'curl'): (p / name).chmod(0o755)
    env = os.environ | {'PATH': str(p)+os.pathsep+os.environ['PATH'], 'FAKE_DIR': str(p),
          'TF_VAR_service_images': '{"iyi-docs-worker":"image"}', 'TF_VAR_docs_pin_generation': 'good',
          'IYI_DOCS_WORKER_URL': 'https://worker.run.app', 'IYI_DOCS_WORKER_TOKEN': 'token'}
    result = subprocess.run(['/bin/bash', '-e', '-o', 'pipefail', '-c', body], cwd=root, env=env, capture_output=True)
    assert result.returncode == 0, result.stderr.decode()
    assert (p / 'pin').read_text() == 'good'
    assert not (p / 'curl-called').exists(), 'pin recovery queried broken current'
    assert (p / 'mints').read_text().splitlines() == ['mirror'], 'pin recovery minted an unnecessary worker token'
    env['TF_VAR_docs_pin_generation'] = ''
    result = subprocess.run(['/bin/bash', '-e', '-o', 'pipefail', '-c', body], cwd=root, env=env, capture_output=True)
    assert result.returncode != 0 and (p / 'curl-called').exists(), 'normal activation skipped current status'
    assert (p / 'mints').read_text().splitlines() == ['mirror', 'mirror', 'token'], 'worker token must be minted after store inspection'
