#!/usr/bin/env python3
"""Exercise the private and public Docs proofs against controlled HTTP responses."""
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urlsplit

from docs_test_support import install_dns_fixture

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
query = urlsplit(url).query
auth = "--config" in args
public = os.environ.get("IYI_DOCS_PROOF_MODE", "private") == "public"
host = urlsplit(url).hostname
config = sys.stdin.read() if auth else ""
with Path(os.environ["CALLS"]).open("a", encoding="utf-8") as out:
    out.write(json.dumps({"url": url, "auth": auth, "args": args}) + "\\n")
if host == "firebasehosting.googleapis.com":
    if config != 'header = "Authorization: Bearer domain-test-token"\\n': sys.exit(2)
    if os.environ.get("DOMAIN_API_FAIL") == "true": sys.exit(1)
    print(json.dumps({"name": "projects/iyi-lang/sites/iyi-docs/customDomains/docs.iyi.dev",
                      "hostState": os.environ.get("HOST_STATE", "HOST_ACTIVE")}))
    sys.exit(0)
if auth and config != 'header = "Authorization: Bearer proof-token"\\n':
    sys.exit(2)
if not auth and not public and ("Cache-Control: no-cache" not in args or "Pragma: no-cache" not in args or "?docs-private-proof=" not in url):
    sys.exit(2)
if public and ("Cache-Control: no-cache" not in args or "Pragma: no-cache" not in args):
    sys.exit(2)
mutant = os.environ.get("MUTANT", "")
if public and auth:
    sys.exit(2)
if mutant == "tls-invalid" and not ({"-k", "--insecure"} & set(args)):
    sys.exit(60)
generation, export, record = os.environ["GENERATION"], os.environ["EXPORT"], os.environ["RECORD"]
pipeline = os.environ.get("TEST_PIPELINE", "dark")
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
headers = {"Content-Type": "text/html; charset=utf-8", "Content-Security-Policy": csp, "X-Content-Type-Options": "nosniff"}
status = 200
body = ""
if not auth and not public:
    status = 403
    if mutant == "anonymous-open": status = 200
    if mutant in ("anonymous-cache-age", "anonymous-cache-age-nospace"): headers["Age"] = "9"
    if mutant in ("anonymous-cache-hit", "anonymous-cache-hit-nospace"): headers["X-Cache"] = "HIT"
elif path == "/health":
    body = "broken" if mutant == "health" else "ok"
elif path == "/":
    body = '<h1 class="docs-type-name">iyi documentation</h1> in 17 groups'
elif path == "/robots.txt":
    headers["Content-Type"] = "text/plain; charset=utf-8"
    body = "User-agent: *\\nAllow: /\\nSitemap: https://docs.iyi.dev/sitemap.xml\\n"
    if mutant == "robots-blocked": body = body.replace("Allow: /", "Disallow: /")
    if mutant == "robots-wrong-sitemap": body = body.replace("https://docs.iyi.dev/", "https://elsewhere.example/")
elif path == "/sitemap.xml":
    headers["Content-Type"] = "application/xml; charset=utf-8"
    paths = ("/", "/std", "/browse", "/packages", "/std/json")
    if pipeline == "on": paths += ("/github.com/iyilang/db",)
    body = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + "".join(
        '<url><loc>https://docs.iyi.dev' + item + '</loc></url>' for item in paths) + '</urlset>'
    if mutant == "sitemap-extra-wrong-host":
        body = body.replace('</urlset>', '<url><loc>https://evil.example/pkg</loc></url></urlset>')
    if mutant == "sitemap-missing-page": body = body.replace("<url><loc>https://docs.iyi.dev/std/json</loc></url>", "")
    if mutant == "sitemap-wrong-host": body = body.replace("https://docs.iyi.dev/std/json", "https://elsewhere.example/std/json")
    if mutant == "sitemap-invalid": body = "not xml"
elif path == "/std":
    body = '<h1 class="docs-type-name">Standard library</h1> in 17 groups Text and strings'
    if mutant == "std-page": body = "login"
    if mutant == "std-groups": body = body.replace("in 17 groups", "")
    if mutant == "std-category": body = body.replace("Text and strings", "")
    if mutant == "csp": headers["Content-Security-Policy"] = csp + "; script-src *"
    if mutant == "nosniff": headers.pop("X-Content-Type-Options")
