#!/usr/bin/env python3
"""Exercise builder liveness, boot polling, attestation and refusal cases."""
import base64
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

root = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('verdicts', root / 'scripts/check-docs-builder-probes.py')
verdicts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verdicts)
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    revision, pipeline = 'iyi-docs-builder-c-00001-test', 'a' * 64
    health = {'ok': True, 'confined': True, 'unsafe': False, 'revision': revision, 'pipeline': pipeline,
              'compiler': {'version': '0.22.0', 'sha256': 'a6e5710e276b2b63b93591e1a6c6012d6df2a091898fc34ff3fdb99bb13d2038'}}
    service = {'status': {'latestReadyRevisionName': revision, 'latestCreatedRevisionName': revision,
                          'traffic': [{'revisionName': revision, 'percent': 100}]}}
    (tmp / 'health').write_text(json.dumps(health)); (tmp / 'service').write_text(json.dumps(service))
    (tmp / 'probes').write_text('\n'.join(verdicts.EXPECTED) + '\n')
    (tmp / 'curl').write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
p=pathlib.Path(os.environ['FAKE_DIR']); a=sys.argv; headers=sys.stdin.read()
assert 'Bearer ' + os.environ['IYI_DOCS_BUILDER_TOKEN'] in headers
url=a[-1]; out=pathlib.Path(a[a.index('--output')+1]); out.parent.mkdir(exist_ok=True)
if url.endswith('/live') or url.endswith('/health'):
 assert '--fail' not in a and '--max-filesize' in a and a[a.index('--max-filesize')+1]=='4096'
 assert '--max-time' in a and 1 <= int(a[a.index('--max-time')+1]) <= 10
 with (p/'requests').open('a') as f: f.write(url.rsplit('/',1)[-1]+'\\n')
if url.endswith('/live'):
 count=int((p/'live_count').read_text()) if (p/'live_count').exists() else 0; (p/'live_count').write_text(str(count+1))
 sequence=json.loads(os.environ.get('LIVE_SEQUENCE','[]'))
 if count < len(sequence): status,data=sequence[count]
 else: status=os.environ.get('LIVE_STATUS','200'); data=os.environ.get('LIVE_BODY','{"ok":true}')
elif url.endswith('/health'):
 count=int((p/'count').read_text()) if (p/'count').exists() else 0; (p/'count').write_text(str(count+1))
 sequence=json.loads(os.environ.get('HEALTH_SEQUENCE','[]'))
 if count < len(sequence): status,data=sequence[count]
 else: status,data='200',(p/'health').read_text()
elif url.endswith('/probe'):
 count=int((p/'probe_count').read_text()) if (p/'probe_count').exists() else 0; (p/'probe_count').write_text(str(count+1))
 sequence=json.loads(os.environ.get('PROBE_SEQUENCE','[]'))
 if count < len(sequence): status,data=sequence[count]
 else: status=os.environ.get('PROBE_STATUS','200'); data=os.environ.get('PROBE_BODY') or (p/'probes').read_text()
else: sys.exit(2)
if status=='transport': sys.exit(28)
out.write_text(data)
if '--write-out' in a: print(status,end='')
elif status!='200': sys.exit(22)
''')
    (tmp / 'gcloud').write_text('''#!/usr/bin/env python3
