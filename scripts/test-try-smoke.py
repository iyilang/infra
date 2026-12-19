#!/usr/bin/env python3
"""Exercise the real Try smoke against fake HTTP and runner responses."""
import importlib.util
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import ssl
import tempfile
import threading
from urllib.parse import urlsplit

import catalog_guard

root = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("try_probes", root / "scripts/check-try-probes.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
entries = [f"{name}: {verdict}" for name, verdict in module.REQUIRED.items()]
manifest = "\n".join(entries) + "\n"
hostile = "\n".join("PROBE " + entry for entry in entries) + "\nLESSON_OK sum=20\n"

# Direct-proof hosts take the Cloud Run shape that scripts/try-proof-lib.sh accepts for each role:
# candidates are tagged revisions (t<24 hex>---<service>-...), live services are canonical and untagged.
TRY_CANDIDATE = "https://t0123456789abcdef01234567---iyi-try-abcdef-uc.a.run.app"
TRY_LIVE = "https://iyi-try-abcdef-uc.a.run.app"
RUNNER = "https://iyi-try-runner-abcdef-uc.a.run.app"
RUNNER_TAG = "https://t89abcdef0123456789abcdef---iyi-try-runner-abcdef-uc.a.run.app"
GUIDES_CANDIDATE = "https://t3456789abcdef0123456789a---iyi-guides-abcdef-uc.a.run.app"
GUIDES_LIVE = "https://iyi-guides-abcdef-uc.a.run.app"
PROOF_SERVICE = "https://iyi-try-proof-abcdef-uc.a.run.app"
PROOF_TAG = "https://t7654321fedcba9876543210a---iyi-try-proof-abcdef-uc.a.run.app"
HOSTS = {"TRY_CANDIDATE": TRY_CANDIDATE, "TRY_LIVE": TRY_LIVE, "RUNNER": RUNNER,
         "RUNNER_TAG": RUNNER_TAG, "GUIDES_CANDIDATE": GUIDES_CANDIDATE}
# The layout is valid HTML, but its app does not work without the four controls.
TRY_SHELL = ('<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
             '<title>iyi try</title>\n<script src="/assets/app.js" defer></script>\n'
             '</head>\n<body>\n<a href="#main">Skip to content</a>\n<main id="main"></main>\n</body>\n</html>\n')
# The pinned app.js binds these controls inside the layout's main element.
TRY_HOME = TRY_SHELL.replace(
    '<main id="main"></main>',
    '<main id="main"><form id="try"><label for="source">Source</label>'
    '<textarea id="source">puts "hello, iyi"</textarea>'
    '<button type="button" id="run">Run</button></form>'
    '<p id="status" role="status" aria-live="polite"></p>'
    '<pre id="out" tabindex="0" aria-label="Output"></pre></main>')
COMPAT_LEAK = "compat credential inherited by a direct child"


def fake(source):
    for name, value in HOSTS.items():
        source = source.replace("@" + name + "@", value)
    return source


FAKE_CURL = '''#!/usr/bin/env python3
import json, os, pathlib, re, sys
args = sys.argv[1:]
if 'IYI_TRY_COMPAT_TOKEN' in os.environ:
    sys.stderr.write('compat credential inherited by a direct child\\n')
    sys.exit(96)
if os.environ.get('TEST_FORBID_AUTH') == 'true':
    # Actual curl behavior is exercised below with a hostile user configuration.
    assert '--config' not in args and not any('authorization:' in arg.lower() for arg in args)
    if any(a in ('--location', '--location-trusted') or (a.startswith('-') and not a.startswith('--') and 'L' in a)
           for a in args):
        sys.stderr.write('direct curl follows redirects\\n')
        sys.exit(94)
elif '--config' in args:
    assert 'local-fake-token' in sys.stdin.read()
url = next((x for x in args if x.startswith('https://')), '')
def arg(name): return args[args.index(name) + 1] if name in args else None
if os.environ.get('TEST_REQUIRE_TIMEOUTS') == 'true':
    timeouts = [arg('--connect-timeout'), arg('--max-time')]
    if not all(value and float(value) > 0 for value in timeouts):
        sys.stderr.write('curl without connect and total timeouts\\n')
        sys.exit(95)
    limit = float(os.environ.get('TEST_TIMEOUT_LIMIT', 'inf'))
    if any(float(value) > limit for value in timeouts):
        sys.stderr.write('curl timeout exceeds the remaining shared deadline\\n')
        sys.exit(95)
status = '200'
headers = ('HTTP/2 200\\r\\n' +
           ('' if os.environ.get('NO_NOINDEX') == 'true' else 'X-Robots-Tag: noindex, nofollow\\r\\n') + '\\r\\n')
if url.startswith(('https://runner-test.run.app', '@RUNNER@', '@RUNNER_TAG@')): status, body = '403', ''
elif url.startswith('https://iyi-packs.web.app/'):
    if url.endswith('/health'): body = 'ok'
    elif url.endswith('/health/catalog'):
        status = os.environ.get('PACKS_CATALOG_STATUS', '200')
        body = os.environ.get('PACKS_CATALOG_BODY', '{"refreshed_at":"2026-12-14T00:00:00Z","age_seconds":1,"stale":false}')
    elif url == 'https://iyi-packs.web.app/':
        body = '<link rel="canonical" href="https://iyi-packs.web.app/">'
    elif url.endswith('/packages.json'): body = pathlib.Path(os.environ['TEST_PACKS_JSON']).read_text()
    elif url.endswith('/packages/db'):
        status, body = '301', ''
        headers = 'HTTP/2 301\\r\\nLocation: /github.com/iyilang/db\\r\\n\\r\\n'
    elif url.endswith('/github.com/iyilang/db/-/index.md'):
        body = '# github.com/iyilang/db'
        headers = 'HTTP/2 200\\r\\nContent-Type: text/markdown; charset=utf-8\\r\\n\\r\\n'
    elif url.endswith('/github.com/iyilang/db/-/module.json'):
        body = json.dumps({'module': 'github.com/iyilang/db'})
        headers = 'HTTP/2 200\\r\\nContent-Type: application/json\\r\\n\\r\\n'
    elif url.endswith('/github.com/iyilang/db'):
        status = os.environ.get('PACKS_DB_STATUS', '200')
        body = os.environ.get('PACKS_DB_BODY', '<h1 class="iyi-h1">db</h1><div class="readme iyi-card iyi-prose">README</div>')
    elif url.endswith('/search?q=db'): body = 'github.com/iyilang/db'
    elif url.endswith('/sitemap.xml'): body = 'https://iyi-packs.web.app/github.com/iyilang/db'
    elif url.endswith('/github.com/iyilang/db@v0.5.0/-/exports.json'):
        body = json.dumps({'package': 'github.com/iyilang/db'})
    elif url.endswith('/github.com/domify/slang'): body = 'Docs are not built for slang'
    elif url.endswith('/github.com/iyilang/pg@v0.6.0/pg'):
        status, body = '404', 'takes a block it does not describe'
    else: raise AssertionError(f'unexpected Packs URL: {url}')
elif url == '@TRY_CANDIDATE@/':
    body = os.environ.get('TRY_HOME_BODY', '<html></html>')
    home = os.environ.get('TRY_HOME_STATUS', '200')
    status = home
    location = 'Location: /about\\r\\n' if home.startswith('3') else ''
    headers = (f'HTTP/2 {home}\\r\\n' + location +
               'Content-Type: ' + os.environ.get('TRY_HOME_TYPE', 'text/html; charset=utf-8') + '\\r\\n\\r\\n')
elif url.endswith('/hostile.iyi'): body = 'puts 1\\n'
elif url.endswith('/expect-confined.txt'): body = pathlib.Path(os.environ['TEST_MANIFEST']).read_text()
elif url.startswith(('https://iyi-guides--preview.web.app/', '@GUIDES_CANDIDATE@/')):
    if url.endswith('/health'): body = 'ok'
    elif url.endswith('/installing.md') or (url.endswith('/installing') and 'Accept: text/markdown' in args):
        body = '# Installing\\n'
    elif url.endswith('/installing'):
        body = ('<!doctype html><link href="/assets/site.0123456789ab.css">'
                if os.environ.get('GUIDES_NO_ASSET') != 'true' else '<!doctype html>')
        headers = ('HTTP/2 200\\r\\n' +
                   ('' if os.environ.get('NO_NOINDEX') == 'true' else 'X-Robots-Tag: noindex, nofollow\\r\\n') +
                   'Cache-Control: ' + os.environ.get('GUIDES_HTML_CACHE', 'public, max-age=300, s-maxage=600') + '\\r\\n\\r\\n')
        if os.environ.get('GUIDES_HTML_DUPLICATE') == 'true':
            headers = headers.replace('\\r\\n\\r\\n', '\\r\\nCache-Control: no-store\\r\\n\\r\\n')
    elif url.endswith('/assets/site.0123456789ab.css'):
        body = 'body{}'
        headers = ('HTTP/2 200\\r\\nCache-Control: ' +
                   os.environ.get('GUIDES_ASSET_CACHE', 'public, max-age=31536000, immutable') + '\\r\\n\\r\\n')
    elif url.endswith('/guides.json'): body = json.dumps({'parts': [{'chapters': [{'slug': 'installing'}]}]})
    elif url.endswith('/api/v1/versions'): body = json.dumps({'versions': [{'version': '0.22.0'}]})
    elif url.endswith('/search?q=install'):
        assert 'Accept: application/json;q=0' in args
        if url.startswith('https://iyi-guides--preview.web.app/'): assert '--config' in args
        status = os.environ.get('GUIDES_SEARCH_STATUS', '200')
        content_type = os.environ.get('GUIDES_SEARCH_TYPE', 'text/html; charset=utf-8')
        headers = f'HTTP/2 {status}\\r\\nContent-Type: {content_type}\\r\\n\\r\\n'
        if os.environ.get('GUIDES_SEARCH_INTERIM') == 'true':
            headers = 'HTTP/1.1 100 Continue\\r\\nContent-Type: text/html\\r\\n\\r\\n' + headers
        if os.environ.get('GUIDES_SEARCH_DUPLICATE') == 'true':
            headers = f'HTTP/2 {status}\\r\\nContent-Type: text/html\\r\\nContent-Type: application/json\\r\\n\\r\\n'
        body = ('<!doctype html>\\n<title>Search: install · iyi guides</title>'
                if os.environ.get('GUIDES_SEARCH_BODY', 'html') == 'html'
                else json.dumps({'query': 'install', 'title': '<title>Search: install · iyi guides</title>'}))
    else: raise AssertionError(f'unexpected Guides URL: {url}')
elif url.endswith('/health'): body = json.dumps({'status': 'ok'})
elif url.endswith('/api/v1/versions'): body = json.dumps({'versions': [{'version': '0.22.0'}]})
elif url.endswith('/api/v1/run'):
    hostile = any('hostile-request.json' in x for x in args)
    out = pathlib.Path(os.environ['TEST_HOSTILE']).read_text() if hostile else 'hello, iyi\\n'
    if hostile and os.environ.get('LEAK') == 'true': out = out.replace('runtime-net: REFUSED errno=97', 'runtime-net: LEAK socket created')
    body = json.dumps({'phase': 'run', 'exit_code': 0, 'timed_out': False, 'stdout_truncated': False, 'stdout': out})
elif url.endswith('/api/v1/limits'):
    forged = any('Fastly-Client-IP:' in x for x in args)
    direct = url.startswith(('https://front-test.run.app', '@TRY_CANDIDATE@'))
    spoofed = ((forged and not direct and os.environ.get('SPOOF') == 'true') or
               (direct and os.environ.get('DIRECT_SPOOF') == 'true') or
               (not forged and not direct and os.environ.get('NORMAL_SPOOF') == 'true'))
    ip = '192.0.2.1' if spoofed else 'unknown'
    source = 'fastly-client-ip' if os.environ.get('BAD_SOURCE') == 'true' else 'shared'
    body = json.dumps({'client': {'ip': ip, 'source': source}, 'global': {'daily_runner_seconds': 36000, 'runner_slots': 1}})
else: body = '<html></html>'
method = ('POST' if '--data-binary' in args or
          ('-X' in args and arg('-X') == 'POST') or
          ('--request' in args and arg('--request') == 'POST') else 'GET')
key = method + ' ' + url
counts_path = pathlib.Path(os.environ['TEST_COUNTS'])
counts = json.loads(counts_path.read_text())
index = counts.get(key, 0)
counts[key] = index + 1
counts_path.write_text(json.dumps(counts))
if os.environ.get('TEST_ADVANCE_PER_CALL'):
    clock = pathlib.Path(os.environ['TEST_CLOCK'])
    clock.write_text(str(int(clock.read_text()) + int(os.environ['TEST_ADVANCE_PER_CALL'])))
if os.environ.get('EXPIRE_AFTER') == key:
    pathlib.Path(os.environ['TEST_CLOCK']).write_text('1000120')
plan = json.loads(os.environ.get('TEST_RESPONSE_PLAN', '{}'))
if os.environ.get('TEST_NETWORK_URL') == url:
    import subprocess, urllib.parse
    host = urllib.parse.urlsplit(url).hostname
    extra = ['--connect-to', host + ':443:127.0.0.1:' + os.environ['TEST_NETWORK_PORT'], '--noproxy', '*']
    if os.environ.get('TEST_NETWORK_TRUST') == 'true':
        extra += ['--cacert', os.environ['TEST_NETWORK_CERT']]
    forwarded = ([args[0]] + extra + args[1:] if args and args[0] == '--disable' else extra + args)
    result = subprocess.run([os.environ['TEST_REAL_CURL'], *forwarded], capture_output=True)
    if os.environ.get('TEST_NETWORK_RC_FILE'):
        with open(os.environ['TEST_NETWORK_RC_FILE'], 'a') as log:
            log.write(str(result.returncode) + '\\n')
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    sys.exit(result.returncode)
if key in plan:
    statuses = plan[key]
    status = str(statuses[min(index, len(statuses) - 1)])
if os.environ.get('TEST_REDIRECT_URL') == url:
    status = '302'
if url.endswith('/health') and os.environ.get('BAD_HEALTH') == 'true':
    body = '{"status":"wrong"}'
writeout = arg('--write-out') or arg('-w')
if writeout:
    match = re.search(r'%output\\{([^}]+)\\}', writeout)
    if match:
        pathlib.Path(match.group(1)).write_text(status + (' server=stub cache-control= age= x-cache= x-served-by='
                                                           if ' server=' in writeout else ''))
    else:
        sys.stdout.write(status)
if '--fail' in args and int(status) >= 400:
    sys.stderr.write('curl: HTTP error ' + status + '\\n')
    sys.exit(22)
if arg('--dump-header'): pathlib.Path(arg('--dump-header')).write_text(headers)
if arg('-o') or arg('--output'): pathlib.Path(arg('-o') or arg('--output')).write_text(body)
else: sys.stdout.write(body)
'''

FAKE_GCLOUD = '''#!/bin/bash
if [[ -n "${IYI_TRY_COMPAT_TOKEN+x}" ]]; then echo 'compat credential inherited by a direct child' >&2; exit 96; fi
if [[ "${TEST_FORBID_GCLOUD:-}" == true ]]; then echo 'unexpected gcloud call' >&2; exit 1; fi
if [[ "$*" == *iyi-try-runner* ]]; then echo https://runner-test.run.app; else echo https://front-test.run.app; fi
'''

FAKE_JQ = '''#!/bin/bash
if [[ -n "${IYI_TRY_COMPAT_TOKEN+x}" ]]; then echo 'compat credential inherited by a direct child' >&2; exit 96; fi
exec @REAL_JQ@ "$@"
'''

FAKE_DATE = '''#!/usr/bin/env python3
import os, sys
from pathlib import Path
if 'IYI_TRY_COMPAT_TOKEN' in os.environ:
    sys.stderr.write('compat credential inherited by a direct child\\n')
    sys.exit(96)
if (os.environ.get('TEST_PREVIEW_LEAK_LOG') and os.environ.get('IYI_TRY_PROOF_MODE') == 'direct'
        and (os.environ.get('IYI_TRY_PROOF_TOKEN') or os.environ.get('IYI_GUIDES_PROOF_TOKEN'))):
    with open(os.environ['TEST_PREVIEW_LEAK_LOG'], 'a') as log:
        log.write('date\\n')
print(Path(os.environ["TEST_CLOCK"]).read_text())
'''

FAKE_SLEEP = '''#!/usr/bin/env python3
import os, sys
from pathlib import Path
if 'IYI_TRY_COMPAT_TOKEN' in os.environ:
    sys.stderr.write('compat credential inherited by a direct child\\n')
    sys.exit(96)
p = Path(os.environ["TEST_CLOCK"])
p.write_text(str(int(p.read_text()) + int(sys.argv[1])))
'''

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    real_jq, real_curl = shutil.which("jq"), shutil.which("curl")
    if real_jq is None or real_curl is None:
        raise SystemExit("jq and curl are required to run the Try smoke tests")
    (tmp / "manifest").write_text(manifest)
    (tmp / "hostile").write_text(hostile)
    (bin_dir / "gcloud").write_text(FAKE_GCLOUD)
    (bin_dir / "curl").write_text(fake(FAKE_CURL))
    (bin_dir / "date").write_text(FAKE_DATE)
    (bin_dir / "sleep").write_text(FAKE_SLEEP)
    (bin_dir / "jq").write_text(FAKE_JQ.replace("@REAL_JQ@", real_jq))
    for name in ("dirname", "awk", "grep", "python3", "mktemp", "rm", "tr", "cmp"):
        executable = shutil.which(name)
        if executable is None:
            raise SystemExit(f"{name} is required to run the Try smoke tests")
        (bin_dir / name).write_text(
            "#!/bin/bash\n"
            "if [[ -n ${IYI_TRY_COMPAT_TOKEN+x} ]]; then "
            "echo 'compat credential inherited by a direct child' >&2; exit 96; fi\n"
            "if [[ -n ${TEST_PREVIEW_LEAK_LOG:-} && ${IYI_TRY_PROOF_MODE:-} == direct && "
            "( -n ${IYI_TRY_PROOF_TOKEN:-} || -n ${IYI_GUIDES_PROOF_TOKEN:-} ) ]]; then "
            "printf '%s\\n' \"${0##*/}\" >> \"$TEST_PREVIEW_LEAK_LOG\"; fi\n"
            f"exec {shlex.quote(executable)} \"$@\"\n")
    for command in bin_dir.iterdir():
        command.chmod(0o755)
    counts = tmp / "counts"
    counts.write_text("{}")
    clock = tmp / "clock"
    clock.write_text("1000000")
    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "TEST_MANIFEST": str(tmp / "manifest"),
        "TEST_REAL_CURL": real_curl,
        "TEST_COUNTS": str(counts), "TEST_CLOCK": str(clock),
        "TEST_HOSTILE": str(tmp / "hostile"), "TF_VAR_try_accounts_ready": "true",
        "TF_VAR_service_images": json.dumps({"iyi-try": "front"}), "IYI_TRY_PROOF_MODE": "true",
        "IYI_TRY_PROOF_URL": "https://iyi-try--preview.web.app", "IYI_TRY_PROOF_TOKEN": "local-fake-token",
    }
    env.pop("IYI_TRY_COMPAT_TOKEN", None)
    script = root / "scripts/smoke.sh"

    # Exercise the real Packs smoke block against a complete catalog and a
    # local docs-check stub, including failures the heading check must catch.
    packs_dir = tmp / "packs"
    (packs_dir / "scripts").mkdir(parents=True)
    (packs_dir / "scripts/catalog_guard.py").symlink_to(root / "scripts/catalog_guard.py")
    (packs_dir / "scripts/check-docs.py").write_text("print('docs fixture passed')\n")
    modules = sorted(catalog_guard.load_requirements()["required_modules"]) + [f"github.com/example/mod{i}" for i in range(10)]
    packs_json = tmp / "packs.json"
    packs_json.write_text(json.dumps({"packages": [
        {"module": name, "distribution": "GitHub"} for name in modules
    ]}))
    packs_env = env | {"TF_VAR_service_images": json.dumps({"iyi-packs": "packs"}),
                       "IYI_TRY_PROOF_MODE": "false", "TEST_PACKS_JSON": str(packs_json)}
    for extra, success, message in (
        ({}, True, "Packs health and homepage: ok"),
        ({"PACKS_CATALOG_STATUS": "503", "PACKS_CATALOG_BODY": '{"refreshed_at":"2026-12-14T00:00:00Z","age_seconds":50000,"stale":true}'}, True, "::warning::Packs catalog is stale."),
        ({"PACKS_CATALOG_BODY": '{"refreshed_at":null,"age_seconds":0,"stale":true}'}, False, "Packs catalog health is invalid or missing its refresh time."),
        ({"PACKS_CATALOG_STATUS": "500"}, False, "Packs catalog health returned HTTP 500."),
        ({"PACKS_DB_STATUS": "404"}, False, "Packs db returned HTTP 404."),
        ({"PACKS_DB_STATUS": "302"}, False, "Packs db returned HTTP 302."),
        ({"PACKS_DB_BODY": '<h1 class="iyi-h1"><span>db</span></h1><div class="readme iyi-card iyi-prose">README</div>'},
         False, "Packs db heading is missing or has an accent span."),
        ({"PACKS_DB_BODY": '<div class="readme iyi-card iyi-prose">README</div>'},
         False, "Packs db heading is missing or has an accent span."),
    ):
        counts.write_text("{}")
        result = subprocess.run(["bash", str(script)], cwd=packs_dir, env=packs_env | extra,
                                capture_output=True, text=True)
        seen = json.loads(counts.read_text())
        assert (result.returncode == 0) == success and message in result.stdout + result.stderr, (
            extra, result.stdout, result.stderr)
        if "PACKS_CATALOG" not in " ".join(extra):
            assert seen.get("GET https://iyi-packs.web.app/github.com/iyilang/db") == 1, seen
        elif success:
            assert seen.get("GET https://iyi-packs.web.app/github.com/iyilang/db") == 1, seen
        else:
            assert seen.get("GET https://iyi-packs.web.app/github.com/iyilang/db") is None, seen
        assert "GET https://iyi-packs.web.app/packages/deque" not in seen, seen

    for extra, success, message in (({}, True, ""), ({"SPOOF": "true"}, False, "TRY-IP-001 failed"),
                                    ({"DIRECT_SPOOF": "true"}, False, "TRY-IP-001 failed"),
                                    ({"NORMAL_SPOOF": "true"}, False, "TRY-IP-001 failed"),
                                    ({"BAD_SOURCE": "true"}, False, "TRY-IP-001 failed"),
                                    ({"LEAK": "true"}, False, "Deployed confinement check failed")):
        result = subprocess.run(["bash", str(script)], cwd=root, env=env | extra, capture_output=True, text=True)
        assert (result.returncode == 0) == success and message in result.stderr, (extra, result.stdout, result.stderr)
    def retry_probe(plan, **extra):
        counts.write_text("{}")
        clock.write_text("1000000")
        result = subprocess.run(["bash", str(script)], cwd=root, env=env | {
            "IYI_TRY_PROOF_DEADLINE": "1000120", "IYI_TRY_PROOF_INTERVAL": "5",
            "TEST_RESPONSE_PLAN": json.dumps(plan),
        } | extra, capture_output=True, text=True)
        assert "local-fake-token" not in result.stdout + result.stderr
        return result, json.loads(counts.read_text()), int(clock.read_text()) - 1000000

    health = "GET https://iyi-try--preview.web.app/health"
    result, seen, elapsed = retry_probe({health: [404, 503, 200]})
    assert result.returncode == 0 and seen[health] == 3 and elapsed == 10, (
        "authenticated transient responses must be retried", result.stdout, result.stderr, seen, elapsed)
    result, seen, elapsed = retry_probe({}, BAD_HEALTH="true")
    assert result.returncode != 0 and seen[health] == 1 and elapsed == 0, "wrong 200 bodies must not be retried"
    result, seen, elapsed = retry_probe({health: [403]})
    assert result.returncode != 0 and seen[health] == 1 and elapsed == 0, "403 must not be retried"
    result, seen, elapsed = retry_probe({health: [404]})
    assert result.returncode != 0 and 1 < seen[health] <= 25 and elapsed <= 120, "retry budget must be bounded"
    result, seen, elapsed = retry_probe({}, IYI_TRY_PROOF_DEADLINE="1000000")
    assert result.returncode != 0 and health not in seen and elapsed == 0, (
        "an expired proof deadline must fail before sending a request", seen, elapsed)
    versions = "GET https://iyi-try--preview.web.app/api/v1/versions"
    result, seen, _ = retry_probe({}, EXPIRE_AFTER=versions)
    assert result.returncode != 0 and "POST https://runner-test.run.app/execute" not in seen, (
        "an expired deadline must block ancillary curl requests", seen)
    run = "POST https://iyi-try--preview.web.app/api/v1/run"
    for status in (404, 502, 503):
        result, seen, elapsed = retry_probe({run: [status, 200]})
        assert result.returncode != 0 and seen[run] == 1 and elapsed == 0, (
            "proof POSTs must not retry an ambiguous response", status, seen, elapsed)

    guides_env = env | {
        "TF_VAR_service_images": json.dumps({"iyi-guides": "guides"}),
        "IYI_GUIDES_PROOF_URL": "https://iyi-guides--preview.web.app",
        "IYI_GUIDES_PROOF_TOKEN": "local-fake-token",
        "IYI_TRY_PROOF_DEADLINE": "1000120", "IYI_TRY_PROOF_INTERVAL": "5",
    }
    search = "GET https://iyi-guides--preview.web.app/search?q=install"

    def guides_probe(**extra):
        counts.write_text("{}")
        clock.write_text("1000000")
        result = subprocess.run(["bash", str(script)], cwd=root, env=guides_env | extra,
                                capture_output=True, text=True)
        assert "local-fake-token" not in result.stdout + result.stderr
        return result, json.loads(counts.read_text())

    for extra in ({"GUIDES_HTML_CACHE": "private, no-store"},
                  {"GUIDES_HTML_CACHE": "public, max-age=300"},
                  {"GUIDES_ASSET_CACHE": "public, max-age=60"},
                  {"GUIDES_HTML_DUPLICATE": "true"},
                  {"GUIDES_NO_ASSET": "true"}):
        result, _ = guides_probe(**extra)
        assert result.returncode != 0 and ("cache policy differs" in result.stderr or
                                           "no versioned site CSS" in result.stderr), (
            "wrong HTML or asset caching must stop the private preview", extra, result.stdout, result.stderr)
        print(f"cache mutation refused: {extra}")

    result, seen = guides_probe(GUIDES_SEARCH_TYPE="application/json; charset=utf-8")
    assert result.returncode != 0 and seen.get(search) == 1 and "Guides search q=0 failed" in result.stderr, (
        "a refused JSON response must fail the private proof", result.stdout, result.stderr, seen)
    for extra in ({"GUIDES_SEARCH_STATUS": "302"}, {"GUIDES_SEARCH_TYPE": "text/plain"},
                  {"GUIDES_SEARCH_INTERIM": "true", "GUIDES_SEARCH_TYPE": "application/json"},
                  {"GUIDES_SEARCH_DUPLICATE": "true"}, {"GUIDES_SEARCH_BODY": "json"}):
        result, seen = guides_probe(**extra)
        assert result.returncode != 0 and seen.get(search) == 1 and "Guides search q=0 failed" in result.stderr, (
            "non-200 or non-search HTML must fail the private proof", extra, result.stdout, result.stderr, seen)
    result, seen = guides_probe(TEST_RESPONSE_PLAN=json.dumps({search: [503, 200]}))
    assert result.returncode != 0 and seen.get(search) == 1 and clock.read_text() == "1000000", (
        "q=0 search must not retry a transient response", result.stdout, result.stderr, seen)
    result, seen = guides_probe()
    assert result.returncode == 0 and seen.get(search) == 1 and "Guides search q=0: HTTP 200 text/html" in result.stdout, (
        "an authenticated q=0 search must return HTML exactly once", result.stdout, result.stderr, seen)
    assert seen.get("GET https://iyi-guides--preview.web.app/api/v1/versions") == 1, (
        "private preview must continue to check the same-origin API", seen)

    direct_env = env | {
        "TF_VAR_service_images": json.dumps({"iyi-try": "front", "iyi-guides": "guides", "iyi-packs": "packs"}),
        "TF_VAR_try_daily_runner_seconds": "36000",
        "IYI_TRY_PROOF_MODE": "direct", "IYI_TRY_SMOKE_SECTIONS": "try",
        "IYI_TRY_PROOF_TOKEN": "", "IYI_GUIDES_PROOF_TOKEN": "",
        "IYI_TRY_PROOF_URL": TRY_CANDIDATE, "IYI_TRY_DIRECT_URL": TRY_CANDIDATE,
        "IYI_TRY_RUNNER_REFUSE_URLS": f"{RUNNER}\n{RUNNER_TAG}",
        "IYI_GUIDES_PROOF_URL": GUIDES_CANDIDATE, "IYI_GUIDES_API_URL": TRY_LIVE,
        "TEST_FORBID_AUTH": "true", "TEST_FORBID_GCLOUD": "true", "NO_NOINDEX": "true",
        "TEST_REQUIRE_TIMEOUTS": "true", "TRY_HOME_BODY": TRY_HOME,
        "IYI_TRY_PROOF_DEADLINE": "1000120", "IYI_TRY_PROOF_INTERVAL": "5",
    }
    no_deadline_env = {key: value for key, value in direct_env.items()
                       if key not in ("IYI_TRY_PROOF_DEADLINE", "IYI_TRY_PROOF_INTERVAL")}
    checked = []
    failures = []

    def claim(label, ok, evidence=""):
        checked.append(label)
        if not ok:
            failures.append(label)
            print(f"FAILED {label}: {evidence}", file=sys.stderr)

    def tail(result):
        return (result.stdout + result.stderr)[-500:]

    def direct_probe(base=None, **extra):
        counts.write_text("{}")
        clock.write_text("1000000")
        result = subprocess.run(["bash", str(script)], cwd=root,
                                env=(direct_env if base is None else base) | extra,
                                capture_output=True, text=True)
        assert "local-fake-token" not in result.stdout + result.stderr
        return result, json.loads(counts.read_text())

    result, seen = direct_probe()
    claim("direct candidate run passes with the candidate surfaces",
          result.returncode == 0 and "TRY-IP-001 Candidate normal:" in result.stdout and
          "TRY-IP-001 Hosting normal:" not in result.stdout, tail(result))
    claim("candidate health is checked once", seen.get(f"GET {TRY_CANDIDATE}/health") == 1, str(seen))
    claim("candidate homepage is requested once", seen.get(f"GET {TRY_CANDIDATE}/") == 1, str(seen))
    claim("candidate limits are checked three times", seen.get(f"GET {TRY_CANDIDATE}/api/v1/limits") == 3, str(seen))
    claim("the canonical and the tagged runner are each refused once",
          seen.get(f"POST {RUNNER}/execute") == 1 and seen.get(f"POST {RUNNER_TAG}/execute") == 1, str(seen))
    claim("the Try candidate run touches no Guides, packs or live API",
          not any(GUIDES_CANDIDATE in key or TRY_LIVE in key or "iyi-packs" in key for key in seen), str(seen))

    # Finding 7: with no caller deadline, every curl still has a connect and a total timeout.
    result, seen = direct_probe(base=no_deadline_env)
    claim("finding 7: a direct Try run without a caller deadline gives every curl connect and total timeouts",
          result.returncode == 0 and seen.get(f"GET {TRY_CANDIDATE}/health") == 1, tail(result))
    result, seen = direct_probe(base=no_deadline_env, IYI_TRY_SMOKE_SECTIONS="guides")
    claim("finding 7: a direct Guides run without a caller deadline gives every curl connect and total timeouts",
          result.returncode == 0 and seen.get(f"GET {GUIDES_CANDIDATE}/health") == 1, tail(result))
    result, seen = direct_probe(base=no_deadline_env, TEST_ADVANCE_PER_CALL="70")
    claim("finding 7: a standalone run shares one finite deadline across requests",
          result.returncode != 0 and "deadline expired" in result.stderr.lower() and 0 < sum(seen.values()) <= 3,
          tail(result) + str(seen))
    result, seen = direct_probe(base=no_deadline_env, IYI_TRY_SMOKE_SECTIONS="guides", TEST_ADVANCE_PER_CALL="70")
    claim("finding 7: a standalone Guides run shares one finite deadline across requests",
          result.returncode != 0 and "deadline expired" in result.stderr.lower() and 0 < sum(seen.values()) <= 3,
          tail(result) + str(seen))
    result, seen = direct_probe(IYI_TRY_PROOF_DEADLINE="1000003", TEST_TIMEOUT_LIMIT="3")
    claim("finding 7: connection and transfer timeouts respect the remaining deadline",
          result.returncode == 0 and bool(seen), tail(result))
    result, seen = direct_probe(IYI_TRY_PROOF_DEADLINE="1+2")
    claim("finding 7: malformed deadline fails before HTTP", result.returncode != 0 and not seen, tail(result))

    # Finding 8: the candidate homepage is the Try app page itself, HTTP 200, text/html, never a followed redirect.
    result, seen = direct_probe(TRY_HOME_STATUS="302")
    claim("finding 8: a redirected candidate homepage is refused",
          result.returncode != 0, tail(result))
    claim("finding 8: the refused redirect target is never requested",
          not any(key.endswith("/about") for key in seen), str(seen))
    result, _ = direct_probe(TRY_HOME_STATUS="204")
    claim("finding 8: a non-200 homepage is refused",
          result.returncode != 0 and "Direct Try homepage" in result.stderr, tail(result))
    result, _ = direct_probe(TRY_HOME_TYPE="application/json")
    claim("finding 8: a candidate homepage that is not text/html is refused",
          result.returncode != 0 and "Direct Try homepage" in result.stderr, tail(result))
    result, _ = direct_probe(TRY_HOME_BODY="<html></html>")
    claim("finding 8: a 200 text/html page without the iyi try app is refused",
          result.returncode != 0 and "Direct Try homepage" in result.stderr, tail(result))
    for body in ('<!doctype html>\n<title>iyi try</title>\n',
                 '<!doctype html>\n<script src="/assets/app.js" defer></script>\n'):
        result, _ = direct_probe(TRY_HOME_BODY=body)
        claim("finding 8: incomplete HTML is refused",
              result.returncode != 0 and "Direct Try homepage" in result.stderr, tail(result))
    html_variant = ('<!DOCTYPE HTML><HTML lang=en><HEAD><TITLE>Playground</TITLE>'
                    '<SCRIPT DEFER SRC="/assets/app.js?v=1"></SCRIPT></HEAD>'
                    '<BODY><MAIN id=main><PRE id=out></PRE><P id=status></P>'
                    '<BUTTON id=run type=button>Run</BUTTON><TEXTAREA id=source></TEXTAREA>'
                    '</MAIN></BODY></HTML>')
    result, _ = direct_probe(TRY_HOME_BODY=html_variant)
    claim("finding 8: valid app HTML tolerates ordinary markup changes", result.returncode == 0, tail(result))
    result, _ = direct_probe(TRY_HOME_BODY=TRY_HOME.replace("iyi try", "iyi playground"))
    claim("finding 8: a homepage copy change is accepted", result.returncode == 0, tail(result))
    broken_homepages = [("empty main", TRY_SHELL)]
    broken_homepages.extend(
        (f"missing {control}", TRY_HOME.replace(f'id="{control}"', f'id="{control}-missing"'))
        for control in ("source", "run", "out", "status")
    )
    for tag in ("template", "div inert", "noscript"):
        close = tag.split()[0]
        broken_homepages.append((f"controls inside {tag}",
                                 TRY_HOME.replace('<main id="main">', f'<main id="main"><{tag}>')
                                 .replace("</main>", f"</{close}></main>")))
    broken_homepages.extend([
        ("controls outside main", TRY_HOME.replace('<main id="main">', '<main id="main"></main>')
         .replace('</pre></main>', '</pre>')),
        ("missing app script", TRY_HOME.replace('<script src="/assets/app.js" defer></script>', '')),
        ("external app script", TRY_HOME.replace('/assets/app.js', 'https://example.com/assets/app.js')),
        ("network-path app script", TRY_HOME.replace('/assets/app.js', '//example.com/assets/app.js')),
        ("text before first tag", "error\n" + TRY_HOME),
    ])
    for reason, body in broken_homepages:
        result, _ = direct_probe(TRY_HOME_BODY=body)
        claim(f"finding 8: homepage with {reason} is refused",
              result.returncode != 0 and "Direct Try homepage" in result.stderr, tail(result))
    for section, url in (("try", f"{TRY_CANDIDATE}/health"),
                         ("guides", f"{GUIDES_CANDIDATE}/health"),
                         ("guides", f"{TRY_LIVE}/api/v1/versions")):
        result, seen = direct_probe(IYI_TRY_SMOKE_SECTIONS=section, TEST_REDIRECT_URL=url)
        claim(f"direct {section} rejects redirects from {url}",
              result.returncode != 0 and seen.get(f"GET {url}") == 1, tail(result) + str(seen))

    # Finding 12: each direct input must be the Cloud Run URL its role allows, refused before any request.
    refusals = (
        {"IYI_TRY_PROOF_URL": TRY_LIVE, "IYI_TRY_DIRECT_URL": TRY_LIVE},
        {"IYI_TRY_PROOF_URL": RUNNER_TAG, "IYI_TRY_DIRECT_URL": RUNNER_TAG},
        {"IYI_TRY_PROOF_URL": PROOF_TAG, "IYI_TRY_DIRECT_URL": PROOF_TAG},
        {"IYI_TRY_RUNNER_REFUSE_URLS": TRY_LIVE},
        {"IYI_TRY_RUNNER_REFUSE_URLS": PROOF_SERVICE},
        {"IYI_TRY_RUNNER_REFUSE_URLS": f"{RUNNER}\n{TRY_CANDIDATE}"},
        {"IYI_TRY_SMOKE_SECTIONS": "guides", "IYI_GUIDES_PROOF_URL": GUIDES_LIVE},
        {"IYI_TRY_SMOKE_SECTIONS": "guides", "IYI_GUIDES_PROOF_URL": TRY_CANDIDATE},
        {"IYI_TRY_SMOKE_SECTIONS": "guides", "IYI_GUIDES_API_URL": TRY_CANDIDATE},
        {"IYI_TRY_SMOKE_SECTIONS": "guides", "IYI_GUIDES_API_URL": GUIDES_LIVE},
    )
    legacy = (
        {"IYI_TRY_PROOF_TOKEN": "local-fake-token"},
        {"IYI_GUIDES_PROOF_TOKEN": "local-fake-token"},
        {"IYI_TRY_PROOF_MODE": "true"},
        {"IYI_TRY_PROOF_MODE": "false"},
        {"IYI_TRY_SMOKE_SECTIONS": ""},
        {"IYI_TRY_SMOKE_SECTIONS": "try guides"},
        {"IYI_TRY_SMOKE_SECTIONS": "invalid"},
        {"TF_VAR_try_accounts_ready": "false"},
        {"TF_VAR_try_daily_runner_seconds": ""},
        {"TF_VAR_service_images": json.dumps({"iyi-guides": "guides"})},
        {"IYI_TRY_PROOF_URL": ""},
        {"IYI_TRY_DIRECT_URL": TRY_LIVE},
        {"IYI_TRY_RUNNER_REFUSE_URLS": ""},
        {"IYI_TRY_RUNNER_REFUSE_URLS": f"{RUNNER} http://iyi-try-runner-abcdef-uc.a.run.app"},
        {"IYI_TRY_SMOKE_SECTIONS": "guides", "IYI_GUIDES_API_URL": ""},
        {"IYI_TRY_SMOKE_SECTIONS": "guides", "IYI_GUIDES_PROOF_URL": "https://evil.example"},
    )
    for invalid in refusals + legacy:
        result, seen = direct_probe(**invalid)
        claim(f"finding 12: direct proof refuses {invalid} before any request",
              result.returncode != 0 and not seen, tail(result) + str(seen))
    # The probes must detect inherited credentials before their empty logs can prove refusal.
    leak_log = tmp / "preview-leaks"
    for token in ("IYI_TRY_PROOF_TOKEN", "IYI_GUIDES_PROOF_TOKEN"):
        leak_log.write_text("")
        control = subprocess.run(
            ["bash", "-c", "dirname /x; date"], cwd=root,
            env=direct_env | {"TEST_PREVIEW_LEAK_LOG": str(leak_log), token: "local-fake-token"},
            capture_output=True, text=True)
        claim(f"preview leak shims detect {token}",
              control.returncode == 0 and leak_log.read_text().splitlines() == ["dirname", "python3", "date"],
              tail(control) + leak_log.read_text())
        for base_name, base in (("caller deadline", direct_env), ("no deadline", no_deadline_env)):
            leak_log.write_text("")
            result, seen = direct_probe(base=base, TEST_PREVIEW_LEAK_LOG=str(leak_log),
                                        **{token: "local-fake-token"})
            claim(f"direct mode refuses {token} before any child with {base_name}",
                  result.returncode != 0 and "Direct proof cannot use preview tokens." in result.stderr
                  and not seen and not leak_log.read_text(),
                  tail(result) + str(seen) + leak_log.read_text())
    result, seen = direct_probe(IYI_TRY_SMOKE_SECTIONS="guides")
    claim("a tagged Guides candidate with the canonical live Try API passes",
          result.returncode == 0 and seen.get(f"GET {GUIDES_CANDIDATE}/health") == 1 and
          seen.get(f"GET {TRY_LIVE}/api/v1/versions") == 1, tail(result))
    claim("the Guides run touches no Try candidate, runner or packs",
          not any(TRY_CANDIDATE in key or "iyi-try-runner" in key or "iyi-packs" in key or
                  f"{GUIDES_CANDIDATE}/api/" in key for key in seen), str(seen))

    tagged_runner = f"POST {RUNNER_TAG}/execute"
    result, seen = direct_probe(TEST_RESPONSE_PLAN=json.dumps({tagged_runner: [200]}))
    claim("a publicly callable tagged runner fails the refusal",
          result.returncode != 0 and seen.get(tagged_runner) == 1 and "not 403" in result.stderr, tail(result))
    direct_run = f"POST {TRY_CANDIDATE}/api/v1/run"
    for status in (404, 502, 503):
        result, seen = direct_probe(TEST_RESPONSE_PLAN=json.dumps({direct_run: [status, 200]}))
        claim(f"a direct proof POST is never retried after HTTP {status}",
              result.returncode != 0 and seen.get(direct_run) == 1 and clock.read_text() == "1000000",
              tail(result) + str(seen))

    # Finding 13: a standalone direct run never hands the compatibility credential to a child process.
    result, seen = direct_probe(IYI_TRY_COMPAT_TOKEN="local-fake-token")
    claim("finding 13: a standalone direct run passes the compatibility credential to no child",
          result.returncode == 0 and COMPAT_LEAK not in result.stderr, tail(result))
    # Exercise real curl with a hostile per-user config against a loopback TLS server.
    # The fake remains in front only to route the named Cloud Run host to localhost.
    class WireHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def finish(self):
            super().finish()
            # Close the TLS session cleanly, so strict OpenSSL clients do not
            # confuse the HTTP response with a truncated TLS connection.
            self.connection.settimeout(2)
            try:
                self.connection.unwrap()
            except (ssl.SSLError, OSError):
                pass

        def do_GET(self):
            self.server.events.append(("GET", self.path))
            redirect = self.server.mode == "redirect" and self.path == "/health"
            body = b'{"status":"ok"}'
            self.send_response(302 if redirect else 200)
            if redirect:
                self.send_header("Location", "/redirect-target")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def do_POST(self):
            self.server.events.append(("POST", self.path))
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = b'{"phase":"run","exit_code":0,"stdout":"hello, iyi\\n"}'
            self.send_response(503 if len(self.server.events) == 1 else 200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

    class WireServer(ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            if not isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionResetError, BrokenPipeError)):
                super().handle_error(request, client_address)

    cert, key, config = tmp / "wire.crt", tmp / "wire.key", tmp / "wire.cnf"
    candidate_host = urlsplit(TRY_CANDIDATE).hostname
    config.write_text("[req]\ndistinguished_name=dn\nprompt=no\nx509_extensions=extensions\n"
                      f"[dn]\nCN=localhost\n[extensions]\nsubjectAltName=DNS:{candidate_host}\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-config", str(config), "-extensions", "extensions",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    server = WireServer(("127.0.0.1", 0), WireHandler)
    server.events = []
    server.mode = ""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    curl_home = tmp / "curl-home"
    curl_home.mkdir()
    network_rc = tmp / "wire-curl-status"
    network = {"CURL_HOME": str(curl_home), "TEST_NETWORK_PORT": str(server.server_port),
               "TEST_NETWORK_CERT": str(cert), "TEST_NETWORK_RC_FILE": str(network_rc),
               "IYI_TRY_PROOF_INTERVAL": "0"}
    helper = root / "scripts/try-proof-lib.sh"

    def helper_wire(method, url, extra):
        command = ('set -euo pipefail; source "$1"; try_proof_init; '
                   'try_request public "$2" "$3" 200 "$4"')
        return subprocess.run(["bash", "-c", command, "test", str(helper), method, url, str(tmp / "wire-body")],
                              cwd=root, env=direct_env | network | extra, capture_output=True, text=True)

    try:
        repeats = int(os.environ.get("IYI_TEST_WIRE_REPEATS", "1"))
        if repeats < 1:
            raise ValueError("IYI_TEST_WIRE_REPEATS must be positive")
        for _ in range(repeats):
            url = TRY_CANDIDATE + "/health"
            extra = {"TEST_NETWORK_URL": url, "TEST_NETWORK_TRUST": "true"}
            (curl_home / ".curlrc").write_text("")
            server.mode = "healthy"
            server.events.clear()
            request = f"GET /health HTTP/1.1\r\nHost: {candidate_host}\r\nConnection: close\r\n\r\n"
            client = subprocess.run(
                ["openssl", "s_client", "-quiet", "-ign_eof",
                 "-connect", f"127.0.0.1:{server.server_port}", "-servername", candidate_host,
                 "-CAfile", str(cert), "-verify_hostname", candidate_host, "-verify_return_error"],
                input=request, capture_output=True, text=True, timeout=10)
            claim("TLS server sends a clean close_notify",
                  client.returncode == 0 and "HTTP/1.0 200" in client.stdout and
                  server.events == [("GET", "/health")], tail(client) + str(server.events))
            server.events.clear()
            network_rc.write_text("")
            result, _ = direct_probe(**network, **extra)
            claim("direct real curl reaches a trusted server",
                  result.returncode == 0 and network_rc.read_text().splitlines() == ["0"] and
                  server.events == [("GET", "/health")], tail(result) + str(server.events))
            server.events.clear()
            network_rc.write_text("")
            result = helper_wire("GET", url, extra)
            claim("helper real curl reaches a trusted server",
                  result.returncode == 0 and network_rc.read_text().splitlines() == ["0"] and
                  server.events == [("GET", "/health")], tail(result) + str(server.events))
            for name, config, url, trusted in (
                ("redirect", "location\n", TRY_CANDIDATE + "/health", "true"),
                ("tls", "insecure\n", TRY_CANDIDATE + "/health", "false"),
                ("post retry", "retry = 2\nretry-delay = 0\n", TRY_CANDIDATE + "/api/v1/run", "true"),
            ):
                (curl_home / ".curlrc").write_text(config)
                server.mode = "redirect" if name == "redirect" else name
                extra = {"TEST_NETWORK_URL": url, "TEST_NETWORK_TRUST": trusted}
                expected = [] if name == "tls" else [("POST" if name == "post retry" else "GET", urlsplit(url).path)]
                server.events.clear()
                network_rc.write_text("")
                result, _ = direct_probe(**network, **extra)
                codes = network_rc.read_text().splitlines()
                if name == "redirect":
                    direct_reason = codes == ["0"] and "HTTP 302" in result.stderr
                elif name == "post retry":
                    direct_reason = codes == ["22"]
                else:
                    direct_reason = len(codes) == 1 and codes[0] != "0"
                claim(f"direct real curl refuses hostile {name} config",
                      result.returncode != 0 and server.events == expected and direct_reason,
                      tail(result) + str(server.events) + " curl exit=" + str(codes))
                server.events.clear()
                network_rc.write_text("")
                result = helper_wire("POST" if name == "post retry" else "GET", url, extra)
                codes = network_rc.read_text().splitlines()
                if name == "redirect":
                    helper_reason = codes == ["0"] and "Proof request failed (HTTP 302)." in result.stderr
                elif name == "post retry":
                    helper_reason = codes == ["0"] and "Proof request failed (HTTP 503)." in result.stderr
                else:
                    helper_reason = len(codes) == 3 and all(code != "0" for code in codes)
                claim(f"helper real curl refuses hostile {name} config",
                      result.returncode != 0 and server.events == expected and helper_reason,
                      tail(result) + str(server.events) + " curl exit=" + str(codes))
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    if failures:
        raise SystemExit(f"{len(failures)} of {len(checked)} direct claims failed: " + "; ".join(failures))
    print(f"{len(checked)} direct claims passed.")

print("Try and Guides smoke reject spoofed headers, runner leaks, and q=0 JSON.")