elif path == "/browse":
    body = ('<h1 class="docs-type-name">Browse documentation</h1> ' +
            ('<a class="package-name" href="/github.com/iyilang/db">db</a>' if pipeline == "on" and mutant != "empty-index-consistent"
             else 'No community packages are documented here yet.'))
    if mutant == "browse-status": status = 404
    if mutant == "browse-type": headers["Content-Type"] = "text/plain"
    if mutant == "browse-heading": body = "No community packages are documented here yet."
    if mutant == "browse-empty": body = '<h1 class="docs-type-name">Browse documentation</h1>'
    if mutant == "browse-nonempty": body = '<h1 class="docs-type-name">Browse documentation</h1><a class="package-name" href="/github.com/iyilang/db">db</a>'
elif path == "/packages":
    body = ('<a class="package-name" href="/github.com/iyilang/db">db</a>' if pipeline == "on" and mutant != "empty-index-consistent"
            else "No community packages are documented here yet.")
    if mutant == "packages-status": status = 404
    if mutant == "packages-type": headers["Content-Type"] = "text/plain"
    if mutant == "packages-empty": body = "Packages"
    if mutant == "packages-nonempty": body = '<a class="package-name" href="/github.com/iyilang/db">db</a>'
elif path == "/search":
    body = '<h1 class="docs-type-name">Search documentation</h1><a href="/std/json">std/json</a>'
    if urlsplit(url).query != "q=json": status = 400
    if mutant == "search-status": status = 503
    if mutant == "search-type": headers["Content-Type"] = "text/plain"
    if mutant == "search-heading": body = '<a href="/std/json">std/json</a>'
    if mutant == "search-result": body = '<h1 class="docs-type-name">Search documentation</h1>'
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
    index = {"generation": "nightly" if mutant == "index-generation" else ("../escape" if mutant == "index-unsafe-generation" else generation),
             "compiler": {"version": "0.21.0" if mutant == "index-compiler" else "0.22.0"},
             "std": {"modules": modules, "exports": {"std/json": mapped_export}},
             "objects": [{"path": p} for p in objects]}
    if pipeline == "on":
        index["modules"] = [] if mutant in ("index-community-missing", "empty-index-consistent") else [
            {"module": "github.com/iyilang/app", "kind": "application", "listed": True, "versions": [{"tag": "v1.0.0"}]},
            {"module": "github.com/iyilang/hidden", "listed": False, "versions": [{"tag": "v1.0.0"}]},
            {"module": "github.com/iyilang/db", "listed": True, "versions": [{"tag": "v1.0.0"}]}]
        if mutant == "index-applications-only": index["modules"] = index["modules"][:2]
        if mutant == "index-community-untagged": index["modules"][-1]["versions"] = []
        if mutant == "index-community-invalid": index["modules"] = None
    body = "not-json" if mutant == "index-json" else json.dumps(index)
elif path == "/chrome/fonts.css":
    headers["Content-Type"] = "text/css; charset=utf-8" if mutant != "css-type" else "text/html"
    body = "@font-face{font-family:test}" if mutant != "css-body" else "error"
else:
    status = 404
    body = renderer_404(path[1:])
    if path.startswith("/docs-proof-"):
        if mutant == "control-not-renderer": body = "<html>secret-probe::error::untrusted-body</html>"
        if mutant == "control-status": status = 200
        if mutant == "control-type": headers["Content-Type"] = "application/json"
        if mutant == "control-extra-token": body = body.replace("</body>", path[1:] + "</body>")
        if mutant == "control-extra-byte": body += "x"
    if path in store:
        kind = {"/current": "current", "/" + record: "record", "/" + export: "export"}.get(path, "index")
        if mutant in ("store-status", "status-" + kind): status = 200
        if mutant == "type-" + kind: headers["Content-Type"] = "application/json"
        if mutant == "store-raw": body = store[path]
        if mutant == "mixed-" + kind: body += store[path]
        if mutant == "mixed-inside-" + kind: body = body.replace("</body>", store[path] + "</body>")
        if mutant == "detail-" + kind: body = body.replace("No module at", "No standard library module at")
        if mutant == "diagnostic-store-body" and path == "/current": body += "secret-probe::error::untrusted-body"
