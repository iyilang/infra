#!/usr/bin/env python3
"""Hosting withdrawal recovery must restore its rewrite before public reads."""
from pathlib import Path
import sys

root = Path(__file__).resolve().parent.parent
path = Path(sys.argv[1]) if len(sys.argv) > 1 else root / '.github/workflows/terraform.yml'
text = path.read_text()
def verify(source):
    names = ['- name: Read public Docs origin', '- name: Verify Docs origin before Hosting',
             '- name: Deploy public Docs Hosting', '- name: Check public docs routes', '- name: Prove public Docs']
    indices = [source.index(name) for name in names]
    assert indices == sorted(indices), 'withdrawn Hosting must be restored before public smoke'
    deploy = source[indices[2]:indices[2]+500]
    assert "steps.docs_public_origin_check.outcome == 'success'" in deploy
verify(text)
