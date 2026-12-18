#!/usr/bin/env python3
"""Public Docs scope fails closed while unrelated pipeline work stays isolated."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('scope', ROOT / 'scripts/docs-plan-scope.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
def row(address, actions, mode='managed'):
    return {'address': address, 'mode': mode, 'change': {'actions': actions}}
def plan(*rows):
    return {'resource_changes': list(rows)}
real = json.loads((ROOT / 'scripts/fixtures/docs-pipeline-real-plan.json').read_text())
forget = json.loads((ROOT / 'scripts/fixtures/docs-failed-builder-forget-plan.json').read_text())
for candidate, mode, expected in (
    (real, 'off', 'unchanged'), (real, 'dark', 'unchanged'), (real, 'on', 'changed'),
    (forget, 'off', 'changed'),
    (plan(row('google_cloud_run_v2_service.docs_builder_staged[0]', ['create'])), 'off', 'unchanged'),
    (plan(row('google_cloud_run_v2_service.docs_builder_c[0]', ['create'])), 'dark', 'unchanged'),
    (plan(row('google_cloud_run_v2_service.docs_builder_c[0]', ['update'])), 'dark', 'unchanged'),
    (plan(row('google_cloud_run_v2_service.docs_builder_c[0]', ['create']),
          row('google_cloud_run_v2_service.docs_builder_staged[0]', ['forget']),
          row('google_cloud_run_v2_service.docs_worker_b[0]', ['create']),
          row('google_cloud_scheduler_job.docs_tick[0]', ['create'])), 'dark', 'unchanged'),
    (plan(row('google_cloud_run_v2_service.docs_builder_staged[0]', ['forget'])), 'off', 'unchanged'),
    (plan(row('google_cloud_run_v2_service.docs_builder_staged[0]', ['forget'])), 'dark', 'unchanged'),
    (plan(row('google_cloud_run_v2_service.docs_worker[0]', ['forget']),
          row('google_cloud_run_v2_service.docs_worker_b[0]', ['create']),
          row('google_cloud_scheduler_job.docs_tick[0]', ['create'])), 'dark', 'unchanged'),
    (plan(row('google_cloud_run_v2_service.docs_builder[0]', ['forget'])), 'off', 'unchanged'),
    (plan(row('google_cloud_run_v2_service.services["iyi-docs"]', ['forget'])), 'off', 'changed'),
    (plan(row('google_cloud_run_v2_service.services["iyi-docs"]', ['update'])), 'off', 'changed'),
    (plan(row('google_cloud_run_v2_service_iam_member.docs_proof_invoker["iyi-docs"]', ['update'])), 'off', 'changed'),
    (plan(row('google_cloud_run_v2_service.docs_worker_b[0]', ['delete'])), 'off', 'changed'),
    (plan(row('google_cloud_run_v2_service.try_runner["iyi-try-runner"]', ['delete','create'])), 'off', 'unchanged'),
):
    assert m.scope(candidate, mode) == expected
source = (ROOT / 'scripts/docs-plan-scope.py').read_text()
for old, new in (
    ('pipeline != "on" and (address in PIPELINE', 'False and (address in PIPELINE'),
    ('elif "docs" in address.lower():', 'elif False:'),
    ('return "changed" if changed or pipeline == "on" else "unchanged"',
     'return "changed" if changed else "unchanged"'),
):
    altered = source.replace(old, new, 1)
    assert altered != source
    namespace = {'__name__':'scope_mutant'}
    exec(compile(altered, 'scope-mutant', 'exec'), namespace)
    tests = [(real, 'off', 'unchanged'), (plan(row('google_cloud_run_v2_service.services["iyi-docs"]', ['update'])), 'off', 'changed'),
             (plan(), 'on', 'changed')]
    assert any(namespace['scope'](candidate, mode) != expected for candidate, mode, expected in tests), old
with tempfile.TemporaryDirectory() as directory:
    broken = Path(directory) / 'missing.json'
    env = os.environ | {'IYI_DOCS_PIPELINE': 'off'}
    result = subprocess.run([sys.executable, str(ROOT / 'scripts/docs-plan-scope.py'), str(broken)], env=env, capture_output=True)
    assert result.returncode != 0 and not result.stdout, 'missing plan must not classify unchanged'
for bad in (None, {}, {'resource_changes':{}}, plan(1), plan(row('x', [])), plan(row('x', ['unsupported']))):
    try: m.scope(bad, 'off')
    except ValueError: pass
    else: raise AssertionError('invalid plan accepted')
