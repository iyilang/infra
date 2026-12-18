#!/usr/bin/env python3
"""Provision Docs logins after the current catalog migration succeeds."""
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.error import HTTPError
from urllib.parse import quote

spec = importlib.util.spec_from_file_location('packs_credentials', Path(__file__).with_name('provision-packs-db.py'))
packs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(packs)
spec = importlib.util.spec_from_file_location('sanitizer', Path(__file__).with_name('print-sanitized-log.py'))
sanitizer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sanitizer)

# Only generated values are retained for redaction, never written or logged.
_private = []


def clean(value):
    if isinstance(value, bytes):
        value = value[:8192].decode('utf-8', errors='replace')
    value = str(value)[:8192]
    for secret in _private:
        if secret:
            value = value.replace(secret, '[REDACTED]')
    return sanitizer.sanitize(value).replace('\n', ' ')[:512]


class DiagnosticError(RuntimeError):
    pass


@contextmanager
def stage(label):
    try:
        yield
    except DiagnosticError:
        raise
    except HTTPError as error:
        try:
            data = json.loads(error.read(8193))
            message = data.get('error', {}).get('message', '')
            if not isinstance(message, str):
                message = ''
        except (OSError, ValueError, TypeError, AttributeError):
            message = ''
        raise DiagnosticError(f'{label}: HTTP {error.code}: {clean(message) or "Google API request failed"}') from None
    except subprocess.CalledProcessError as error:
        detail = clean(error.stderr or b'')
        raise DiagnosticError(f'{label}: gcloud exit {error.returncode}: {detail or "no diagnostic returned"}') from None
    except RuntimeError as error:
        if str(error) == 'Latest secret version is not enabled':
            raise DiagnosticError(f'{label}: secret has versions, but latest is not ENABLED') from None
        raise DiagnosticError(f'{label}: RuntimeError') from None
    except Exception as error:
        # Unexpected errors may contain request bodies; expose only their class.
        raise DiagnosticError(f'{label}: {type(error).__name__}') from None


def image_summary(value):
    if not isinstance(value, str):
        return 'missing'
    digest = re.search(r'@sha256:([0-9a-f]{64})$', value)
    if digest:
        return 'sha256:' + digest.group(1)[:12]
    # Only this repository's generated tags are echoed.
    tag = re.search(r':([0-9a-f]{12}-[0-9a-f]{12})$', value)
    if tag:
        return 'tag:' + tag.group(1)
    return 'tag:other' if re.search(r':[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$', value) else 'invalid'


def metadata_value(value):
    if isinstance(value, str) and re.fullmatch(r'[A-Z0-9_]{1,64}', value):
        return value
    return 'unknown'


def execution_name(value):
    return value if isinstance(value, str) and re.fullmatch(r'iyi-packs-catalog-[a-z0-9-]{1,80}', value) else 'unknown'


def timestamp(value):
    return value if isinstance(value, str) and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+(?:Z|[+-][0-9:]+)', value) else 'unknown'


def catalog_job_image(job):
    try:
        images = [container['image'] for container in job['spec']['template']['spec']['template']['spec']['containers']]
    except (KeyError, TypeError, AttributeError):
        raise DiagnosticError('catalog job: missing or malformed container image') from None
    if len(images) != 1 or not isinstance(images[0], str) or not images[0]:
        raise DiagnosticError('catalog job: expected exactly one nonempty container image')
    return images[0]


