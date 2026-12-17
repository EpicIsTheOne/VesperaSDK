"""Only the locally authenticated profile gets a Vespera MCP entry."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from vespera_connector import proactive
from vespera_connector.agent import AgentRuntime
from vespera_connector.config import Store, MemoryVault


class Registration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = patch.dict(os.environ, {'HERMES_HOME': tmp.name, 'OPENCLAW_CONFIG_PATH': str(self.home/'openclaw.json')})
        env.start()
        self.addCleanup(env.stop)
        self.config = self.home/'config.yaml'
        self.config.write_bytes(b'# keep\r\nmodel: demo\r\nmcp_servers:\r\n  other: {command: example}\r\n')
        (self.home/'.env').write_text('API_SERVER_KEY="fixture"\n')
        self.store = Store(self.home/'connector', vault=Mock(wraps=MemoryVault()))
        self.agent = AgentRuntime(self.store)
        self.addCleanup(self.agent.close)

    def approve(self, **settings):
        self.agent.configure(dict(api_key='fixture', **settings))
        self.agent.vespera = Mock(return_value={'character_id': 'character', 'token': 'fixture-token'})
        self.agent.pair_secret = 'pending'
        self.agent.pairing = {'expires_at': time.time()+30}
        self.agent.exchange()
        self.assertTrue(self.agent.paired())
        self.assertNotIn('fixture', json.dumps(self.agent.status()))

    def test_approval_then_registration_and_live_capability(self):
        before = self.config.read_bytes()
        self.agent.configure({'kind': 'hermes', 'api_key': 'fixture'})
        self.assertEqual(before, self.config.read_bytes())
        self.approve()
        data = self.config.read_bytes()
        self.assertTrue(data.startswith(b'# keep\r\nmodel: demo\r\n'))
        servers = proactive.parse(data.decode(), 'hermes')['mcp_servers']
        self.assertEqual(servers['other'], {'command': 'example'})
        args = servers['vespera']['args']
        self.assertIn(str(self.store.directory), args)
        self.assertEqual(args[-2], '--mcp-binding')
        self.assertTrue(self.agent.mcp_allowed(args[-1]))
        self.assertFalse(self.agent.mcp_allowed('another-binding'))
        self.assertFalse(self.agent.capabilities()['proactive'])
        self.agent.mcp_seen = time.time()
        self.assertTrue(self.agent.capabilities()['proactive'])
        self.agent.configure({'proactive': False})
        self.assertFalse(self.agent.mcp_allowed(args[-1]))
        self.agent.configure({'proactive': True})
        self.assertEqual(self.config.read_bytes(), data)
        self.agent.disconnect()
        self.assertFalse(self.agent.mcp_allowed(args[-1]))

    def test_openclaw_keeps_native_tools_and_existing_servers(self):
        path = self.home/'openclaw.json'
        cfg = {'gateway': {'auth': {'token': 'fixture'}}, 'mcp': {'servers': {'other': {}}}}
        path.write_text(json.dumps(cfg))
        self.approve(kind='openclaw')
        self.assertEqual(self.agent.settings()['tools'], 'openai')
        result = json.loads(path.read_text())
        self.assertIn('--mcp-binding', result['mcp']['servers'].pop('vespera')['args'])
        self.assertEqual(result, cfg)
        self.agent.mcp_seen = time.time()
        self.assertTrue(self.agent.capabilities()['proactive'])

    def test_no_ambient_access_for_shared_gateway(self):
        path = self.home/'openclaw.json'
        path.write_text(json.dumps({'gateway': {'auth': {'token': 'fixture'}}, 'agents': {'list': [{}, {}]}}))
        self.approve(kind='openclaw')
        self.assertNotIn('mcp', json.loads(path.read_text()))

    def test_disabled_and_session_do_not_install(self):
        with patch.object(proactive, 'register') as register:
            self.approve(proactive=False)
            self.agent.configure({'tools': 'off', 'proactive': True})
            self.assertFalse(self.agent.mcp_allowed())
            self.agent.disconnect()
            self.store.vault = MemoryVault()
            self.approve(tools='relay')
            register.assert_not_called()

    def test_ambiguous_profile_wrong_key_and_port(self):
        before = self.config.read_bytes()
        other = self.home/'profiles'/'second'
        other.mkdir(parents=True)
        (other/'.env').write_text('API_SERVER_KEY=fixture\n')
        self.approve()
        self.assertEqual(self.agent.status()['mcp_setup'], proactive.MANUAL)
        self.assertEqual(before, self.config.read_bytes())
        (other/'.env').write_text('API_SERVER_KEY=other\n')
        self.agent.configure({'url': 'http://localhost:4321/v1', 'api_key': 'fixture'})
        self.assertEqual(before, self.config.read_bytes())
        (other/'.env').write_text('API_SERVER_KEY=fixture\nAPI_SERVER_PORT=4321\n')
        (other/'config.yaml').write_text('mcp_servers: {}\n')
        self.agent.configure({'api_key': 'fixture'})
        self.assertIn('vespera:', (other/'config.yaml').read_text())
        self.assertEqual(before, self.config.read_bytes())

    def test_conflict_malformed_duplicate_and_write_failure(self):
        for raw in ('mcp_servers:\n  vespera: {command: mine}\n', 'model: [', 'model: a\nmodel: b\n', 'model: demo\n'):
            with self.subTest(raw=raw):
                self.config.write_text(raw)
                with patch.object(proactive.os, 'replace', side_effect=PermissionError('fixture')) as replace:
                    # Let the connector persist its own settings.
                    with patch.object(self.store, 'save'):
                        self.approve()
                        if raw == 'model: demo\n':
                            replace.assert_called_once()
                        self.agent.disconnect()
                self.assertEqual(self.config.read_text(), raw)
                self.assertFalse(any(self.home.glob('*.lock')))
