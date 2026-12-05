#!/usr/bin/env python3
"""Exercise origin selection and custom-domain readiness using local fakes."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/public-bases.sh"
DEFAULT = "default https://iyi-guides.web.app https://iyi-try.web.app"
CUSTOM = "custom https://guides.iyi.dev https://try.iyi.dev"
PAIR = {"iyi-guides": "https://guides.iyi.dev", "iyi-try": "https://try.iyi.dev"}
HOSTING = {"iyi-guides": "https://iyi-guides.web.app", "iyi-try": "https://iyi-try.web.app"}

FAKE = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
from urllib.parse import urlsplit
command = Path(sys.argv[0]).name
args = sys.argv[1:]
with Path(os.environ["CALLS"]).open("a", encoding="utf-8") as f:
    f.write(json.dumps([command, *args]) + "\n")
if command == "timeout":
    os.execvp(args[1], args[1:])
if command == "gcloud":
    if os.environ.get("TOKEN_FAIL") == "true": sys.exit(1)
    print(os.environ.get("FAKE_TOKEN", "fake-access-token"))
    sys.exit(0)
if command == "curl":
    if os.environ.get("CURL_FAIL") == "true": sys.exit(22)
    if "fake-access-token" in " ".join(args) or "Authorization: Bearer fake-access-token" not in sys.stdin.read():
        sys.exit(2)
    parts = urlsplit(args[-1]).path.split("/")
    site, domain = parts[5], parts[7]
    overrides = json.loads(os.environ.get("OVERRIDES", "{}"))
    obj = {"name": "projects/iyi-lang/sites/" + site + "/customDomains/" + domain,
           "ownershipState": "OWNERSHIP_ACTIVE", "hostState": "HOST_ACTIVE", "cert": {"state": "CERT_ACTIVE"}}
    for key, value in overrides.items():
        if value == "__absent__": obj.pop(key, None)
        else: obj[key] = value
    if "RAW_RESULT" in os.environ: print(os.environ["RAW_RESULT"])
    else: print(json.dumps(obj))
    sys.exit(0)
sys.exit(2)
'''

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    fake = tmp / "fake"
    fake.write_text(FAKE, encoding="utf-8")
    fake.chmod(0o755)
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    for name in ("gcloud", "curl", "timeout"):
        (bin_dir / name).symlink_to(fake)
    calls = tmp / "calls"
    env = os.environ.copy()
    env.pop("TF_VAR_public_base_urls", None)
    env.update({"PATH": str(bin_dir) + os.pathsep + env["PATH"], "CALLS": str(calls)})

    def run(value=None, mode="resolve", *, target=SCRIPT, **extra):
        calls.write_text("", encoding="utf-8")
        case_env = env | extra
        if value is not None:
            case_env["TF_VAR_public_base_urls"] = value if isinstance(value, str) else json.dumps(value)
        result = subprocess.run(["bash", str(target), mode], env=case_env, capture_output=True, text=True)
        log = calls.read_text(encoding="utf-8")
        assert "fake-access-token" not in log + result.stdout + result.stderr
        return result, log

    for value, expected in ((None, DEFAULT), ({}, DEFAULT), ({"iyi-proxy": "https://proxy.example"}, DEFAULT),
                            (HOSTING, DEFAULT), (PAIR, CUSTOM), (PAIR | {"iyi-proxy": "https://proxy.example"}, CUSTOM)):
        result, log = run(value)
        assert result.returncode == 0 and result.stdout.strip() == expected and not log, (value, result.stderr)
    for value in ("", " ", "null", "[]", '"text"', '{} {}', '{',
                  {"iyi-guides": PAIR["iyi-guides"]}, {"iyi-try": PAIR["iyi-try"]},
                  {"iyi-guides": None, "iyi-try": PAIR["iyi-try"]},
                  {"iyi-guides": PAIR["iyi-guides"] + "/", "iyi-try": PAIR["iyi-try"]},
                  {"iyi-guides": "http://guides.iyi.dev", "iyi-try": PAIR["iyi-try"]},
                  {"iyi-guides": PAIR["iyi-try"], "iyi-try": PAIR["iyi-guides"]},
                  {"iyi-guides": HOSTING["iyi-guides"], "iyi-try": PAIR["iyi-try"]}):
        result, log = run(value)
        assert result.returncode != 0 and not result.stdout and not log, (value, result.stdout, result.stderr)
    result, _ = run({}, "unknown")
    assert result.returncode == 2
    result, log = run({}, "active")
    assert result.returncode != 0 and not log

    for overrides in ({}, {"cert": {"state": "CERT_EXPIRING_SOON"}}):
        result, log = run(PAIR, "active", OVERRIDES=json.dumps(overrides))
        assert result.returncode == 0 and log.count('"curl"') == 2, (result.stderr, log)
    invalid = [
        {"ownershipState": state} for state in ("OWNERSHIP_PENDING", "OWNERSHIP_MISSING", "__absent__")
    ] + [{"hostState": state} for state in ("HOST_UNHOSTED", "HOST_CONFLICT", "__absent__")]
    invalid += [{"cert": {"state": state}} for state in ("CERT_VALIDATING", "CERT_PROPAGATING", "CERT_EXPIRED")]
    invalid += [{"cert": "__absent__"}, {"deleteTime": "2026-12-01T00:00:00Z"},
                {"name": "projects/iyi-lang/sites/iyi-try/customDomains/try.iyi.dev"}]
    for overrides in invalid:
        result, _ = run(PAIR, "active", OVERRIDES=json.dumps(overrides))
        assert result.returncode != 0, (overrides, result.stdout)
    valid_response = json.dumps({"name": "projects/iyi-lang/sites/iyi-guides/customDomains/guides.iyi.dev",
                                 "ownershipState": "OWNERSHIP_ACTIVE", "hostState": "HOST_ACTIVE",
                                 "cert": {"state": "CERT_ACTIVE"}})
    for extra in ({"RAW_RESULT": "[]"}, {"RAW_RESULT": "bad"},
                  {"RAW_RESULT": valid_response + "\n{}"}, {"CURL_FAIL": "true"},
                  {"TOKEN_FAIL": "true"}, {"FAKE_TOKEN": "line-one\nline-two"}):
        result, _ = run(PAIR, "active", **extra)
        assert result.returncode != 0, (extra, result.stdout)

    original = SCRIPT.read_text(encoding="utf-8")
    for old, replacement, overrides in (
        ('.ownershipState == "OWNERSHIP_ACTIVE"', 'true', {"ownershipState": "OWNERSHIP_MISSING"}),
        ('.hostState == "HOST_ACTIVE"', 'true', {"hostState": "HOST_UNHOSTED"}),
        ('(.cert.state == "CERT_ACTIVE" or .cert.state == "CERT_EXPIRING_SOON")', 'true', {"cert": {"state": "CERT_VALIDATING"}}),
        ('.deleteTime == null', 'true', {"deleteTime": "2026-12-01T00:00:00Z"}),
    ):
        mutant = tmp / "mutant.sh"
        changed = original.replace(old, replacement)
        assert changed != original
        mutant.write_text(changed, encoding="utf-8")
        real, _ = run(PAIR, "active", OVERRIDES=json.dumps(overrides))
        broken, _ = run(PAIR, "active", target=mutant, OVERRIDES=json.dumps(overrides))
        assert real.returncode != 0 and broken.returncode == 0, (old, real.stderr, broken.stderr)

print("Public bases resolve defaults and require active selected custom domains; readiness mutants detected.")
