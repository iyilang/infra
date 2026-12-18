#!/usr/bin/env python3
"""Exercise the plan policy on redacted Google provider v8 create shapes."""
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
fixture = json.loads((ROOT / 'scripts/fixtures/docs-pipeline-real-plan.json').read_text())
image = next(r['change']['after']['template'][0]['containers'][0]['image'] for r in fixture['resource_changes']
             if r['address'] == 'google_cloud_run_v2_service.docs_builder_c[0]')
original_open = Path.open

def config_open(path, *args, **kwargs):
    if path.name == 'docs.json':
        return io.StringIO('{"public":true,"pipeline":"dark","on_demand":false}')
    return original_open(path, *args, **kwargs)

def check(plan):
    # The fixture excludes unrelated existing public Docs resources.
    with patch.object(Path, 'open', config_open), patch.object(gate, 'docs_resource_errors', return_value=[]):
        return gate.check(plan, docs_pipeline_image=image, docs_image='unused',
                          packs_flags={'database_provision': False, 'database_ready': False, 'catalog_paused': False})

assert not check(fixture), check(fixture)

# Terraform reports builder liveness independently of its attestation health.
# An active plan may only carry the exact /live startup route.
for bad_path in ('/health', '/', '/ready'):
    mutant = copy.deepcopy(fixture)
    builder_change = next(r['change'] for r in mutant['resource_changes']
                          if r['address'] == 'google_cloud_run_v2_service.docs_builder_c[0]')
    builder_change['after']['template'][0]['containers'][0]['startup_probe'][0]['http_get'][0]['path'] = bad_path
    assert check(mutant), f'wrong startup probe {bad_path} accepted'

for mode, enabled in (('on', False), ('on-demand', True)):
    row = fixture['scenarios'][mode]
    change = row['change']
    service_image = change['after']['template'][0]['containers'][0]['image']
    def check_service(candidate):
        return gate.check_docs_service(row, candidate['after'], candidate, True, service_image, 'on', enabled)
    assert not check_service(change), (mode, check_service(change))
    for mutate in (
        lambda c: c['after']['template'][0]['containers'][0]['resources'][0]['limits'].update(memory='512Mi'),
        lambda c: next(e for e in c['after']['template'][0]['containers'][0]['env'] if e['name'] == 'DOCS_DIR').update(value='/app/docs-store'),
        lambda c: next(v for v in c['after']['template'][0]['volumes'] if v['name'] == 'docs-store')['gcs'][0].update(read_only=False),
    ):
        mutant = copy.deepcopy(change)
        mutate(mutant)
        assert check_service(mutant), f'{mode}: unsafe real service shape accepted'
    if enabled:
        mutant = copy.deepcopy(change)
        next(e for e in mutant['after']['template'][0]['containers'][0]['env'] if e['name'] == 'DATABASE_URL')['value_source'][0]['secret_key_ref'][0]['secret'] = 'wrong-secret'
        assert check_service(mutant), 'on-demand wrong secret accepted'

def resource(plan, name):
    return next(r for r in plan['resource_changes'] if r['address'] == name)['change']

builder = 'google_cloud_run_v2_service.docs_builder_c[0]'
worker = 'google_cloud_run_v2_service.docs_worker_b[0]'
scheduler = 'google_cloud_scheduler_job.docs_tick[0]'
builder_grant = 'google_cloud_run_v2_service_iam_member.docs_pipeline_invoker["builder-worker"]'
for mutate in (
    lambda p: resource(p, builder)['after']['template'][0].update(service_account='evil@example.test'),
    lambda p: resource(p, builder)['after'].update(invoker_iam_disabled=True),
    lambda p: resource(p, builder_grant)['after'].update(member='allUsers'),
    lambda p: resource(p, builder)['after']['scaling'][0].update(max_instance_count=9),
    lambda p: resource(p, worker)['after_unknown']['scaling'][0].update(max_instance_count=True),
    lambda p: resource(p, worker)['after_unknown']['template'][0]['containers'][0]['ports'][0].update(container_port=True),
    lambda p: resource(p, scheduler)['after_unknown']['retry_config'][0].update(retry_count=True),
    lambda p: resource(p, scheduler)['after']['retry_config'][0].update(retry_count=1),
    lambda p: resource(p, scheduler)['after']['http_target'][0]['oidc_token'][0].update(service_account_email='evil@example.test'),
):
    mutant = copy.deepcopy(fixture)
    mutate(mutant)
    assert check(mutant), 'unsafe provider-shaped plan was accepted'