def catalog_diagnostic(job, executions):
    images = [catalog_job_image(job)]
    if not isinstance(executions, list) or not executions:
        raise DiagnosticError('catalog executions: no executions returned')
    if any(not isinstance(e, dict) or not isinstance(e.get('metadata', {}).get('creationTimestamp'), str)
           or not e['metadata']['creationTimestamp'] for e in executions):
        raise DiagnosticError('catalog executions: missing creation timestamp')
    recent = sorted(executions, key=lambda e: e['metadata']['creationTimestamp'], reverse=True)[:3]
    for execution in recent:
        meta = execution.get('metadata', {})
        status = execution.get('status', {})
        if not isinstance(meta, dict) or not isinstance(status, dict):
            raise DiagnosticError('catalog executions: malformed execution metadata or status')
        count = status.get('succeededCount')
        print('Catalog execution: name=%s created=%s completed=%s succeeded=%s' % (
            execution_name(meta.get('name')), timestamp(meta.get('creationTimestamp')),
            timestamp(status.get('completionTime')), count if type(count) is int else 'unknown'))
    latest = recent[0]
    meta, status = latest.get('metadata', {}), latest.get('status', {})
    if not isinstance(meta, dict) or not isinstance(status, dict):
        raise DiagnosticError('catalog executions: malformed latest execution')
    try:
        actual = [container['image'] for container in latest['spec']['template']['spec']['containers']]
    except (KeyError, TypeError, AttributeError):
        raise DiagnosticError('catalog executions: latest execution has no valid container image') from None
    observed = image_summary(actual[0]) if len(actual) == 1 else 'invalid'
    expected = image_summary(images[0])
    tasks = latest.get('spec', {}).get('taskCount')
    succeeded = status.get('succeededCount')
    failed = status.get('failedCount', 0)
    print('Catalog latest: name=%s created=%s completed=%s tasks=%s succeeded=%s failed=%s job_image=%s execution_image=%s' % (
        execution_name(meta.get('name')), timestamp(meta.get('creationTimestamp')),
        timestamp(status.get('completionTime')), tasks if type(tasks) is int else 'unknown',
        succeeded if type(succeeded) is int else 'unknown', failed if type(failed) is int else 'unknown', expected, observed))
    if not packs.successful_execution(latest):
        raise DiagnosticError('catalog latest execution has not completed successfully for every task')
    if actual != images:
        if len(actual) != 1:
            raise DiagnosticError('catalog latest execution has unexpected container count')
        try:
            generation = job['metadata']['generation']
            current_v2 = packs.cloud_run_job_v2('iyi-packs-catalog')
            v2_generation = current_v2['generation']
            containers = current_v2['template']['template']['containers']
            if (type(generation) not in (int, str) or not str(generation).isdigit()
                    or str(generation) != str(v2_generation)
                    or not isinstance(containers, list) or len(containers) != 1
                    or containers[0]['image'] != images[0]):
                raise packs.ImageCheckError('job changed between v1 and v2 reads')
            updated = current_v2['updateTime']
            created = meta['creationTimestamp']
            print('Catalog image comparison: job_updated=%s execution_created=%s job_image=%s execution_image=%s' % (
                timestamp(updated), timestamp(created), expected, observed))
            if packs.timestamp_ns(created) <= packs.timestamp_ns(updated):
                raise packs.ImageCheckError('latest execution does not postdate job update')
            packs.catalog_index_contains(images[0], actual[0])
        except packs.ImageCheckError as error:
            raise DiagnosticError('catalog execution image cannot be verified: ' + str(error)) from None
        except (KeyError, IndexError, TypeError):
            raise DiagnosticError('catalog job v2: missing or malformed update metadata') from None


def current_catalog_succeeded(job, executions):
    try:
        catalog_diagnostic(job, executions)
        return True
    except (DiagnosticError, AttributeError, TypeError, packs.ImageCheckError):
        return False


def provision():
    with stage('read Docs rollout config'):
        with open('deploy/docs.json', encoding='utf-8') as source:
            config = json.load(source)
    if isinstance(config, dict) and set(config) == {'public'}:
        config = {'pipeline': 'off', 'on_demand': False, **config}
    if (not isinstance(config, dict) or set(config) != {'public', 'pipeline', 'on_demand'}
            or type(config['public']) is not bool or type(config['on_demand']) is not bool
            or config['pipeline'] not in ('off', 'dark', 'on')
            or (config['pipeline'] == 'on' and not config['public'])
            or (config['on_demand'] and config['pipeline'] != 'on')):
        raise DiagnosticError('Docs rollout config: invalid flags or sequence')
    if config['pipeline'] == 'off':
        print('Docs pipeline provisioning is disabled.')
        return
    if os.environ.get('TF_VAR_docs_pipeline_ready') != 'true':
        raise DiagnosticError('Docs pipeline bootstrap is not ready')
    with stage('read shared Cloud SQL instance'):
        state = packs.api('GET', f'/instances/{packs.INSTANCE}').get('state')
    if state != 'RUNNABLE':
        raise DiagnosticError('Cloud SQL instance is not RUNNABLE; state=' + metadata_value(state))
    with stage('read catalog job'):
        job = json.loads(packs.gcloud('run', 'jobs', 'describe', 'iyi-packs-catalog', '--region', 'us-central1', '--format=json'))
    with stage('read planned catalog image'):
        images = json.loads(os.environ['TF_VAR_service_images'])
        if not isinstance(images, dict) or not isinstance(images.get('iyi-packs-catalog'), str) or not images['iyi-packs-catalog']:
            raise DiagnosticError('planned catalog image is missing or invalid')
        planned = images['iyi-packs-catalog']
        current = catalog_job_image(job)
        if planned != current:
            raise DiagnosticError('catalog job differs from this run: current=%s planned=%s; deploy and run the planned catalog image before provisioning' %
                                  (image_summary(current), image_summary(planned)))
    with stage('list catalog executions'):
        executions = json.loads(packs.gcloud('run', 'jobs', 'executions', 'list', '--job', 'iyi-packs-catalog', '--region', 'us-central1', '--format=json'))
    with stage('check latest catalog execution'):
        catalog_diagnostic(job, executions)
    with stage('list Cloud SQL users'):
        users = packs.api('GET', f'/instances/{packs.INSTANCE}/users').get('items', [])
    if not isinstance(users, list) or any(not isinstance(user, dict) for user in users):
        raise DiagnosticError('Cloud SQL users: unexpected response shape')
    provision_login(users, 'docs_worker_login', 'docs_worker', 'iyi-docs-worker-database-url')
    if config['on_demand']:
        provision_login(users, 'docs_web_login', 'docs_web', 'iyi-docs-database-url')


