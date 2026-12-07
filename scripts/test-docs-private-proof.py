#!/usr/bin/env python3
"""Exercise both Docs proof modes against controlled HTTP responses."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
PROOF = ROOT / "scripts/docs-proof.sh"
GENERATION = "std-" + "a" * 64
EXPORT = "exports/sha256/" + "b" * 64 + ".json"
RECORD = "builds/std/@v/0.22.0/std/json/" + "c" * 64 + ".json"
STORE = ["current", f"index/{GENERATION}.json", EXPORT, RECORD]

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
public = os.environ.get("IYI_DOCS_PROOF_MODE") == "public"
if not auth and not public and ("Cache-Control: no-cache" not in args or "Pragma: no-cache" not in args or "?docs-private-proof=" not in url):
    sys.exit(2)
mutant = os.environ.get("MUTANT", "")
generation, export, record = os.environ["GENERATION"], os.environ["EXPORT"], os.environ["RECORD"]
store = {"/current": "index/" + generation + ".json " + "d" * 64 + "\\n",
         "/index/" + generation + ".json": '{"generation":"' + generation + '","schema":1}',
         "/" + export: '{"compiler":"0.22.0","package":"std","modules":[]}',
         "/" + record: '{"module":"std/json","status":"built"}'}
def renderer_404(raw):
    page = ('<!doctype html><html lang="en" data-theme="dark"><head><title>Page not found | iyi docs</title></head>'
            '<body><main><section class="docs-page build-state"><h1 class="docs-type-name">Page not found</h1>'
            '<p class="build-state-copy">No module at ' + raw + '.</p></section></main>'
            '<footer><a href="/' + raw + '/-/index.md">Markdown</a> <a href="/' + raw + '/-/exports.json">JSON</a></footer></body></html>')
    if mutant == "everywhere-json":
        page = page.replace("</body>", '{\\n"module": "std/json"\\n}</body>')
    if mutant == "everywhere-pointer":
        page = page.replace("</body>", "index/" + generation + ".json</body>")
    return page
csp = "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
headers = {"Content-Type": "text/html; charset=utf-8", "Content-Security-Policy": csp,
           "X-Content-Type-Options": "nosniff", "Referrer-Policy": "strict-origin-when-cross-origin",
           "X-Robots-Tag": "noindex, nofollow"}
status = 200
body = ""
if not auth and not public:
    status = 403
    if mutant == "anonymous-open": status = 200
    if mutant == "anonymous-cache-age": headers["Age"] = "9"
    if mutant == "anonymous-cache-hit": headers["X-Cache"] = "HIT"
elif path == "/health":
    body = "broken" if mutant == "health" else "ok"
elif path == "/std":
    body = '<h1 class="docs-type-name">Standard library</h1> in 17 groups Text and strings std/json'
    if mutant == "std-page": body = "login"
    if mutant == "std-groups": body = body.replace("in 17 groups", "in 1 group")
    if mutant == "csp": headers["Content-Security-Policy"] = csp + "; script-src *"
    if mutant == "nosniff": headers.pop("X-Content-Type-Options")
    if mutant == "noindex": headers.pop("X-Robots-Tag")
    if mutant == "referrer": headers["Referrer-Policy"] = "unsafe-url"
elif path == "/browse":
    body = '<h1 class="docs-type-name">Browse documentation</h1> in 17 groups std/json'
    if mutant == "browse-groups": body = "Browse documentation"
elif path == "/packages":
    body = "No community packages are documented here yet."
    if mutant == "packages-empty": body = "Packages"
elif path == "/std/json":
    body = '<h1 class="docs-type-name">std/json</h1>' if mutant != "module-page" else "error"
elif path == "/std/json/-/index.md":
    headers["Content-Type"] = "text/markdown; charset=utf-8" if mutant != "markdown-type" else "text/html"
    body = "# std/json\\n" if mutant != "markdown-body" else "not the docs"
elif path == "/std/json/-/exports.json":
    headers["Content-Type"] = "application/json; charset=utf-8" if mutant != "json-type" else "text/html"
    body = json.dumps({"compiler": "0.21.0" if mutant == "compiler" else "0.22.0",
                       "modules": [{"module": "other" if mutant == "module-export" else "json"}]})
elif path == "/std/-/exports.json":
    headers["Content-Type"] = "application/json; charset=utf-8" if mutant != "index-type" else "text/html"
    mapped_export = export if mutant != "index-export-path" else export.replace("sha256/", "sha256/../")
    module = {"module": "std/json", "status": "empty" if mutant == "index-module-state" else "built",
              "exports": export if mutant != "index-export-mismatch" else export.replace("b", "e"),
              "record": record.replace("/std/json/", "/std/json/../") if mutant == "index-record-path" else record}
    modules = [] if mutant == "index-missing-module" else [module]
    if mutant == "index-duplicate-module": modules.append(module)
    objects = [p for p in (export, record)
               if not (mutant == "index-unlisted-export" and p == export)
               and not (mutant == "index-unlisted-record" and p == record)]
    if mutant == "index-duplicate-export-not-record": objects = [export, export]
    if mutant == "index-duplicate-record-not-export": objects = [record, record]
    index = {"generation": "nightly" if mutant == "index-generation" else generation,
             "compiler": {"version": "0.21.0" if mutant == "index-compiler" else "0.22.0"},
             "std": {"modules": modules, "exports": {"std/json": mapped_export}},
             "objects": [{"path": p} for p in objects]}
    body = "not-json" if mutant == "index-json" else json.dumps(index)
elif path == "/docs-assets/docs.css":
    headers["Content-Type"] = "text/css; charset=utf-8" if mutant != "css-type" else "text/html"
    body = "@font-face{font-family:test}" if mutant != "css-body" else "error"
else:
    status = 404
    body = renderer_404(path[1:])
    if path == "/docs-proof-absent":
        if mutant == "control-not-renderer": body = "<html>Not Found</html>"
        if mutant == "control-status": status = 200
        if mutant == "control-type": headers["Content-Type"] = "application/json"
        if mutant == "control-extra-token": body = body.replace("</body>", "docs-proof-absent</body>")
        if mutant == "control-extra-byte": body += "x"
    if path in store:
        kind = {"/current": "current", "/" + record: "record", "/" + export: "export"}.get(path, "index")
        if mutant in ("store-status", "status-" + kind): status = 200
        if mutant == "type-" + kind: headers["Content-Type"] = "application/json"
        if mutant == "store-raw": body = store[path]
        if mutant == "mixed-" + kind: body += store[path]
        if mutant == "mixed-inside-" + kind: body = body.replace("</body>", store[path] + "</body>")
        if mutant == "detail-" + kind: body = body.replace("No module at", "No standard library module at")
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
        "IYI_DOCS_PROOF_MODE": "private",
        "GENERATION": GENERATION, "EXPORT": EXPORT, "RECORD": RECORD,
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
                     "/std/json/-/exports.json", "/docs-assets/docs.css", "/std/-/exports.json",
                     "/docs-proof-absent", *("/" + p for p in STORE), "/health"], paths
    assert all(entry["auth"] for entry in log[:-1]) and not log[-1]["auth"], log
    assert all("proof-token" not in json.dumps(entry["args"]) for entry in log), "token leaked in argv"

    alternate = {"GENERATION": "std-" + "d" * 64,
                 "EXPORT": "exports/sha256/" + "e" * 64 + ".json",
                 "RECORD": "builds/std/@v/0.22.0/std/json/" + "f" * 64 + ".json"}
    result, log = run(**alternate)
    assert result.returncode == 0, (result.stdout, result.stderr)
    paths = [entry["url"].split(".app", 1)[1].split("?", 1)[0] for entry in log]
    assert paths[8:12] == ["/current", "/index/" + alternate["GENERATION"] + ".json",
                           "/" + alternate["EXPORT"], "/" + alternate["RECORD"]], paths

    for mutant in ("health", "std-page", "csp", "duplicate-csp", "nosniff", "module-page",
                   "markdown-type", "markdown-body", "json-type", "compiler", "module-export",
                   "css-type", "css-body", "index-type", "index-json", "index-generation",
                   "index-compiler", "index-missing-module", "index-duplicate-module",
                   "index-module-state", "index-export-path", "index-export-mismatch",
                   "index-record-path", "index-unlisted-export", "index-unlisted-record",
                   "index-duplicate-export-not-record", "index-duplicate-record-not-export",
                   "control-not-renderer", "control-status", "control-type", "control-extra-token",
                   "control-extra-byte", "store-raw", "anonymous-open",
                   "anonymous-cache-age", "anonymous-cache-hit"):
        result, _ = run(MUTANT=mutant)
        assert result.returncode != 0, f"unsafe response escaped: {mutant}"

    for mutant in ("everywhere-json", "everywhere-pointer"):
        result, _ = run(MUTANT=mutant)
        assert result.returncode != 0 and "contains store bytes" in result.stderr, (mutant, result.stderr)

    for kind, path in zip(("current", "index", "export", "record"), STORE):
        for fault in ("mixed", "mixed-inside", "detail", "status", "type"):
            mutant = fault + "-" + kind
            result, log = run(MUTANT=mutant)
            assert result.returncode != 0, f"unsafe response escaped: {mutant}"
            assert log[-1]["url"].endswith("/" + path), (mutant, log[-1])
            if fault in ("mixed", "mixed-inside", "detail"):
                assert f"Docs /{path} did not return the renderer's exact 404 page." in result.stderr, (mutant, result.stderr)

    for overrides in ({"TF_VAR_docs_accounts_ready": "false"},
                      {"TF_VAR_service_images": "{}"},
                      {"IYI_DOCS_PROOF_URL": "https://evil.example"},
                      {"IYI_DOCS_PROOF_TOKEN": ""}):
        result, log = run(**overrides)
        assert result.returncode != 0 and not log, (overrides, result.stderr, log)

    public_env = {"IYI_DOCS_PROOF_MODE": "public", "IYI_DOCS_PROOF_URL": "", "IYI_DOCS_PROOF_TOKEN": ""}
    result, log = run(**public_env)
    assert result.returncode == 0, ("public Hosting proof failed", result.stderr)
    assert log and all(not entry["auth"] and entry["url"].startswith("https://iyi-docs.web.app/")
                       for entry in log), "public Hosting proof must use anonymous requests"
    paths = [entry["url"].split(".app", 1)[1] for entry in log]
    assert paths == ["/health", "/std", "/browse", "/packages", "/std/json",
                     "/std/json/-/index.md", "/std/json/-/exports.json", "/docs-assets/docs.css",
                     "/std/-/exports.json", "/docs-proof-absent", *("/" + p for p in STORE)], paths
    for mutant in ("health", "std-page", "std-groups", "browse-groups", "packages-empty",
                   "csp", "duplicate-csp", "nosniff", "noindex", "referrer", "module-page",
                   "index-json", "store-raw", "mixed-current", "mixed-index", "mixed-export", "mixed-record"):
        result, _ = run(**(public_env | {"MUTANT": mutant}))
        assert result.returncode != 0, f"public proof accepted unsafe response: {mutant}"
    for overrides in ({"IYI_DOCS_PROOF_TOKEN": "not-anonymous"},
                      {"IYI_DOCS_PROOF_URL": "https://evil.example"},
                      {"TF_VAR_docs_accounts_ready": "false"},
                      {"TF_VAR_service_images": "{}"}):
        result, log = run(**(public_env | overrides))
        assert result.returncode != 0 and not log, (overrides, result.stderr, log)

print("Docs private and public proofs reject unsafe HTTP mutations.")
