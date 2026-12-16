#!/usr/bin/env python3
"""Exercise the store inspection wrapper with a fake image and mirror."""
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    (tmp / "docs_gcs.py").write_text('class GCS:\n def __init__(self, *args, **kwargs): pass\n')
    (tmp / "docs_store_mirror.py").write_text('def mirror(client, out):\n out.mkdir()\n (out / "current").write_text("pointer")\n')
    (tmp / "docker").write_text('''#!/usr/bin/env python3
import os, pathlib, shutil, sys
a=sys.argv[1:]; p=pathlib.Path(os.environ['FAKE_DIR'])
if a[0] == 'create': print('holder')
elif a[0] == 'cp': shutil.copy(p / pathlib.Path(a[1]).name, a[2])
elif a[0] == 'rm': pass
elif a[0] == 'run': print((p / 'result').read_text(), end='')
else: sys.exit(2)
''')
    (tmp / "docker").chmod(0o755)
    (tmp / "result").write_text('{"generation":"g1","modules":[{"versions":[{}]}]}\n{}\n')
    env = os.environ | {"PATH": str(tmp) + os.pathsep + os.environ["PATH"], "FAKE_DIR": str(tmp),
                        "IYI_DOCS_PIPELINE_IMAGE": "us-central1-docker.pkg.dev/iyi-lang/iyi/docs-pipeline@sha256:" + "a" * 64}
    def run():
        return subprocess.run(["bash", "scripts/docs-store-proof.sh"], cwd=root, env=env, capture_output=True)
    result = run()
    assert result.returncode == 0, result.stderr.decode()
    (tmp / "result").write_text('{}\n{}\n')
    assert run().returncode != 0
    env["IYI_DOCS_PIPELINE_IMAGE"] = "bad"
    assert run().returncode != 0
