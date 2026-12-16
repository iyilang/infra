#!/usr/bin/env python3
"""Check the builder attestation path with fake HTTP and storage commands."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("verdicts", root / "scripts/check-docs-builder-probes.py")
verdicts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verdicts)
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    revision, pipeline = "iyi-docs-builder-00001-test", "a" * 64
    health = {"ok": True, "confined": True, "unsafe": False, "revision": revision, "pipeline": pipeline,
              "compiler": {"version": "0.22.0", "sha256": "a6e5710e276b2b63b93591e1a6c6012d6df2a091898fc34ff3fdb99bb13d2038"}}
    service = {"status": {"latestReadyRevisionName": revision, "latestCreatedRevisionName": revision,
                          "traffic": [{"revisionName": revision, "percent": 100}]}}
    (tmp / "health").write_text(json.dumps(health))
    (tmp / "service").write_text(json.dumps(service))
    (tmp / "probes").write_text("\n".join(verdicts.EXPECTED) + "\n")
    (tmp / "curl").write_text('''#!/usr/bin/env python3
import os, pathlib, sys
sys.stdin.read()
a=sys.argv
out=pathlib.Path(a[a.index('--output')+1])
url=a[-1]
out.write_bytes((pathlib.Path(os.environ['FAKE_DIR']) / ('probes' if url.endswith('/probe') else 'health')).read_bytes())
''')
    (tmp / "gcloud").write_text('''#!/usr/bin/env python3
import os, pathlib, sys
p=pathlib.Path(os.environ['FAKE_DIR'])
if sys.argv[1:4] == ['run','services','describe']:
 print((p/'service').read_text())
elif sys.argv[1:3] == ['storage','cp']:
 (p/'uploaded').write_bytes(pathlib.Path(sys.argv[-2]).read_bytes())
elif sys.argv[1:3] == ['storage','cat']:
 print((p/'uploaded').read_text())
else: sys.exit(2)
''')
    for executable in (tmp / "curl", tmp / "gcloud"):
        executable.chmod(0o755)
    env = os.environ | {"PATH": str(tmp) + os.pathsep + os.environ["PATH"], "FAKE_DIR": str(tmp),
                        "IYI_DOCS_BUILDER_URL": "https://builder-123.run.app", "IYI_DOCS_BUILDER_TOKEN": "token"}
    def run():
        return subprocess.run(["bash", "scripts/docs-builder-proof.sh"], cwd=root, env=env, capture_output=True)
    assert run().returncode == 0
    assert json.loads((tmp / "uploaded").read_text()) == {"revision": revision, "pipeline": pipeline}
    (tmp / "uploaded").unlink()
    (tmp / "probes").write_text("DOCS_PROBE_OK\n")
    assert run().returncode != 0 and not (tmp / "uploaded").exists()
    (tmp / "probes").write_text("\n".join(verdicts.EXPECTED) + "\n")
    (tmp / "health").write_text(json.dumps(health | {"unsafe": True}))
    assert run().returncode != 0 and not (tmp / "uploaded").exists()
