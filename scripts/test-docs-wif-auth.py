#!/usr/bin/env python3
"""Reject gcloud audience-token calls that cannot use external-account WIF."""
from pathlib import Path
import re

root = Path(__file__).resolve().parent.parent


def unsafe(text):
    # Join shell continuations and multiline Python argument lists.
    text = text.replace('\\\n', ' ')
    lines = text.splitlines()
    findings = []
    for index, line in enumerate(lines):
        if 'print-identity-token' not in line:
            continue
        start = index
        for candidate in range(index, max(-1, index - 10), -1):
            fragment = ' '.join(lines[candidate:index + 1])
            if '[' in lines[candidate] and fragment.count('[') > fragment.count(']'):
                start = candidate
                break
        command = ' '.join(lines[start:index + 1])
        if command.count('[') > command.count(']'):
            for following in lines[index + 1:index + 10]:
                command += ' ' + following
                if command.count('[') <= command.count(']'):
                    break
        if '--audiences' in command and '--impersonate-service-account' not in command:
            findings.append(command)
    return findings


assert unsafe('gcloud auth print-' + 'identity-token --audiences=https://example.run.app')
assert not unsafe('gcloud auth print-' + 'identity-token --impersonate-service-account=sa --audiences=https://example.run.app')
assert unsafe('subprocess.run(["gcloud", "print-' + 'identity-token",\n "--audiences=x"])')
assert unsafe('subprocess.run([\n "gcloud",\n "print-' + 'identity-token",\n "--audiences=x",\n])')
files = [path for base in ('scripts', '.github/workflows', 'bootstrap')
         for path in (root / base).rglob('*')
         if path.is_file() and path.suffix in ('.py', '.sh', '.yml', '.yaml') and
         not path.name.startswith('test-') and '__pycache__' not in path.parts]
violations = [(str(path.relative_to(root)), unsafe(path.read_text())) for path in files if path.is_file()]
violations = [(path, lines) for path, lines in violations if lines]
assert not violations, violations

workflow = (root / '.github/workflows/terraform.yml').read_text()
for identity, consumer, audience, token_env in (
    ('docs_preapply_auth', 'Check pre-apply docs worker', 'steps.docs_preapply_audience.outputs.worker', 'IYI_DOCS_WORKER_TOKEN'),
    ('docs_builder_auth', 'Attest docs builder revision', 'steps.docs_pipeline_audiences.outputs.builder', 'IYI_DOCS_BUILDER_TOKEN'),
    ('docs_worker_auth', 'Check docs worker publication', 'steps.docs_pipeline_audiences.outputs.worker', 'IYI_DOCS_WORKER_TOKEN'),
    ('docs_ondemand_auth', 'Check on-demand documentation', 'steps.docs_pipeline_audiences.outputs.worker', 'IYI_DOCS_WORKER_TOKEN'),
):
    match = re.search(r'(?ms)^      - uses: google-github-actions/auth@[^\n]+\n        id: ' + identity + r'\n(.*?)(?=^      - (?:name|uses):|\Z)', workflow)
    assert match, identity
    action = match.group(1)
    assert 'token_format: id_token' in action and 'id_token_include_email: true' in action
    assert 'service_account: ${{ vars.IYI_DEPLOYER_SERVICE_ACCOUNT }}' in action
    assert 'id_token_audience: ${{ ' + audience + ' }}' in action
    token_step = workflow.index('id: ' + identity)
    start = workflow.index('- name: ' + consumer)
    assert token_step < start and '\n      - ' not in workflow[token_step:start], "token is not minted immediately before its call group"
    end = workflow.find('\n      - ', start)
    step = workflow[start:end if end >= 0 else None]
    assert token_env + ': ${{ steps.' + identity + '.outputs.id_token }}' in step
    if identity == 'docs_builder_auth':
        assert 'timeout-minutes: 40' in step, "builder checks must end within ID token lifetime"
    if identity == 'docs_worker_auth':
        assert 'timeout-minutes: 21' in step, "worker polling must end within ID token lifetime"
    if identity == 'docs_preapply_auth':
        assert "env.TF_VAR_docs_pin_generation == ''" in action and "env.TF_VAR_docs_pin_generation == ''" in step
        assert workflow.index('- name: Check published docs before apply') < token_step
