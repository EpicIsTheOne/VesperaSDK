"""Optional exact-binary smoke, enabled only with an owned candidate path."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import httpx


@unittest.skipUnless(os.getenv('VESPERA_CONNECTOR_TEST_BINARY'), 'No packaged candidate selected')
class PackagedTests(unittest.TestCase):
    def check_binary(self, session):
        binary = str(Path(os.environ['VESPERA_CONNECTOR_TEST_BINARY']).resolve())
        with tempfile.TemporaryDirectory() as directory:
            env = {**os.environ, 'LOCALAPPDATA': directory, 'APPDATA': directory, 'XDG_CONFIG_HOME': directory}
            # The candidate owns this temporary configuration, never the user's normal connector.
            process = subprocess.Popen([binary, 'run', '--config-dir', directory] + (['--session'] if session else []), env=env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic()+30
                paths = []
                while not paths and time.monotonic()<deadline and process.poll() is None:
                    paths = list(Path(directory).rglob('runtime.json'))
                    time.sleep(.05)
                self.assertTrue(paths, 'Packaged runtime failed to start')
                value = json.loads(paths[0].read_text())
                headers = {'Authorization': 'Bearer '+value['token']}
                with httpx.Client(base_url=f"http://127.0.0.1:{value['port']}", timeout=10, trust_env=False) as client:
                    self.assertEqual(client.get('/').status_code, 200)
                    status = client.get('/api/status', headers=headers)
                    self.assertEqual(status.status_code, 200, status.text)
                    self.assertEqual(client.post('/api/configure', headers=headers, json={'api_key':'fixture-packaged-key'}).status_code, 200)
                    self.assertTrue(client.get('/api/status', headers=headers).json()['has_api_key'])
                    self.assertEqual(client.post('/api/configure', headers=headers, json={'api_key':''}).status_code, 200)
                    self.assertFalse(client.get('/api/status', headers=headers).json()['has_api_key'])
                    self.assertEqual(client.post('/api/shutdown', headers=headers, json={}).status_code, 200)
                process.wait(timeout=15)
                self.assertEqual(process.returncode, 0, process.stderr.read().decode(errors='replace'))
            finally:
                if process.poll() is None:
                    if sys.platform == 'win32':
                        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    else:
                        process.terminate()
                    process.wait(timeout=10)
                process.stdout.close();process.stderr.close()


    def test_packaged_auto_mcp(self):
        from test_byoa_connector import FakeVespera, wait_for
        from vespera_connector.proactive import parse
        binary = str(Path(os.environ['VESPERA_CONNECTOR_TEST_BINARY']).resolve())
        site = FakeVespera()
        self.addCleanup(site.close)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            if sys.platform != 'win32':
                from vespera_connector.linux import SystemdVault
                try:
                    SystemdVault(home).probe()
                except ValueError:
                    self.skipTest('Systemd user credential encryption unavailable')
                (home/'config.json').write_text('{"vault":"systemd"}')
            (home/'.env').write_text('API_SERVER_KEY=fixture-local')
            config = home/'config.yaml'
            config.write_text('model: demo\n')
            env = dict(os.environ, HERMES_HOME=directory)
            process = subprocess.Popen([binary, 'run', '--config-dir', directory], env=env, stdin=subprocess.DEVNULL)
            try:
                path = home/'runtime.json'
                self.assertTrue(wait_for(path.exists, 25))
                runtime = json.loads(path.read_text())
                with httpx.Client(base_url=f"http://127.0.0.1:{runtime['port']}/api/",
                                  headers={'Authorization': 'Bearer '+runtime['token']}, trust_env=False, timeout=10) as c:
                    c.post('configure', json={'vespera_url': site.url}).raise_for_status()
                    c.post('agent/configure', json={'kind': 'hermes', 'api_key': 'fixture-local'}).raise_for_status()
                    c.post('agent/pair', json={}).raise_for_status()
                    self.assertNotIn('vespera', config.read_text())
                    site.claimed = True
                    get = lambda: c.get('agent/status').raise_for_status().json()
                    self.assertTrue(wait_for(lambda: get()['paired'], 10))
                    self.assertFalse(get()['capabilities']['proactive'])
                    spec = parse(config.read_text(), 'hermes')['mcp_servers']['vespera']
                    self.assertEqual(Path(spec['command']).resolve(), Path(binary))
                    self.assertEqual(c.get('agent/tools', headers={'X-Vespera-MCP-Binding': 'stale'}).status_code, 403)
                    request = '{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
                    resp = subprocess.run([binary, *spec['args']], input=request, text=True,
                                          capture_output=True, check=True, timeout=25, env=env)
                    self.assertTrue(json.loads(resp.stdout)['result']['tools'])
                    self.assertTrue(get()['capabilities']['proactive'])
                    c.post('agent/configure', json={'proactive': False}).raise_for_status()
                    self.assertEqual(c.post('agent/tool', json={'name':'set_expression'}).status_code, 403)
                    self.assertFalse(site.tool_calls)
                    c.post('agent/disconnect', json={}).raise_for_status()
                    c.post('agent/configure', json={'api_key': ''}).raise_for_status()
                    c.post('shutdown', json={}).raise_for_status()
                process.wait(12)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(12)

    def test_packaged_session_runtime(self):
        self.check_binary(True)

    @unittest.skipUnless(sys.platform == 'win32', 'Linux desktop vault needs an unlocked desktop session')
    def test_packaged_windows_credential_manager(self):
        self.check_binary(False)


if __name__ == '__main__': unittest.main()
