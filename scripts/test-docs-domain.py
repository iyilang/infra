#!/usr/bin/env python3
"""Exercise Docs domain DNS and Firebase states without cloud credentials."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

from docs_test_support import install_dns_fixture

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/docs-domain-ready.sh"
SKIP = "docs.iyi.dev not exposed yet: skipped"

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    calls = tmp / "calls"
    gcloud = bin_dir / "gcloud"
    gcloud.write_text('''#!/usr/bin/env python3
import os, sys
from pathlib import Path
with Path(os.environ["CALLS"]).open("a") as log: log.write("gcloud " + " ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:] != ["auth", "print-access-token"] or os.environ.get("TOKEN_FAILURE") == "true": sys.exit(1)
print("domain-test-token")
''', encoding="utf-8")
    curl = bin_dir / "curl"
    curl.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with Path(os.environ["CALLS"]).open("a") as log: log.write("curl " + " ".join(sys.argv[1:]) + "\\n")
if sys.stdin.read() != 'header = "Authorization: Bearer domain-test-token"\\n': sys.exit(2)
if os.environ.get("API_FAILURE") == "true": sys.exit(1)
if os.environ.get("BAD_JSON") == "true": print("not json"); sys.exit(0)
name = "projects/iyi-lang/sites/iyi-docs/customDomains/" + os.environ.get("DOMAIN_NAME", "docs.iyi.dev")
print(json.dumps({"name": name, "hostState": os.environ.get("HOST_STATE", "HOST_ACTIVE")}))
''', encoding="utf-8")
    for command in (gcloud, curl):
        command.chmod(0o755)
    env = os.environ | install_dns_fixture(tmp) | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "CALLS": str(calls),
    }

    def run(path=SCRIPT, **overrides):
        calls.write_text("", encoding="utf-8")
        result = subprocess.run(["bash", str(path)], cwd=ROOT, env=env | overrides, capture_output=True, text=True)
        log = calls.read_text(encoding="utf-8")
        assert "domain-test-token" not in log, "Hosting token leaked into argv"
        return result, log

    cases = (
        ({}, 0, False),
        ({"IYI_TEST_DNS_MODE": "ipv6"}, 0, False),
        ({"IYI_TEST_DNS_MODE": "nxdomain"}, 3, True),
        ({"IYI_TEST_DNS_MODE": "empty"}, 3, True),
        ({"IYI_TEST_DNS_MODE": "error"}, 1, False),
        ({"HOST_STATE": "HOST_UNHOSTED"}, 3, True),
        ({"HOST_STATE": "HOST_MISMATCH"}, 3, True),
        ({"HOST_STATE": "HOST_CONFLICT"}, 1, False),
        ({"HOST_STATE": "HOST_UNREACHABLE"}, 1, False),
        ({"HOST_STATE": "HOST_UNKNOWN"}, 1, False),
        ({"TOKEN_FAILURE": "true"}, 1, False),
        ({"API_FAILURE": "true"}, 1, False),
        ({"BAD_JSON": "true"}, 1, False),
        ({"DOMAIN_NAME": "wrong.iyi.dev"}, 1, False),
    )

    def cases_hold(path):
        for overrides, code, skipped in cases:
            result, log = run(path, **overrides)
            if result.returncode != code or (SKIP in result.stdout) != skipped:
                return False
            if overrides.get("IYI_TEST_DNS_MODE") in ("nxdomain", "empty", "error") and log:
                return False
        return True

    assert cases_hold(SCRIPT), "Docs DNS and domain state contract failed"
    original = SCRIPT.read_text(encoding="utf-8")
    for name, old, new in (
        ("NXDOMAIN not skipped", '        print("absent")', '        print("present")'),
        ("empty DNS not skipped", 'print("present" if any(item[0] in (socket.AF_INET, socket.AF_INET6) for item in addresses) else "absent")',
         'print("present")'),
        ("resolver errors skipped", 'absent = {socket.EAI_NONAME,', 'absent = {socket.EAI_AGAIN, socket.EAI_NONAME,'),
        ("IPv6-only exposure skipped", "item[0] in (socket.AF_INET, socket.AF_INET6)", "item[0] == socket.AF_INET"),
        ("unhosted domain exposed", "HOST_UNHOSTED|HOST_MISMATCH) echo 'docs.iyi.dev not exposed yet: skipped'; exit 3",
         "HOST_UNHOSTED) exit 0 ;;\n  HOST_MISMATCH) echo 'docs.iyi.dev not exposed yet: skipped'; exit 3"),
        ("mismatched domain exposed", "HOST_UNHOSTED|HOST_MISMATCH) echo 'docs.iyi.dev not exposed yet: skipped'; exit 3",
         "HOST_MISMATCH) exit 0 ;;\n  HOST_UNHOSTED) echo 'docs.iyi.dev not exposed yet: skipped'; exit 3"),
        ("conflict skipped", 'HOST_CONFLICT|HOST_UNREACHABLE) echo "Cannot verify Docs custom domain exposure: $state." >&2; exit 1',
         'HOST_CONFLICT) echo "docs.iyi.dev not exposed yet: skipped"; exit 3 ;;\n  HOST_UNREACHABLE) exit 1'),
        ("unreachable skipped", 'HOST_CONFLICT|HOST_UNREACHABLE) echo "Cannot verify Docs custom domain exposure: $state." >&2; exit 1',
         'HOST_UNREACHABLE) echo "docs.iyi.dev not exposed yet: skipped"; exit 3 ;;\n  HOST_CONFLICT) exit 1'),
        ("unknown status skipped", "*) echo 'Unknown Docs custom domain state.' >&2; exit 1",
         "*) echo 'docs.iyi.dev not exposed yet: skipped'; exit 3"),
        ("active domain skipped", 'HOST_ACTIVE) exit 0', "HOST_ACTIVE) echo 'docs.iyi.dev not exposed yet: skipped'; exit 3"),
    ):
        altered = original.replace(old, new, 1)
        assert altered != original, ("mutation did not apply", name)
        path = tmp / "mutant.sh"
        path.write_text(altered, encoding="utf-8")
        assert not cases_hold(path), ("domain mutation survived", name)
        print("mutation detected:", name)

print("Docs domain DNS and Firebase exposure states are classified safely.")