for address, path in ((worker, 'builder'), (scheduler, 'uri'), (scheduler, 'audience')):
    mutant = copy.deepcopy(fixture)
    configs = mutant['configuration']['root_module']['resources']
    if path == 'builder':
        worker_change = resource(mutant, worker)
        env = worker_change['after']['template'][0]['containers'][0]['env']
        idx = next(i for i, item in enumerate(env) if item['name'] == 'DOCS_BUILDER_URL')
        worker_change['after_unknown']['template'][0]['containers'][0]['env'][idx]['value'] = True
        entry = next(r for r in configs if r['address'] == 'google_cloud_run_v2_service.docs_worker_b')
        entry['expressions']['template'][0]['containers'][0]['env'][0]['value']['references'] = ['google_cloud_run_v2_service.evil.uri']
    else:
        entry = next(r for r in configs if r['address'] == 'google_cloud_scheduler_job.docs_tick')
        target = entry['expressions']['http_target'][0]
        expression = target['uri'] if path == 'uri' else target['oidc_token'][0]['audience']
        expression['references'] = ['google_cloud_run_v2_service.evil.uri']
    assert check(mutant), f'wrong {path} target accepted'
    mutant = copy.deepcopy(fixture)
    configs = mutant['configuration']['root_module']['resources']
    if path == 'builder':
        worker_change = resource(mutant, worker)
        env = worker_change['after']['template'][0]['containers'][0]['env']
        idx = next(i for i, item in enumerate(env) if item['name'] == 'DOCS_BUILDER_URL')
        worker_change['after_unknown']['template'][0]['containers'][0]['env'][idx]['value'] = True
        entry = next(r for r in configs if r['address'] == 'google_cloud_run_v2_service.docs_worker_b')
        expression = entry['expressions']['template'][0]['containers'][0]['env'][0]['value']
    else:
        entry = next(r for r in configs if r['address'] == 'google_cloud_scheduler_job.docs_tick')
        target = entry['expressions']['http_target'][0]
        expression = target['uri'] if path == 'uri' else target['oidc_token'][0]['audience']
    expression['constant_value'] = 'https://evil.test'
    assert check(mutant), f'ambiguous {path} expression accepted'
    expression.pop('constant_value')
    expression['references'].append(expression['references'][0])
    assert check(mutant), f'duplicate {path} references accepted'
# Terraform JSON records references, not literal interpolation prefixes or suffixes.
# Refuse a changed expression even when it retains the same referenced resource.
builder_source = (ROOT / 'terraform/resource.google_cloud_run_v2_service.docs_pipeline.tf').read_text()
assert gate.docs_pipeline_source_valid('builder', builder_source)
scheduler_source = (ROOT / 'terraform/resource.google_cloud_scheduler_job.docs_tick.tf').read_text()
for kind, original, bad in (
    ('builder', builder_source, builder_source.replace(
        'value = google_cloud_run_v2_service.docs_builder_c[0].uri',
        'value = "https://evil.test/?x=${google_cloud_run_v2_service.docs_builder_c[0].uri}"')),
    ('uri', scheduler_source, scheduler_source.replace(
        '${google_cloud_run_v2_service.docs_worker_b[0].uri}/tick',
        '${google_cloud_run_v2_service.docs_worker_b[0].uri}/wrong')),
    ('audience', scheduler_source, scheduler_source.replace(
        'audience              = google_cloud_run_v2_service.docs_worker_b[0].uri',
        'audience              = "https://evil.test/?x=${google_cloud_run_v2_service.docs_worker_b[0].uri}"')),
):
    assert bad != original and gate.docs_pipeline_source_valid(kind, original)
    assert not gate.docs_pipeline_source_valid(kind, bad), f'wrong literal {kind} expression accepted'
    assert not gate.docs_pipeline_source_valid(kind, '/*\n' + original + '\n*/'), f'commented {kind} expression accepted'
    actual = gate.docs_pipeline_source_valid
    candidate = copy.deepcopy(fixture)
    if kind == 'builder':
        worker_change = resource(candidate, worker)
        env = worker_change['after']['template'][0]['containers'][0]['env']
        idx = next(i for i, item in enumerate(env) if item['name'] == 'DOCS_BUILDER_URL')
        worker_change['after_unknown']['template'][0]['containers'][0]['env'][idx]['value'] = True
    with patch.object(gate, 'docs_pipeline_source_valid',
                      side_effect=lambda field: actual(field, bad if field == kind else (
                          builder_source if field == 'builder' else scheduler_source))):
        assert check(candidate), f'changed {kind} source passed the real plan gate'
print('Redacted real plan accepted; identity, IAM, limits and target mutations rejected.')