if public:
    indexable = host == "docs.iyi.dev" and path in ("/", "/std", "/browse", "/packages", "/std/json") and status == 200
    if indexable:
        body += '<link rel="canonical" href="https://docs.iyi.dev' + path + '">'
    else:
        headers["X-Robots-Tag"] = "noindex, nofollow"
    wanted = os.environ.get("MUTANT_PATH", "/std")
    target = host == os.environ.get("MUTANT_HOST", "iyi-docs.web.app") and (
        path == wanted or (wanted == "@control" and path.startswith("/docs-proof-")))
    if target and indexable and mutant == "canonical-noindex": headers["X-Robots-Tag"] = "noindex, nofollow"
    if target and indexable and mutant == "canonical-scoped": headers["X-Robots-Tag"] = "googlebot: noindex"
    if target and indexable and mutant == "canonical-nofollow": headers["X-Robots-Tag"] = "nofollow"
    if target and indexable and mutant == "canonical-meta": body += '<meta name="robots" content="noindex">'
    if target and indexable and mutant == "canonical-bot-meta": body += '<meta name="googlebot" content="nofollow">'
    if target and indexable and mutant == "canonical-missing": body = body.replace('rel="canonical"', 'rel="alternate"')
    if target and indexable and mutant == "canonical-wrong-host": body = body.replace("https://docs.iyi.dev/", "https://docs.iyi.dev.evil.example/")
    if target and indexable and mutant == "canonical-wrong-path": body = body.replace('href="https://docs.iyi.dev', 'href="https://docs.iyi.dev/wrong')
    if target and indexable and mutant == "canonical-duplicate": body += '<link rel="canonical" href="https://docs.iyi.dev' + path + '">'
    if target and mutant == "robots-invalid": headers["X-Robots-Tag"] = "index, x-noindex"
    if target and mutant == "robots-scoped": headers["X-Robots-Tag"] = "googlebot: noindex, nofollow"
    if target and mutant == "robots-late-scope": headers["X-Robots-Tag"] = "nofollow, googlebot: follow, noindex"
    if target and mutant == "robots-missing": headers.pop("X-Robots-Tag")
    if target and mutant == "robots-reordered": headers["X-Robots-Tag"] = "NoFollow, NoIndex"
    if target and mutant == "redirect" and not ({"-L", "--location", "--location-trusted"} & set(args)):
        status = 302
        headers["Location"] = "https://elsewhere.example/"
    if target and mutant in ("cache-age", "cache-age-nospace"): headers["Age"] = "9"
    if target and mutant in ("cache-hit", "cache-hit-nospace"): headers["X-Cache"] = "HIT"
    if target and mutant in ("cache-proxy-hit", "cache-proxy-hit-nospace"): headers["X-Proxy-Cache"] = "HIT"
    if target and mutant in ("cache-miss", "cache-miss-nospace"):
        headers["Age"] = "0"
        headers["X-Cache"] = "MISS"
    if target and path in store and mutant.startswith("store-cached"):
        if not query:
            headers["X-Cache"] = "HIT"
            if mutant == "store-cached-canonical-unsafe": body = store[path]
            if mutant == "store-cached-canonical-noindex": headers.pop("X-Robots-Tag")
        else:
            if mutant == "store-cached-fresh-unsafe": body = store[path]
            if mutant == "store-cached-fresh-noindex": headers.pop("X-Robots-Tag")
            if mutant == "store-cached-fresh-hit": headers["X-Cache"] = "HIT"
            if mutant == "store-cached-fresh-type": headers["Content-Type"] = "application/json"
            if mutant == "store-cached-fresh-status": status = 200
    if host == "iyi-docs.web.app" and path == "/docs-proof-absent":
        headers.pop("X-Robots-Tag")
        headers["Age"] = "900"
        headers["X-Cache"] = "HIT"
        body = "<html>Stale Hosting 404</html>"
