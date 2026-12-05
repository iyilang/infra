#!/usr/bin/env python3
"""Exercise private proof mode selection and fail-closed completion."""
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    scripts = tmp / "scripts"
    scripts.mkdir()
    log = tmp / "calls"
    for name in ("preview", "candidate"):
        filename = "try-preview-smoke.sh" if name == "preview" else "try-candidate-proof.sh"
        (scripts / filename).write_text(
            f'printf "{name}\\n" >>"$CALLS"\nexit "${{PROOF_EXIT:-0}}"\n', encoding="utf-8")
    (scripts / "try-rollout.py").write_text(
        'import os,sys\nwith open(os.environ["CALLS"], "a") as f: f.write(" ".join(sys.argv[1:]) + "\\n")\n',
        encoding="utf-8")
    env = os.environ | {"TF_VAR_try_accounts_ready": "true", "CALLS": str(log)}
    script = root / "scripts/try-private-proof.sh"
    for mode, expected in (("closed", ["preview", "mark proven"]), ("zero-downtime", ["candidate"])):
        log.write_text("")
        result = subprocess.run(["bash", str(script)], cwd=tmp, env=env | {"IYI_TRY_MODE": mode},
                                capture_output=True, text=True)
        assert result.returncode == 0 and log.read_text().splitlines() == expected, (mode, result.stderr)
        log.write_text("")
        result = subprocess.run(["bash", str(script)], cwd=tmp,
                                env=env | {"IYI_TRY_MODE": mode, "PROOF_EXIT": "1"},
                                capture_output=True, text=True)
        assert result.returncode != 0 and log.read_text().splitlines() == [expected[0]]
    for mode in ("", "unknown"):
        log.write_text("")
        result = subprocess.run(["bash", str(script)], cwd=tmp, env=env | {"IYI_TRY_MODE": mode},
                                capture_output=True, text=True)
        assert result.returncode != 0 and log.read_text() == ""
    log.write_text("")
    result = subprocess.run(["bash", str(script)], cwd=tmp,
                            env=env | {"TF_VAR_try_accounts_ready": "false"},
                            capture_output=True, text=True)
    assert result.returncode == 0 and log.read_text() == ""
print("Private proof selects the release mode and never marks a failed proof.")