import os, pathlib, sys
p=pathlib.Path(os.environ['FAKE_DIR'])
if sys.argv[1:4] == ['run','services','describe']: print((p/'service').read_text())
elif sys.argv[1:4] == ['run','services','get-iam-policy']: print('{"bindings":[]}')
elif sys.argv[1:3] == ['storage','cp']: (p/'uploaded').write_bytes(pathlib.Path(sys.argv[-2]).read_bytes())
elif sys.argv[1:3] == ['storage','cat']: print((p/'uploaded').read_text())
else: sys.exit(2)
''')
    (tmp / 'sleep').write_text('#!/bin/sh\nprintf "%s\\\\n" "$1" >> "$FAKE_DIR/sleeps"\nexit 0\n')
    for name in ('curl','gcloud','sleep'): (tmp/name).chmod(0o755)
    env = os.environ | {'PATH': str(tmp) + os.pathsep + os.environ['PATH'], 'FAKE_DIR': str(tmp),
                        'IYI_DOCS_BUILDER_URL': 'https://builder-123.run.app', 'IYI_DOCS_BUILDER_TOKEN': 'token'}
    def run(script='scripts/docs-builder-proof.sh', **values):
        for name in ('count','live_count','probe_count','uploaded','sleeps','requests'):
            (tmp/name).unlink(missing_ok=True)
        return subprocess.run(['bash',script],cwd=root,env=env|values,capture_output=True,text=True,timeout=15)
    initial = run()
    assert initial.returncode == 0
    assert f'Builder identity: revision={revision} pipeline={pipeline} compiler=0.22.0' in initial.stdout
    assert health['compiler']['sha256'] in initial.stdout
    assert json.loads((tmp/'uploaded').read_text()) == {'revision':revision,'pipeline':pipeline}
    encode=lambda obj: base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip('=')
    credential=encode({'alg':'RS256'})+'.'+encode({'aud':'https://builder-123.run.app',
        'iss':'https://accounts.google.com', 'email':'iyi-deployer@iyi-lang.iam.gserviceaccount.com',
        'exp':int(time.time())+3600})+'.signature'
    result=run(IYI_DOCS_BUILDER_TOKEN=credential, IYI_DEPLOYER_SERVICE_ACCOUNT='iyi-deployer@iyi-lang.iam.gserviceaccount.com',
               LIVE_SEQUENCE=json.dumps([['403','forbidden'],['200','{"ok":true}']]))
    assert result.returncode == 0 and (tmp/'requests').read_text().splitlines()[:2] == ['live','live'], result.stderr
    assert credential not in result.stdout + result.stderr
    pending=json.dumps([['503','{"ok":false,"reason":"startup in progress"}'], ['503','{"ok":false,"reason":"startup in progress"}']])
    assert run(HEALTH_SEQUENCE=pending).returncode == 0
    assert (tmp/'sleeps').read_text().splitlines() == ['2','2']
    assert (tmp/'requests').read_text().splitlines() == ['live','health','health','health','health']
    # The probe may reach a second instance that is still booting.
    assert run(PROBE_SEQUENCE=json.dumps([['503','{"ok":false,"reason":"startup in progress"}']])).returncode == 0
    assert (tmp/'probe_count').read_text() == '2'
    for label, values in (
        ('live refused', {'LIVE_STATUS':'503'}), ('live malformed', {'LIVE_BODY':'bad'}),
        ('live false', {'LIVE_BODY':'{"ok":false}'}),
        ('boot failed', {'HEALTH_SEQUENCE':json.dumps([['503','{"ok":false,"reason":"probe failed"}']])}),
        ('503 malformed', {'HEALTH_SEQUENCE':json.dumps([['503','bad']])}),
        ('unexpected 429', {'HEALTH_SEQUENCE':json.dumps([['429','busy']])}),
        ('transport', {'HEALTH_SEQUENCE':json.dumps([['transport','']])}),
        ('oversized', {'HEALTH_SEQUENCE':json.dumps([['503','x'*5000]])}),
        ('healthy malformed', {'HEALTH_SEQUENCE':json.dumps([['200','bad']])}),
        ('multiple JSON', {'HEALTH_SEQUENCE':json.dumps([['200',json.dumps(health)+'\\n{}']])}),
        ('pending extra JSON', {'HEALTH_SEQUENCE':json.dumps([['503','{\"ok\":false,\"reason\":\"startup in progress\"}\\n{}']])}),
        ('revision drift', {'HEALTH_SEQUENCE':json.dumps([['200',json.dumps(health | {'revision':'other'})]])}),
        ('compiler mismatch', {'HEALTH_SEQUENCE':json.dumps([['200',json.dumps(health | {'compiler':{'version':'wrong','sha256':'bad'}})]])}),
        ('post-probe mismatch', {'HEALTH_SEQUENCE':json.dumps([['200',json.dumps(health)], ['200',json.dumps(health | {'pipeline':'b'*64})]])}),
        ('pending wrong ok', {'HEALTH_SEQUENCE':json.dumps([['503','{"ok":true,"reason":"startup in progress"}']])}),
    ):
        result=run(**values); assert result.returncode != 0 and not (tmp/'uploaded').exists(), (label,result.stderr)
    (tmp/'probes').write_text('DOCS_PROBE_OK\n')
    result = run()
    assert result.returncode != 0 and not (tmp/'uploaded').exists()
    assert f'Builder identity: revision={revision} pipeline={pipeline} compiler=0.22.0' in result.stdout
    assert 'missing (1): PROBE cache-exec: OPEN' in result.stderr and 'Raw probe response' in result.stderr
    (tmp/'probes').write_text('\n'.join(verdicts.EXPECTED)+'\n')
    (tmp/'health').write_text(json.dumps(health | {'unsafe':True})); assert run().returncode != 0 and not (tmp/'uploaded').exists()
    (tmp/'health').write_text(json.dumps(health))
    broken_service = service | {'status': service['status'] | {'latestCreatedRevisionName':'other'}}
    (tmp/'service').write_text(json.dumps(broken_service)); assert run().returncode != 0 and not (tmp/'uploaded').exists()
    (tmp/'service').write_text(json.dumps(service))
    # Exercise deadline without a 15-minute test: alter only the copied deadline.
    source=(root/'scripts/docs-builder-proof.sh').read_text()
    assert 'deadline=$((SECONDS + 900))' in source
    shortened=tmp/'shortened.sh'
    shortened.write_text(source.replace('deadline=$((SECONDS + 900))', 'deadline=$((SECONDS + 1))'))
    sequence=json.dumps([['503','{\"ok\":false,\"reason\":\"startup in progress\"}']]*1000)
    result=run(str(shortened), HEALTH_SEQUENCE=sequence)
    assert result.returncode != 0 and 'timed out' in result.stderr and not (tmp/'uploaded').exists()
    failed=run(HEALTH_SEQUENCE=json.dumps([['503','{\"ok\":false,\"reason\":\"probe failed\"}']]))
    assert '503' in failed.stderr and 'probe failed' in failed.stderr
    # A failed probe must say why: the builder's reason is in the HTTP error body, bounded and printable.
    reason='boot confinement mismatches=1 doc/scratch status=125 docs sandbox: [Errno 3] No such process watcher=uid-census error=ProcessLookupError'
    failed=run(PROBE_STATUS='500', PROBE_BODY=json.dumps({'reason':reason}))
    assert failed.returncode != 0 and not (tmp/'uploaded').exists()
    assert 'Builder /probe returned status 500; body: ' in failed.stderr and reason in failed.stderr, failed.stderr
    oversized=run(PROBE_STATUS='500', PROBE_BODY='A'*5000+'END\x1b[31mred')
    assert oversized.returncode != 0 and 'A'*4096 in oversized.stderr and 'A'*4097 not in oversized.stderr
    assert 'END' not in oversized.stderr and '\x1b' not in oversized.stderr
    transport=run(PROBE_STATUS='transport')
    assert transport.returncode != 0 and 'Builder /probe transport failure' in transport.stderr and not (tmp/'uploaded').exists()
    # Each of these changes previously admitted a failure or removed the bound.
    mutations = (
        ('no liveness', 'fetch_status /live "$tmp/live" 10 || exit 1', 'echo >"$tmp/live"; status=200'),
        ('accept failed boot', '.[0].reason == "startup in progress"', '.[0].reason != "startup in progress"'),
        ('skip strict health', '.confined == true and .unsafe == false', '.confined == true'),
        ('hide probe failure body', 'LC_ALL=C head -c 4096 "$output" | LC_ALL=C tr -cd', 'true | LC_ALL=C tr -cd'),
        ('missing two-second interval', 'sleep "$((remaining < 2 ? remaining : 2))"', 'sleep 1'),
    )
    for label, old, new in mutations:
        assert old in source, label
        mutant=tmp/'mutant.sh'; mutant.write_text(source.replace(old,new,1))
        if label == 'no liveness':
            result=run(str(mutant))
            assert result.returncode != 0, label
        elif label == 'accept failed boot':
            result=run(str(mutant),HEALTH_SEQUENCE=json.dumps([['503','{\"ok\":false,\"reason\":\"probe failed\"}']]))
            assert result.returncode == 0, label
        elif label == 'hide probe failure body':
            result=run(str(mutant), PROBE_STATUS='500', PROBE_BODY='{"reason":"visible cause"}')
            assert result.returncode != 0 and 'visible cause' not in result.stderr, label
        elif label == 'skip strict health':
            (tmp/'health').write_text(json.dumps(health | {'unsafe':True}))
            # The second check remains strict, so supply a healthy post-probe body.
            result=run(str(mutant),HEALTH_SEQUENCE=json.dumps([['200',json.dumps(health | {'unsafe':True})],['200',json.dumps(health)]]))
            assert result.returncode == 0, label
            (tmp/'health').write_text(json.dumps(health))
        else:
            result=run(str(mutant),HEALTH_SEQUENCE=pending)
            assert result.returncode == 0 and (tmp/'sleeps').read_text().splitlines() != ['2','2'], label