if mutant == "diagnostic-redirect" and auth and path == "/std":
    status = 302
    headers["Location"] = "https://elsewhere.example/?token=secret-probe::error::redirect"
    headers["Cache-Control"] = "secret-probe::warning::header"
    headers["X-Cache"] = "MISS secret-probe::error::cache"
if mutant == "diagnostic-content-type" and auth and path == "/std":
    headers["Content-Type"] = "secret-probe::error::content-type"
header_text = 'HTTP/1.1 ' + str(status) + ' Status\\r\\n' + ''.join(k + ': ' + v + '\\r\\n' for k, v in headers.items())
if mutant.endswith("-nospace"):
    for name in ("Age", "X-Cache", "X-Proxy-Cache"):
        header_text = header_text.replace(name + ": ", name + ":")
if mutant == "duplicate-csp" and path == "/std": header_text += 'Content-Security-Policy: default-src *\\r\\n'
Path(args[args.index("--dump-header") + 1]).write_bytes((header_text + '\\r\\n').encode())
Path(args[args.index("--output") + 1]).write_text(body, encoding="utf-8")
print(status, end="")
''', encoding="utf-8")
    curl.chmod(0o755)
    gcloud = bin_dir / "gcloud"
    gcloud.write_text('''#!/usr/bin/env bash