def login_observation(matches, detail=None):
    def kind(user):
        value = user.get('type', 'BUILT_IN') if isinstance(user, dict) else None
        return value if isinstance(value, str) and re.fullmatch(r'[A-Z_]{1,40}', value) else '<invalid>'

    types = ','.join(kind(user) for user in matches[:4]) or '<none>'
    if len(matches) > 4:
        types += ',...'
    roles = detail.get('databaseRoles') if isinstance(detail, dict) else None
    if not isinstance(roles, list):
        role_text = '<missing>'
    else:
        values = [value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_]{1,63}', value)
                  else '<invalid>' for value in roles[:8]]
        role_text = '[' + ','.join(values) + (',...' if len(roles) > 8 else '') + ']'
    return f'count={len(matches)} types={types} roles={role_text}'


def provision_login(users, name, role, secret):
    matches = [u for u in users if u.get('name') == name]
    exists = bool(matches)
    print(f'{name}: login_exists={str(exists).lower()} {login_observation(matches)}')
    with stage(f'{name}: check secret version'):
        version = packs.enabled_secret(secret)
    print(f'{name}: login_exists={str(exists).lower()} secret_has_versions={str(version).lower()} latest_enabled={str(version).lower()}')
    if len(matches) > 1:
        raise DiagnosticError(f'{name}: duplicate login; {login_observation(matches)}')
    if exists != version:
        raise DiagnosticError(f'{name}: partial credential state; manual recovery required; {login_observation(matches)}')
    if exists:
        # Cloud SQL users.list omits databaseRoles, so read the individual user.
        # A missing detail field is not evidence of an empty or safe role set.
        with stage(f'{name}: read Cloud SQL user detail'):
            detail = packs.api('GET', f'/instances/{packs.INSTANCE}/users/{quote(name, safe="")}')
        if (not isinstance(detail, dict) or detail.get('name') != name
                or matches[0].get('type', 'BUILT_IN') != 'BUILT_IN'
                or detail.get('type', 'BUILT_IN') != 'BUILT_IN'
                or detail.get('databaseRoles') != [role]):
            raise DiagnosticError(f'{name}: non-built-in type or unexpected role membership; '
                                  f'list_{login_observation(matches)} detail_{login_observation([detail], detail)}')
    if not exists:
        import secrets
        import string
        import time
        password = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40))
        _private.append(password)
        with stage(f'{name}: create Cloud SQL login'):
            operation = packs.api('POST', f'/instances/{packs.INSTANCE}/users', {
                'name': name, 'password': password, 'databaseRoles': [role]})
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            with stage(f'{name}: read Cloud SQL operation'):
                result = packs.api('GET', '/operations/' + quote(operation['name'], safe=''))
            if result.get('status') == 'DONE':
                if result.get('error'):
                    error = result['error']
                    entries = error.get('errors', []) if isinstance(error, dict) else []
                    first = entries[0] if isinstance(entries, list) and entries and isinstance(entries[0], dict) else {}
                    code = metadata_value(first.get('code'))
                    message = first.get('message') if isinstance(first.get('message'), str) else ''
                    raise DiagnosticError(f'{name}: Cloud SQL user operation failed code={code}: {clean(message) or "no diagnostic returned"}')
                break
            time.sleep(3)
        else:
            raise DiagnosticError(f'{name}: Cloud SQL user operation timed out')
        url = f'postgres://{name}:{password}@/packs?host=/cloudsql/{packs.PROJECT}:us-central1:{packs.INSTANCE}'
        _private.append(url)
        with stage(f'{name}: add secret version'):
            packs.gcloud('secrets', 'versions', 'add', secret, '--data-file=-', input_bytes=url.encode())
    print(f'Docs {role} credential is present.')


if __name__ == '__main__':
    try:
        provision()
    except DiagnosticError as error:
        print('Docs credential provisioning failed: ' + clean(error), file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        print('Docs credential provisioning failed: unexpected ' + type(error).__name__, file=sys.stderr)
        sys.exit(1)
