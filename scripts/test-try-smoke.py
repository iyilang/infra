#!/usr/bin/env python3
"""Exercise the real Try smoke against fake HTTP and runner responses."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("try_probes", root / "scripts/check-try-probes.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
entries = [f"{name}: {verdict}" for name, verdict in module.REQUIRED.items()]
manifest = "\n".join(entries) + "\n"
hostile = "\n".join("PROBE " + entry for entry in entries) + "\nLESSON_OK sum=20\n"

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    (tmp / "manifest").write_text(manifest)
    (tmp / "hostile").write_text(hostile)
    (bin_dir / "gcloud").write_text('''#!/bin/bash
if [[ "${TEST_FORBID_GCLOUD:-}" == true ]]; then echo 'unexpected gcloud call' >&2; exit 1; fi
if [[ "$*" == *iyi-try-runner* ]]; then echo https://runner-test.run.app; else echo https://front-test.run.app; fi
''')
    (bin_dir / "curl").write_text('''#!/usr/bin/env python3
import json, os, pathlib, re, sys
args = sys.argv[1:]
if os.environ.get('TEST_FORBID_AUTH') == 'true':
    assert args[0] == '--disable', 'direct requests must disable curl config'
    assert '--config' not in args and not any('authorization:' in arg.lower() for arg in args)
elif '--config' in args:
    assert 'local-fake-token' in sys.stdin.read()
url = next((x for x in args if x.startswith('https://')), '')
def arg(name): return args[args.index(name) + 1] if name in args else None
status = '200'
headers = ('HTTP/2 200\\r\\n' +
           ('' if os.environ.get('NO_NOINDEX') == 'true' else 'X-Robots-Tag: noindex, nofollow\\r\\n') + '\\r\\n')
if 'runner-test.run.app' in url or 'runner-candidate.run.app' in url: status, body = '403', ''
elif url.endswith('/hostile.iyi'): body = 'puts 1\\n'
elif url.endswith('/expect-confined.txt'): body = pathlib.Path(os.environ['TEST_MANIFEST']).read_text()
elif url.startswith(('https://iyi-guides--preview.web.app/', 'https://guides-candidate.run.app/')):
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
    direct = 'front-test.run.app' in url or 'try-candidate.run.app' in url
    spoofed = ((forged and not direct and os.environ.get('SPOOF') == 'true') or
               (direct and os.environ.get('DIRECT_SPOOF') == 'true') or
               (not forged and not direct and os.environ.get('NORMAL_SPOOF') == 'true'))
    ip = '192.0.2.1' if spoofed else 'unknown'
    source = 'fastly-client-ip' if os.environ.get('BAD_SOURCE') == 'true' else 'shared'
    body = json.dumps({'client': {'ip': ip, 'source': source}, 'global': {'daily_runner_seconds': 36000, 'runner_slots': 1}})
else: body = '<html></html>'
method = 'POST' if '--data-binary' in args or ('-X' in args and arg('-X') == 'POST') else 'GET'
key = method + ' ' + url
counts_path = pathlib.Path(os.environ['TEST_COUNTS'])
counts = json.loads(counts_path.read_text())
index = counts.get(key, 0)
counts[key] = index + 1
counts_path.write_text(json.dumps(counts))
if os.environ.get('EXPIRE_AFTER') == key:
    pathlib.Path(os.environ['TEST_CLOCK']).write_text('1000120')
plan = json.loads(os.environ.get('TEST_RESPONSE_PLAN', '{}'))
if key in plan:
    statuses = plan[key]
    status = str(statuses[min(index, len(statuses) - 1)])
if url.endswith('/health') and os.environ.get('BAD_HEALTH') == 'true':
    body = '{"status":"wrong"}'
writeout = arg('--write-out') or arg('-w')
if writeout:
    match = re.search(r'%output\\{([^}]+)\\}', writeout)
    if match:
        pathlib.Path(match.group(1)).write_text(status + ' server=stub cache-control= age= x-cache= x-served-by=')
    else:
        sys.stdout.write(status)
if '--fail' in args and int(status) >= 400:
    sys.stderr.write('curl: HTTP error ' + status + '\\n')
    sys.exit(22)
if arg('--dump-header'): pathlib.Path(arg('--dump-header')).write_text(headers)
if arg('-o'): pathlib.Path(arg('-o')).write_text(body)
else: sys.stdout.write(body)
''')
    (bin_dir / "date").write_text('''#!/usr/bin/env python3
import os
from pathlib import Path
print(Path(os.environ["TEST_CLOCK"]).read_text())
''')
    (bin_dir / "sleep").write_text('''#!/usr/bin/env python3
import os, sys
from pathlib import Path
p = Path(os.environ["TEST_CLOCK"])
p.write_text(str(int(p.read_text()) + int(sys.argv[1])))
''')
    for command in bin_dir.iterdir():
        command.chmod(0o755)
    counts = tmp / "counts"
    counts.write_text("{}")
    clock = tmp / "clock"
    clock.write_text("1000000")
    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "TEST_MANIFEST": str(tmp / "manifest"),
        "TEST_COUNTS": str(counts), "TEST_CLOCK": str(clock),
        "TEST_HOSTILE": str(tmp / "hostile"), "TF_VAR_try_accounts_ready": "true",
        "TF_VAR_service_images": json.dumps({"iyi-try": "front"}), "IYI_TRY_PROOF_MODE": "true",
        "IYI_TRY_PROOF_URL": "https://iyi-try--preview.web.app", "IYI_TRY_PROOF_TOKEN": "local-fake-token",
    }
    script = root / "scripts/smoke.sh"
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
        "IYI_TRY_PROOF_URL": "https://try-candidate.run.app",
        "IYI_TRY_DIRECT_URL": "https://try-candidate.run.app",
        "IYI_TRY_RUNNER_REFUSE_URLS": "https://runner-test.run.app\nhttps://runner-candidate.run.app",
        "IYI_GUIDES_PROOF_URL": "https://guides-candidate.run.app",
        "IYI_GUIDES_API_URL": "https://try-live.run.app",
        "TEST_FORBID_AUTH": "true", "TEST_FORBID_GCLOUD": "true", "NO_NOINDEX": "true",
        "IYI_TRY_PROOF_DEADLINE": "1000120", "IYI_TRY_PROOF_INTERVAL": "5",
    }

    def direct_probe(**extra):
        counts.write_text("{}")
        clock.write_text("1000000")
        result = subprocess.run(["bash", str(script)], cwd=root, env=direct_env | extra,
                                capture_output=True, text=True)
        assert "local-fake-token" not in result.stdout + result.stderr
        return result, json.loads(counts.read_text())

    result, seen = direct_probe()
    assert result.returncode == 0, (result.stdout, result.stderr, seen)
    assert "TRY-IP-001 Candidate normal:" in result.stdout and "TRY-IP-001 Hosting normal:" not in result.stdout
    assert seen["GET https://try-candidate.run.app/health"] == 1
    assert seen["GET https://try-candidate.run.app/api/v1/limits"] == 3
    assert seen["POST https://runner-test.run.app/execute"] == 1
    assert seen["POST https://runner-candidate.run.app/execute"] == 1
    assert not any("guides-candidate.run.app" in key or "try-live.run.app" in key or "iyi-packs" in key
                   for key in seen), seen

    tagged_runner = "POST https://runner-candidate.run.app/execute"
    result, seen = direct_probe(TEST_RESPONSE_PLAN=json.dumps({tagged_runner: [200]}))
    assert result.returncode != 0 and seen[tagged_runner] == 1 and "not 403" in result.stderr, (
        "a publicly callable runner tag must fail", result.stdout, result.stderr, seen)

    direct_run = "POST https://try-candidate.run.app/api/v1/run"
    for status in (404, 502, 503):
        result, seen = direct_probe(TEST_RESPONSE_PLAN=json.dumps({direct_run: [status, 200]}))
        assert result.returncode != 0 and seen[direct_run] == 1 and clock.read_text() == "1000000", (
            "a direct proof POST must not retry", status, result.stdout, result.stderr, seen)

    result, seen = direct_probe(IYI_TRY_SMOKE_SECTIONS="guides")
    assert result.returncode == 0, (result.stdout, result.stderr, seen)
    assert seen["GET https://guides-candidate.run.app/health"] == 1
    assert seen["GET https://try-live.run.app/api/v1/versions"] == 1
    assert not any("try-candidate.run.app" in key or "runner-" in key or "iyi-packs" in key or
                   "guides-candidate.run.app/api/" in key for key in seen), seen

    for invalid in (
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
        {"IYI_TRY_DIRECT_URL": "https://front-test.run.app"},
        {"IYI_TRY_RUNNER_REFUSE_URLS": ""},
        {"IYI_TRY_RUNNER_REFUSE_URLS": "https://runner-test.run.app http://runner-candidate.run.app"},
        {"IYI_TRY_SMOKE_SECTIONS": "guides", "IYI_GUIDES_API_URL": ""},
        {"IYI_TRY_SMOKE_SECTIONS": "guides", "IYI_GUIDES_API_URL": "https://guides-candidate.run.app"},
        {"IYI_TRY_SMOKE_SECTIONS": "guides", "IYI_GUIDES_PROOF_URL": "https://evil.example"},
    ):
        result, seen = direct_probe(**invalid)
        assert result.returncode != 0 and not seen, (
            "invalid direct proof configuration must fail before HTTP", invalid, result.stdout, result.stderr, seen)

print("Try and Guides smoke reject spoofed headers, runner leaks, and q=0 JSON.")
