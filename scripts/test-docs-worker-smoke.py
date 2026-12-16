#!/usr/bin/env python3
"""Check worker smoke rejects missing publication, grants and FUSE visibility."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    (tmp / "curl").write_text('''#!/usr/bin/env python3
import os, pathlib, sys
sys.stdin.read()
a=sys.argv
pathlib.Path(a[a.index('--output')+1]).write_bytes((pathlib.Path(os.environ['FAKE_DIR']) / ('health' if a[-1].endswith('/health') else 'status')).read_bytes())
''')
    (tmp / "curl").chmod(0o755)
    (tmp / "gcloud").write_text('''#!/usr/bin/env python3
import os, pathlib
p = pathlib.Path(os.environ["FAKE_DIR"]) / "tokens"
with p.open("a") as log: log.write("mint\\n")
print("fresh-token")
''')
    (tmp / "gcloud").chmod(0o755)
    (tmp / "health").write_text('{"ok":true}')
    valid = {"db": {"ok": True, "roles_ok": True}, "last_tick": "2026-12-16T00:00:00Z",
             "last_publication": {"generation": "gen1"}, "fuse": {"ok": True, "lag_seconds": 1}}
    env = os.environ | {"PATH": str(tmp) + os.pathsep + os.environ["PATH"], "FAKE_DIR": str(tmp),
                        "IYI_DOCS_WORKER_URL": "https://worker-123.run.app", "IYI_DOCS_WORKER_TOKEN": "token",
                        "IYI_DOCS_SMOKE_TIMEOUT": "1"}
    def run(status):
        (tmp / "status").write_text(json.dumps(status))
        return subprocess.run(["bash", "scripts/docs-worker-smoke.sh"], cwd=root, env=env, capture_output=True)
    assert run(valid).returncode == 0
    assert (tmp / "tokens").read_text().splitlines() == ["mint", "mint"], "each worker request needs a fresh token"
    assert run(valid | {"last_publication": {"generation": ""}}).returncode == 0, "missing publication is advisory"
    for change in ({"db": {"ok": True, "roles_ok": False}}, {"fuse": {"ok": False, "lag_seconds": 1}}):
        assert run(valid | change).returncode != 0
