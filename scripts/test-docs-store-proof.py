#!/usr/bin/env python3
"""Check the mirror boundary without executing image code in the runner."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    (tmp / 'python3').write_text(f'''#!{sys.executable}
import os, pathlib, sys
a=sys.argv[1:]
if a[0] != 'scripts/docs-store-mirror.py': sys.exit(3)
out=pathlib.Path(a[a.index('--out')+1]); out.mkdir(); (out/'current').write_text('pointer')
(pathlib.Path(os.environ['FAKE_DIR'])/'pin').write_text(a[a.index('--generation')+1])
''')
    (tmp / 'docker').write_text(f'''#!{sys.executable}
import os, pathlib, sys
a=sys.argv[1:]; p=pathlib.Path(os.environ['FAKE_DIR'])
if a[0] != 'run' or '--network=none' not in a or '--user' not in a: sys.exit(4)
if not any(s.endswith(':/docs-store:ro') for s in a): sys.exit(5)
print((p/'result').read_text(), end='')
''')
    for name in ('python3', 'docker'): (tmp / name).chmod(0o755)
    (tmp / 'result').write_text('{"generation":"g1","modules":[{"versions":[{}]}]}\n{}\n')
    env = os.environ | {'PATH': str(tmp) + os.pathsep + os.environ['PATH'], 'FAKE_DIR': str(tmp),
                        'TF_VAR_docs_pin_generation': 'g1', 'IYI_DOCS_REQUIRE_CATALOG': 'true',
                        'IYI_DOCS_PIPELINE_IMAGE': 'us-central1-docker.pkg.dev/iyi-lang/iyi/docs-pipeline@sha256:' + 'a' * 64}
    script = os.environ.get('IYI_TEST_STORE_SCRIPT', 'scripts/docs-store-proof.sh')
    def run(): return subprocess.run(['bash', script], cwd=root, env=env, capture_output=True)
    result = run()
    assert result.returncode == 0, result.stderr.decode()
    assert (tmp / 'pin').read_text() == 'g1'
    (tmp / 'result').write_text('{}\n{}\n')
    assert run().returncode != 0
    env['IYI_DOCS_PIPELINE_IMAGE'] = 'bad'
    assert run().returncode != 0
