#!/usr/bin/env python3
"""Test builder verdict validation against missing and modified results."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile

spec = importlib.util.spec_from_file_location("probes", Path(__file__).with_name("check-docs-builder-probes.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
valid = ("\n".join(m.EXPECTED) + "\n").encode()
assert m.validate(valid)
assert not m.validate(valid.replace(b"PROBE inet: REFUSED\n", b"", 1))
assert not m.validate(valid.replace(b"PROBE inet: REFUSED", b"PROBE inet: ALLOWED", 1))
assert not m.validate(valid + b"PROBE unexpected: REFUSED\n")
assert not m.validate(valid.replace(b"DOCS_PROBE_OK\n", b"DOCS_PROBE_OK"))

# This is the exact first verdict in the pinned builder's confined manifest.
assert m.EXPECTED[0] == "PROBE cache-exec: OPEN" and len(m.EXPECTED) == 64
assert not m.validate(valid.replace(b"PROBE cache-exec: OPEN\n", b"", 1))
assert not m.validate(valid.replace(b"PROBE cache-exec: OPEN", b"PROBE cache-exec: REFUSED", 1))
assert not m.validate(valid.replace(b"PROBE process-enforcement: REFUSED", b"PROBE process-enforcement: LEAK", 1))
assert not m.validate(valid.replace(b"PROBE cache-exec: OPEN\n", b"PROBE cache-exec: OPEN\nPROBE cache-exec: OPEN\n", 1))
assert not m.validate(valid.replace(b"\n", b"\r\n"))
reordered = list(m.EXPECTED)
reordered[0], reordered[1] = reordered[1], reordered[0]
assert not m.validate(("\n".join(reordered) + "\n").encode())

with tempfile.TemporaryDirectory() as directory:
    path = Path(directory) / "probe"
    def run(raw):
        path.write_bytes(raw)
        return subprocess.run([sys.executable, str(Path(m.__file__)), str(path)], capture_output=True)
    result = run(valid)
    assert result.returncode == 0 and result.stdout == valid and result.stderr == b''
    result = run(valid.replace(b"PROBE inet: REFUSED\n", b"PROBE inet: LEAK\n", 1))
    assert result.returncode != 0 and b"missing (1): PROBE inet: REFUSED" in result.stderr
    assert b"unexpected (1): PROBE inet: LEAK" in result.stderr and b"Raw probe response" in result.stderr
    result = run(("\n".join(reordered) + "\n").encode())
    assert result.returncode != 0 and b"Verdict order or line formatting differs" in result.stderr
    result = run(valid.replace(b"DOCS_PROBE_OK\n", b"DOCS_PROBE_OK"))
    assert result.returncode != 0 and b"line formatting differs" in result.stderr
    result = run(b"\x1b[31mLEAK\xff\n" + valid)
    assert result.returncode != 0 and b"\\x1b" in result.stderr and b"\x1b" not in result.stderr
    result = run(b"x" * (m.MAX_RESPONSE_BYTES + 1))
    assert result.returncode != 0 and b"exceeded 65536 bytes" in result.stderr and len(result.stderr) < 2048
    result = run(b"".join(f"EXTRA_{i:03}\n".encode() for i in range(200)))
    assert result.returncode != 0 and b"more distinct lines omitted" in result.stderr
    assert b"140 more lines omitted" in result.stderr and len(result.stderr) < 20000
