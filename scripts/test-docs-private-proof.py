#!/usr/bin/env python3
"""Exercise the actual private Docs proof against controlled HTTP responses."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
PROOF = ROOT / "scripts/docs-private-proof.sh"

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
from urllib.parse import urlsplit
args = sys.argv[1:]
url = args[-1]
path = urlsplit(url).path
auth = "--config" in args
config = sys.stdin.read() if auth else ""
with Path(os.environ["CALLS"]).open("a", encoding="utf-8") as out:
    out.write(json.dumps({"url": url, "auth": auth, "args": args}) + "\\n")
if auth and config != 'header = "Authorization: Bearer proof-token"\\n':
    sys.exit(2)
if not auth and ("Cache-Control: no-cache" not in args or "Pragma: no-cache" not in args or "?docs-private-proof=" not in url):
    sys.exit(2)
mutant = os.environ.get("MUTANT", "")
csp = "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
headers = {"Content-Type": "text/html; charset=utf-8", "Content-Security-Policy": csp, "X-Content-Type-Options": "nosniff"}
status = 200
body = ""
if not auth:
    status = 403
    if mutant == "anonymous-open": status = 200
    if mutant == "anonymous-cache-age": headers["Age"] = "9"
    if mutant == "anonymous-cache-hit": headers["X-Cache"] = "HIT"
elif path == "/health":
    body = "broken" if mutant == "health" else "ok"
elif path == "/std":
    body = '<h1 class="docs-type-name">Standard library</h1>'
    if mutant == "std-page": body = "login"
    if mutant == "csp": headers["Content-Security-Policy"] = csp + "; script-src *"
    if mutant == "nosniff": headers.pop("X-Content-Type-Options")
elif path == "/std/json":
    body = '<h1 class="docs-type-name">std/json</h1>' if mutant != "module-page" else "error"
elif path == "/std/json/-/index.md":
    headers["Content-Type"] = "text/markdown; charset=utf-8" if mutant != "markdown-type" else "text/html"
    body = "# std/json\\n" if mutant != "markdown-body" else "not the docs"
elif path == "/std/json/-/exports.json":
    headers["Content-Type"] = "application/json; charset=utf-8" if mutant != "json-type" else "text/html"
    body = json.dumps({"compiler": "0.21.0" if mutant == "compiler" else "0.22.0",
                       "modules": [{"module": "other" if mutant == "module-export" else "json"}]})
elif path == "/docs-assets/docs.css":
    headers["Content-Type"] = "text/css; charset=utf-8" if mutant != "css-type" else "text/html"
    body = "@font-face{font-family:test}" if mutant != "css-body" else "error"
else:
    status = 200 if mutant == "store-status" else 404
    body = '<p class="build-state-copy">No module at ' + path[1:] + '.</p>'
    if mutant == "store-bytes": body = '{"compiler":"0.22.0","secret":"raw store"}'
header_text = 'HTTP/1.1 ' + str(status) + ' Status\\r\\n' + ''.join(k + ': ' + v + '\\r\\n' for k, v in headers.items())
if mutant == "duplicate-csp" and path == "/std": header_text += 'Content-Security-Policy: default-src *\\r\\n'
Path(args[args.index("--dump-header") + 1]).write_bytes((header_text + '\\r\\n').encode())
Path(args[args.index("--output") + 1]).write_text(body, encoding="utf-8")
print(status, end="")
''', encoding="utf-8")
    curl.chmod(0o755)
    calls = tmp / "calls"
    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "CALLS": str(calls),
        "TF_VAR_docs_accounts_ready": "true",
        "TF_VAR_service_images": json.dumps({"iyi-docs": "sha256:test"}),
        "MUTANT": "",
        "IYI_DOCS_PROOF_URL": "https://iyi-docs-example-uc.a.run.app",
        "IYI_DOCS_PROOF_TOKEN": "proof-token",
        "GITHUB_RUN_ID": "1234",
    }

    def run(**overrides):
        calls.write_text("", encoding="utf-8")
        result = subprocess.run(["bash", str(PROOF)], cwd=ROOT, env=env | overrides,
                                capture_output=True, text=True)
        return result, [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]

    result, log = run()
    assert result.returncode == 0, (result.stdout, result.stderr)
    paths = [entry["url"].split(".app", 1)[1].split("?", 1)[0] for entry in log]
    assert paths == ["/health", "/std", "/std/json", "/std/json/-/index.md",
                     "/std/json/-/exports.json", "/docs-assets/docs.css", "/current",
                     "/index/x", "/exports/x", "/builds/x", "/health"], paths
    assert all(entry["auth"] for entry in log[:-1]) and not log[-1]["auth"], log
    assert all("proof-token" not in json.dumps(entry["args"]) for entry in log), "token leaked in argv"

    for mutant in ("health", "std-page", "csp", "duplicate-csp", "nosniff", "module-page",
                   "markdown-type", "markdown-body", "json-type", "compiler", "module-export",
                   "css-type", "css-body", "store-status", "store-bytes", "anonymous-open",
                   "anonymous-cache-age", "anonymous-cache-hit"):
        result, _ = run(MUTANT=mutant)
        assert result.returncode != 0, f"unsafe response escaped: {mutant}"

    for overrides in ({"TF_VAR_docs_accounts_ready": "false"},
                      {"TF_VAR_service_images": "{}"},
                      {"IYI_DOCS_PROOF_URL": "https://evil.example"},
                      {"IYI_DOCS_PROOF_TOKEN": ""}):
        result, log = run(**overrides)
        assert result.returncode != 0 and not log, (overrides, result.stderr, log)

print("Docs private proof accepts the renderer contract and rejects unsafe HTTP mutations.")