[[ "$*" == "auth print-access-token" ]] || exit 1
echo domain-test-token
''', encoding="utf-8")
    gcloud.chmod(0o755)
    calls = tmp / "calls"
    env = os.environ | install_dns_fixture(tmp) | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "CALLS": str(calls),
        "TF_VAR_docs_accounts_ready": "true",
        "TF_VAR_service_images": json.dumps({"iyi-docs": "sha256:test"}),
        "MUTANT": "",
        "GENERATION": GENERATION, "EXPORT": EXPORT, "RECORD": RECORD,
        "IYI_DOCS_PROOF_URL": "https://iyi-docs-example-uc.a.run.app",
        "IYI_DOCS_PROOF_TOKEN": "proof-token",
        "GITHUB_RUN_ID": "1234",
    }

    workspace = tmp / "workspace"
    workspace.mkdir()
    (workspace / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
    (workspace / "deploy").mkdir()
    (workspace / "deploy/custom-domains.json").write_bytes((ROOT / "deploy/custom-domains.json").read_bytes())

    def run(script=PROOF, **overrides):
        calls.write_text("", encoding="utf-8")
        pipeline = overrides.get("TEST_PIPELINE", "dark")
        public = pipeline == "on" or overrides.get("IYI_DOCS_PROOF_MODE", "private") == "public"
        (workspace / "deploy/docs.json").write_text(json.dumps({"public": public, "pipeline": pipeline, "on_demand": False}))
        if pipeline == "on" and "GENERATION" not in overrides:
            overrides["GENERATION"] = "20261218T161517Z-af6ed1298c4f"
        result = subprocess.run(["bash", str(script)], cwd=workspace, env=env | overrides,
                                capture_output=True, text=True)
        return result, [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]

    public_options = {"IYI_DOCS_PROOF_MODE": "public", "IYI_DOCS_PROOF_TOKEN": "",
                      "TF_VAR_custom_domains_enabled": "false"}

    def check_safe_diagnostics():
        for mutant in ("diagnostic-redirect", "diagnostic-content-type"):
            result, _ = run(MUTANT=mutant)
            output = result.stdout + result.stderr
            assert result.returncode != 0 and "Docs response:" in output, (mutant, output)
            assert "secret-probe" not in output and "::error::" not in output and "::warning::" not in output, (mutant, output)
            if mutant == "diagnostic-redirect":
                assert "Docs redirect location: present." in output, output

    def check_no_space_cache_headers():
        for mutant in ("cache-age-nospace", "cache-hit-nospace", "cache-proxy-hit-nospace"):
            result, _ = run(**public_options, MUTANT=mutant, MUTANT_PATH="@control")
            assert result.returncode != 0 and "may have been cached" in result.stderr, (mutant, result.stderr)
        for mutant in ("anonymous-cache-age-nospace", "anonymous-cache-hit-nospace"):
            result, _ = run(MUTANT=mutant)
            assert result.returncode != 0 and "Anonymous Docs refusal may have been cached" in result.stderr, (mutant, result.stderr)
        result, _ = run(**public_options, MUTANT="cache-miss-nospace", MUTANT_PATH="@control")
        assert result.returncode == 0, ("valid no-space cache fields rejected", result.stderr)

    def check_cached_store_paths():
        for object_path in STORE:
            target = "/" + object_path
            options = public_options | {"MUTANT_HOST": "iyi-docs.web.app", "MUTANT_PATH": target}
            result, requests = run(**options, MUTANT="store-cached")
            relevant = [urlsplit(entry["url"]) for entry in requests
                        if urlsplit(entry["url"]).hostname == "iyi-docs.web.app" and urlsplit(entry["url"]).path == target]
            assert result.returncode == 0, ("cached canonical denial should be refreshed", target, result.stderr)
            assert len(relevant) == 2 and not relevant[0].query and re.fullmatch(r"docs-proof=docs-proof-[0-9a-f]{32}", relevant[1].query), relevant
        options = public_options | {"MUTANT_HOST": "iyi-docs.web.app", "MUTANT_PATH": "/current"}
        for mutant in ("store-cached-canonical-unsafe", "store-cached-canonical-noindex",
                       "store-cached-fresh-unsafe", "store-cached-fresh-noindex",
                       "store-cached-fresh-hit", "store-cached-fresh-type", "store-cached-fresh-status"):
            result, requests = run(**options, MUTANT=mutant)
            relevant = [urlsplit(entry["url"]) for entry in requests
                        if urlsplit(entry["url"]).hostname == "iyi-docs.web.app" and urlsplit(entry["url"]).path == "/current"]
            assert result.returncode != 0, ("unsafe cached store response accepted", mutant)
            assert len(relevant) == (1 if "canonical" in mutant else 2), (mutant, relevant)
            assert not relevant[0].query and (len(relevant) == 1 or relevant[1].query), (mutant, relevant)

    def check_404_failure_diagnostics():
        for mutant, marker in (("control-not-renderer", "absent"), ("control-type", "present"),
                               ("diagnostic-store-body", "present")):
            result, _ = run(MUTANT=mutant)
            output = result.stdout + result.stderr
            assert result.returncode != 0 and "Docs response: 404" in output, (mutant, output)
            assert f"renderer title marker: {marker}" in output, (mutant, output)
            assert "secret-probe" not in output and "::error::" not in output, (mutant, output)

    for check in (check_safe_diagnostics, check_no_space_cache_headers,
                  check_cached_store_paths, check_404_failure_diagnostics):
        check()

    # Public checks must use the committed rollout, and neither mode may
    # accept the other mode's listing shape or a missing std category.
    for pipeline in ("off", "dark", "on"):
        result, _ = run(**public_options, TEST_PIPELINE=pipeline)
        assert result.returncode == 0, (pipeline, result.stderr)
    result, _ = run(**public_options, TEST_PIPELINE="on", MUTANT="index-generation")
    assert result.returncode == 0, "an arbitrary safe store generation must not be mistaken for a baked-only identifier"
    result, _ = run(**public_options, TEST_PIPELINE="on", GENERATION="a")
    assert result.returncode == 0, "a short safe generation must not match ordinary 404 prose"
    result, _ = run(**public_options, TEST_PIPELINE="on", GENERATION="a", MUTANT="everywhere-pointer")
    assert result.returncode != 0, "a leaked store pointer must be rejected even for a short generation"
    result, _ = run(**public_options, TEST_PIPELINE="on", MUTANT="index-community-untagged")
    assert result.returncode == 0, "listed packages without tags must render without being called missing"
    result, _ = run(**public_options, TEST_PIPELINE="on", MUTANT="empty-index-consistent")
    assert result.returncode == 0, "a pinned empty generation must retain its honest empty state"
    result, _ = run(**public_options, TEST_PIPELINE="off", MUTANT="index-generation")
    assert result.returncode != 0, "legacy mode must retain its baked-generation restriction"
    for pipeline, mutant in (("on", "std-groups"), ("on", "std-category"),
                             ("on", "browse-empty"), ("on", "packages-empty"),
                             ("on", "index-community-missing"), ("on", "index-applications-only"), ("on", "index-community-invalid"),
                             ("on", "index-unsafe-generation"), ("on", "sitemap-extra-wrong-host"),
                             ("off", "browse-nonempty"), ("dark", "packages-nonempty")):
        result, _ = run(**public_options, TEST_PIPELINE=pipeline, MUTANT=mutant)
        assert result.returncode != 0, (pipeline, mutant)
    result, requests = run(**public_options, TEST_PIPELINE="invalid")
    assert result.returncode != 0 and not requests, "invalid rollout must fail before any requests"

    result, log = run(**public_options)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert any(urlsplit(entry["url"]).hostname == "firebasehosting.googleapis.com" for entry in log), log
    log = [entry for entry in log if urlsplit(entry["url"]).hostname != "firebasehosting.googleapis.com"]
    hosts = {"iyi-docs-example-uc.a.run.app", "iyi-docs.web.app", "iyi-docs.firebaseapp.com", "docs.iyi.dev"}
    assert {urlsplit(entry["url"]).hostname for entry in log} == hosts, log
    result, _ = run(**public_options, MUTANT="robots-late-scope")
    assert result.returncode != 0, "a later agent-scoped noindex is not a general directive"
    required = {"/health", "/", "/std", "/browse", "/packages", "/search", "/std/json",
                "/std/json/-/index.md", "/std/json/-/exports.json", "/chrome/fonts.css",
                "/std/-/exports.json"}
    controls = set()
    for host in hosts:
        requests = [entry for entry in log if urlsplit(entry["url"]).hostname == host]
        paths = {urlsplit(entry["url"]).path for entry in requests}
        assert required <= paths, (host, requests)
        if host == "docs.iyi.dev":
            assert {"/robots.txt", "/sitemap.xml"} <= paths, requests
        missing = {path for path in paths if re.fullmatch(r"/docs-proof-[0-9a-f]{32}", path)}
        assert len(missing) == 1, (host, missing)
        controls.update(missing)
        assert any(urlsplit(entry["url"]).query == "q=json" for entry in requests), host
        assert all(not entry["auth"] and "-q" in entry["args"] and
                   "Cache-Control: no-cache" in entry["args"] and "Pragma: no-cache" in entry["args"] and
                   not ({"-k", "--insecure", "-L", "--location", "--location-trusted"} & set(entry["args"]))
                   for entry in requests), host
    assert len(controls) == len(hosts), controls
    result, again = run(**public_options)
    assert result.returncode == 0, result.stderr
    repeated = {urlsplit(entry["url"]).path for entry in again
                if re.fullmatch(r"/docs-proof-[0-9a-f]{32}", urlsplit(entry["url"]).path)}
    assert len(repeated) == len(hosts) and controls.isdisjoint(repeated), (controls, repeated)

    hosting_paths = ["/", "/health", "/std", "/browse", "/packages", "/search", "/std/json",
                     "/std/json/-/index.md", "/std/json/-/exports.json", "/chrome/fonts.css",
                     "@control", *("/" + path for path in STORE)]
    targets = [("iyi-docs.web.app", path) for path in hosting_paths]
    targets += [(host, path) for host in ("iyi-docs.firebaseapp.com", "iyi-docs-example-uc.a.run.app")
                for path in ("/std", "/health", "@control", "/current")]
    targets += [("docs.iyi.dev", path) for path in ("/health", "/search", "/robots.txt", "/sitemap.xml",
                "/std/json/-/index.md", "/std/json/-/exports.json", "/chrome/fonts.css", "@control", "/current")]
    for host, path in targets:
        result, _ = run(**public_options, MUTANT="robots-invalid", MUTANT_HOST=host, MUTANT_PATH=path)
        assert result.returncode != 0, ("invalid noindex accepted", host, path)
    for host in hosts:
        for path in ("@control", "/current"):
            for mutant in ("robots-scoped", "robots-missing", "redirect"):
                result, _ = run(**public_options, MUTANT=mutant, MUTANT_HOST=host, MUTANT_PATH=path)
                assert result.returncode != 0, ("unsafe public 404 accepted", host, path, mutant)
                if mutant.startswith("robots-"):
                    assert "lacks an unscoped noindex directive" in result.stderr
                    assert "Docs response: 404" in result.stderr and "renderer title marker: present" in result.stderr
    canonical_html = ("/", "/std", "/browse", "/packages", "/std/json")
    for path in canonical_html:
        result, _ = run(**public_options, MUTANT="canonical-noindex", MUTANT_HOST="docs.iyi.dev", MUTANT_PATH=path)
        assert result.returncode != 0 and "is not indexable" in result.stderr, ("blocked canonical page accepted", path, result.stderr)
    for mutant in ("canonical-scoped", "canonical-nofollow", "canonical-meta", "canonical-bot-meta",
                   "canonical-missing", "canonical-wrong-host", "canonical-wrong-path", "canonical-duplicate"):
        result, _ = run(**public_options, MUTANT=mutant, MUTANT_HOST="docs.iyi.dev", MUTANT_PATH="/std/json")
        assert result.returncode != 0 and "is not indexable" in result.stderr, (mutant, result.stderr)
    for mutant in ("robots-blocked", "robots-wrong-sitemap", "sitemap-missing-page", "sitemap-wrong-host", "sitemap-invalid"):
        result, _ = run(**public_options, MUTANT=mutant)
        assert result.returncode != 0, ("invalid crawler discovery accepted", mutant, result.stderr)
    for mutant in ("cache-age", "cache-hit", "cache-proxy-hit"):
        for path in ("@control", "/current"):
            result, _ = run(**public_options, MUTANT=mutant, MUTANT_PATH=path)
            assert result.returncode != 0 and "may have been cached" in result.stderr, (mutant, path, result.stderr)
    for mutant in ("control-not-renderer", "tls-invalid"):
        result, _ = run(**public_options, MUTANT=mutant)
        assert result.returncode != 0, ("unsafe public response accepted", mutant)
    for mutant in ("robots-reordered", "cache-miss"):
        result, _ = run(**public_options, MUTANT=mutant, MUTANT_PATH="@control")
        assert result.returncode == 0, ("valid response refused", mutant, result.stderr)
    for mode in ("nxdomain", "empty"):
        result, entries = run(**public_options, IYI_TEST_DNS_MODE=mode)
        assert result.returncode != 0 and "canonical domain is not ready" in result.stderr, (mode, result.stderr)
        assert not any(urlsplit(item["url"]).hostname in ("docs.iyi.dev", "firebasehosting.googleapis.com")
                       for item in entries), (mode, entries)
    for state in ("HOST_UNHOSTED", "HOST_MISMATCH"):
        result, entries = run(**public_options, HOST_STATE=state)
        assert result.returncode != 0 and "canonical domain is not ready" in result.stderr, (state, result.stderr)
        assert not any(urlsplit(item["url"]).hostname == "docs.iyi.dev" for item in entries), (state, entries)
    for overrides in ({"IYI_TEST_DNS_MODE": "error"}, {"HOST_STATE": "HOST_CONFLICT"},
                      {"HOST_STATE": "HOST_UNREACHABLE"}, {"HOST_STATE": "HOST_UNKNOWN"},
                      {"DOMAIN_API_FAIL": "true"}):
        result, _ = run(**(public_options | overrides))
        assert result.returncode != 0 and "not exposed yet: skipped" not in result.stdout, (overrides, result.stdout)
    source = PROOF.read_text(encoding="utf-8")
    for label, old, new, options, must_pass in (
        ("active domain omitted",
         'bases=(https://iyi-docs.web.app https://iyi-docs.firebaseapp.com "$origin" https://docs.iyi.dev)',
         'bases=(https://iyi-docs.web.app https://iyi-docs.firebaseapp.com "$origin")',
         {"MUTANT": "robots-invalid", "MUTANT_HOST": "docs.iyi.dev", "MUTANT_PATH": "/search"}, True),
        ("unready domain accepted",
         "bash scripts/docs-domain-ready.sh || { echo 'Docs canonical domain is not ready for proof.' >&2; exit 1; }",
         ":", {"IYI_TEST_DNS_MODE": "nxdomain"}, True),
        ("scoped robots treated as global",
         'if (!scoped && directive == "noindex") found = 1',
         'if (directive == "noindex") found = 1', {"MUTANT": "robots-late-scope"}, True),
        ("cached 404 accepted",
         'if [[ "$expected" == 404 && "${3:-}" != allow-cached ]] && ! require_uncached; then',
         'if false; then', {"MUTANT": "cache-hit", "MUTANT_PATH": "@control"}, True),
        ("missing noindex accepted",
         'if ! require_noindex; then',
         'if false; then', {"MUTANT": "robots-missing", "MUTANT_PATH": "@control"}, True),
        ("fixed control path hits stale 404",
         """token="docs-proof-$(od -An -N16 -tx1 /dev/urandom | tr -d '[:space:]')" """.rstrip(),
         "token=docs-proof-absent", {}, False),
    ):
        mutant = source.replace(old, new, 1)
        assert mutant != source, ("proof mutation did not apply", label)
        path = tmp / "mutant-proof.sh"
        path.write_text(mutant, encoding="utf-8")
        result, _ = run(script=path, **(public_options | options))
        assert (result.returncode == 0) == must_pass, (label, result.stderr)
        if label == "fixed control path hits stale 404":
            assert "Docs cache indicator: cached or invalid." in result.stderr
            assert "Docs unscoped noindex: absent." in result.stderr
            assert "Age: 900" not in result.stderr and "X-Cache: HIT" not in result.stderr
            assert "renderer title marker: absent" in result.stderr
            assert "lacks an unscoped noindex directive" in result.stderr
        print("mutation detected:", label)
    for overrides in ({"IYI_DOCS_PROOF_URL": "https://evil.example"},
                      {"IYI_DOCS_PROOF_TOKEN": "unexpected"}):
        result, log = run(**(public_options | overrides))
        assert result.returncode != 0 and not log, (overrides, result.stderr, log)

    result, log = run()
    assert result.returncode == 0, (result.stdout, result.stderr)
    paths = [entry["url"].split(".app", 1)[1].split("?", 1)[0] for entry in log]
    assert paths[:10] == ["/health", "/std", "/std/-/exports.json", "/browse", "/packages", "/search",
                          "/std/json", "/std/json/-/index.md", "/std/json/-/exports.json", "/chrome/fonts.css"], paths
    assert re.fullmatch(r"/docs-proof-[0-9a-f]{32}", paths[10]), paths
    assert paths[11:] == [*("/" + p for p in STORE), "/health"], paths
    assert all(entry["auth"] for entry in log[:-1]) and not log[-1]["auth"], log
    assert all("proof-token" not in json.dumps(entry["args"]) for entry in log), "token leaked in argv"

    alternate = {"GENERATION": "std-" + "d" * 64,
                 "EXPORT": "exports/sha256/" + "e" * 64 + ".json",
                 "RECORD": "builds/std/@v/0.22.0/std/json/" + "f" * 64 + ".json"}
    result, log = run(**alternate)
    assert result.returncode == 0, (result.stdout, result.stderr)
    paths = [entry["url"].split(".app", 1)[1].split("?", 1)[0] for entry in log]
    assert paths[11:15] == ["/current", "/index/" + alternate["GENERATION"] + ".json",
                            "/" + alternate["EXPORT"], "/" + alternate["RECORD"]], paths

    for mutant in ("health", "std-page", "std-groups", "std-category", "csp", "duplicate-csp", "nosniff",
                   "browse-status", "browse-type", "browse-heading", "browse-empty",
                   "packages-status", "packages-type", "packages-empty",
                   "search-status", "search-type", "search-heading", "search-result", "module-page",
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

print("Docs private and public proofs reject unsafe renderer, transport, and crawler responses.")
