#!/usr/bin/env python3
"""Constrain the temporary forget to the actual never-ready builder."""
import copy
import importlib.util
import io
import json
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('gate', ROOT / 'scripts/check-plan.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
fixture = json.loads((ROOT / 'scripts/fixtures/docs-failed-builder-forget-plan.json').read_text())
BUILDER = 'google_cloud_run_v2_service.docs_builder[0]'
DOCS = 'google_cloud_run_v2_service.services["iyi-docs"]'
image = next(r for r in fixture['resource_changes'] if r['address'] == DOCS)['change']['after']['template'][0]['containers'][0]['image']
original_open = Path.open

def check(plan, rollout=None):
    def config_open(path, *args, **kwargs):
        if path.name == 'docs.json':
            return io.StringIO(json.dumps(rollout if rollout is not None else {'public': True}))
        return original_open(path, *args, **kwargs)
    # Other public resources are intentionally omitted from this incident fixture.
    with patch.object(Path, 'open', config_open), patch.object(gate, 'docs_resource_errors', return_value=[]):
        return gate.check(plan, docs_image=image,
                          packs_flags={'database_provision': False, 'database_ready': False, 'catalog_paused': False})

def change(plan):
    return next(r for r in plan['resource_changes'] if r['address'] == BUILDER)

assert not check(fixture), check(fixture)
allowed_rollout = {'public': True, 'pipeline': 'off', 'on_demand': False}
assert gate.is_failed_docs_builder_forget(change(fixture), fixture, allowed_rollout)
for rollout in (None, {}, {'public': False, 'pipeline': 'off', 'on_demand': False},
                {'public': True, 'pipeline': 'dark', 'on_demand': False},
                {'public': True, 'pipeline': 'on', 'on_demand': False},
                {'public': True, 'pipeline': 'off', 'on_demand': True}):
    assert not gate.is_failed_docs_builder_forget(change(fixture), fixture, rollout), rollout
for label, mutate in (
    ('wrong address', lambda r: r.update(address='google_cloud_run_v2_service.docs_worker[0]')),
    ('wrong type', lambda r: r.update(type='google_cloud_scheduler_job')),
    ('wrong mode', lambda r: r.update(mode='data')),
    ('wrong reason', lambda r: r.update(action_reason='replace_because_tainted')),
    ('delete reason', lambda r: r.update(action_reason='delete_because_count_index')),
    ('delete action', lambda r: r['change'].update(actions=['delete'])),
    ('original deletion', lambda r: (r.update(action_reason='delete_because_count_index'), r['change'].update(actions=['delete']))),
    ('deposed', lambda r: r.update(deposed='old')),
    ('previous address', lambda r: r.update(previous_address='elsewhere')),
    ('replace', lambda r: r['change'].update(actions=['delete', 'create'])),
    ('non-null after', lambda r: r['change'].update(after={})),
    ('missing after', lambda r: r['change'].pop('after')),
    ('missing before', lambda r: r['change'].update(before=None)),
    ('wrong id', lambda r: r['change']['before'].update(id='projects/other/locations/us-central1/services/iyi-docs-builder')),
    ('wrong name', lambda r: r['change']['before'].update(name='iyi-docs-worker')),
    ('wrong project', lambda r: r['change']['before'].update(project='other')),
    ('wrong region', lambda r: r['change']['before'].update(location='europe-west1')),
    ('deletion protected', lambda r: r['change']['before'].update(deletion_protection=True)),
    ('public', lambda r: r['change']['before'].update(invoker_iam_disabled=True)),
    ('ready revision', lambda r: r['change']['before'].update(latest_ready_revision='revision')),
    ('missing revision field', lambda r: r['change']['before'].pop('latest_ready_revision')),
    ('uri present', lambda r: r['change']['before'].update(uri='https://builder.run.app')),
    ('missing uri', lambda r: r['change']['before'].pop('uri')),
    ('wrong SA', lambda r: r['change']['before']['template'][0].update(service_account='other@example.test')),
    ('missing SA template', lambda r: r['change']['before'].pop('template')),
    ('import', lambda r: r['change'].update(importing={'id':'other'})),
):
    candidate = copy.deepcopy(fixture)
    target = change(candidate)
    mutate(target)
    assert not gate.is_failed_docs_builder_forget(target, candidate, allowed_rollout), f'{label} passed exception'
    assert check(candidate), f'{label} accepted'
for value in (True, 'true', None, 0):
    candidate = copy.deepcopy(fixture)
    candidate['variables']['docs_pipeline_ready']['value'] = value
    assert not gate.is_failed_docs_builder_forget(change(candidate), candidate, allowed_rollout)
    assert check(candidate), f'readiness {value!r} accepted'
assert check(fixture, {'public': True, 'pipeline': 'on', 'on_demand': False}), 'active pipeline forget accepted'
for address, kind in (('google_cloud_run_v2_service.docs_worker[0]', 'google_cloud_run_v2_service'),
                      ('google_cloud_scheduler_job.docs_tick[0]', 'google_cloud_scheduler_job'),
                      ('google_cloud_run_v2_service.services["iyi-docs"]', 'google_cloud_run_v2_service')):
    candidate = copy.deepcopy(fixture)
    candidate['resource_changes'].append({'address': address, 'mode':'managed','type':kind,
                                          'change':{'actions':['delete'], 'before':{}, 'after':None}})
    assert check(candidate), f'extra deletion {address} accepted'
    candidate = copy.deepcopy(fixture)
    candidate['resource_changes'].append({'address': address, 'mode':'managed','type':kind,
                                          'action_reason':'delete_because_no_resource_config',
                                          'change':{'actions':['forget'], 'before':{}, 'after':None}})
    assert check(candidate), f'extra forget {address} accepted'
candidate = copy.deepcopy(fixture)
candidate['resource_changes'].append(copy.deepcopy(change(candidate)))
assert check(candidate), 'duplicate builder forget accepted'
candidate = copy.deepcopy(fixture)
staged = copy.deepcopy(change(candidate))
staged['address'] = 'google_cloud_run_v2_service.docs_builder_staged[0]'
staged['change'] = {'actions': ['create'], 'before': None,
                    'after': {'name': 'iyi-docs-builder', 'project': 'iyi-lang', 'location': 'us-central1'}}
candidate['resource_changes'].append(staged)
assert check(candidate), 'staged builder was allowed to create the orphaned service'
print('Only the never-ready Docs builder forget is allowed during disabled recovery.')
