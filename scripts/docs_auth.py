#!/usr/bin/env python3
"""Diagnose a Cloud Run invocation refusal without printing credentials."""
import base64
import json
import os
import re
import subprocess
import sys
import time


def diagnose(token, origin, service, expected):
    if service not in ('iyi-docs-builder-c', 'iyi-docs-worker-b'):
        raise RuntimeError('invalid Cloud Run service')
    if not re.fullmatch(r'[a-z0-9-]+@[a-z0-9-]+\.iam\.gserviceaccount\.com', expected):
        raise RuntimeError('invalid expected deployer identity')
    try:
        parts = token.split('.')
        if len(parts) != 3 or any(not re.fullmatch(r'[A-Za-z0-9_-]+', part) for part in parts):
            raise ValueError('malformed token')
        payload = parts[1]
        if len(payload) > 8192:
            raise ValueError('oversized token')
        claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        aud, iss, email, exp = (claims[k] for k in ('aud', 'iss', 'email', 'exp'))
        if not isinstance(aud, str) or not re.fullmatch(r'https://[a-z0-9.-]+\.run\.app', aud):
            raise ValueError('invalid audience claim')
        if iss not in ('accounts.google.com', 'https://accounts.google.com'):
            raise ValueError('invalid issuer claim')
        if not isinstance(email, str) or not re.fullmatch(r'[a-z0-9-]+@[a-z0-9-]+\.iam\.gserviceaccount\.com', email):
            raise ValueError('invalid email claim')
        if type(exp) is not int:
            raise ValueError('invalid expiry claim')
    except (ValueError, KeyError, TypeError, UnicodeError):
        raise RuntimeError('ID token claims unavailable or invalid') from None
    print(f'Cloud Run ID token unverified claims: aud={aud} iss={iss} email={email} exp={exp}', file=sys.stderr)
    print(f'Cloud Run IAM source: direct policy for {service}, not effective-access verification', file=sys.stderr)
    try:
        result = subprocess.run(['gcloud', 'run', 'services', 'get-iam-policy', service,
                                 '--project=iyi-lang', '--region=us-central1', '--format=json', '--quiet'],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20, check=True)
        if len(result.stdout) > 1_048_576:
            raise ValueError('oversized policy')
        policy = json.loads(result.stdout)
        bindings = policy['bindings']
        if not isinstance(bindings, list):
            raise ValueError('invalid policy')
        matching = [b for b in bindings if isinstance(b, dict) and b.get('role') == 'roles/run.invoker'
                    and isinstance(b.get('members'), list) and 'serviceAccount:' + expected in b['members']]
        state = 'unconditional' if any(not b.get('condition') for b in matching) else ('conditional' if matching else 'absent')
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError):
        state = 'unavailable'
    print(f'Cloud Run IAM direct deployer run.invoker binding: {state}', file=sys.stderr)
    if aud != origin or email != expected or exp <= time.time():
        raise RuntimeError('ID token audience, deployer identity, or expiry mismatch')


def main():
    try:
        diagnose(os.environ['IYI_DOCS_AUTH_TOKEN'], os.environ['IYI_DOCS_AUTH_ORIGIN'],
                 os.environ['IYI_DOCS_AUTH_SERVICE'], os.environ['IYI_DEPLOYER_SERVICE_ACCOUNT'])
    except (KeyError, RuntimeError):
        print('Cloud Run ID token diagnostics refused; credential not printed.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
