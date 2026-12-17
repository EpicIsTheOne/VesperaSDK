"""Verify and exercise the exact locally built Windows or Linux executable."""
import hashlib
import json
import platform
import os
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parent
target = 'linux-arm64' if sys.platform == 'linux' and platform.machine().lower() in ('arm64', 'aarch64') else sys.platform
manifest = json.loads((root/'dist'/target/'SOURCE.json').read_text())
artifact = root/'dist'/target/manifest['artifact']
assert hashlib.sha256(artifact.read_bytes()).hexdigest() == manifest['sha256'], 'Candidate bytes changed'
for name, digest in manifest['source_inputs'].items():
    assert hashlib.sha256((root/name).read_bytes()).hexdigest() == digest, 'Candidate source changed: '+name
env = {**os.environ, 'VESPERA_CONNECTOR_TEST_BINARY': str(artifact)}
# Resolve the source tests and their child processes against this candidate's
# connector, including when the interpreter has a different checkout installed.
subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-s', str(root/'tests')],
               cwd=root, env=env, check=True)
