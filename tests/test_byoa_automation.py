"""Exercise the machine CLI with a real agent runtime and isolated HTTP endpoints."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_byoa_connector import FakeAgent, FakeVespera
from vespera_connector import automation, cli
from vespera_connector.agent import AgentRuntime
from vespera_connector.config import MemoryVault, Store


class AutomationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.site, self.endpoint = FakeVespera(), FakeAgent()
        self.addCleanup(self.site.close)
        self.addCleanup(self.endpoint.close)
        self.store = Store(folder.name, MemoryVault())
        self.store.configure({'vespera_url': self.site.url})
        self.runtime = AgentRuntime(self.store)
        self.addCleanup(self.runtime.close)
        self.host = dict(vespera_url=self.site.url, paired=False, session_only=False,
                         autostart_enabled=False, autostart_available=True)
        self.setup = ['--kind', 'custom', '--agent-url', self.endpoint.url]
        self.running = True

    def control(self, store, path, body=None):
        if not self.running:
            raise FileNotFoundError
        if path == 'status':
            return self.host
        if path == 'autostart':
            self.host['autostart_enabled'] = body['enabled']
            return {}
        if path == 'agent/configure':
            return self.runtime.configure(body)
        return {'agent/status': self.runtime.status, 'agent/check': self.runtime.check,
                'agent/pair': self.runtime.pair}[path]()

    def invoke(self, *args, success=True):
        out = io.StringIO()
        with patch.object(sys, 'argv', ['connector', 'agent', *args, '--profile', 'work', '--json']), \
                patch.object(automation, 'Store', return_value=self.store), \
                patch.object(cli, 'control', side_effect=self.control), contextlib.redirect_stdout(out):
            if success:
                cli.main()
            else:
                with self.assertRaises(SystemExit) as failure:
                    cli.main()
                self.assertEqual(failure.exception.code, 1)
        for secret in ('fixture-pair-secret', self.site.token, 'private-agent-key'):
            self.assertNotIn(secret, out.getvalue())
        return json.loads(out.getvalue())

    def test_approval_is_explicit_idempotent_and_private(self):
        with patch.dict(os.environ, TEST_AGENT_KEY='private-agent-key'):
            result = self.invoke(*self.setup, '--key-env', 'TEST_AGENT_KEY')
        self.assertFalse(result['paired'])
        self.assertEqual(result['approval_url'], self.site.url.rstrip('/') + '/#connect-agent/ABCD2345')
        self.assertEqual(self.invoke(*self.setup)['approval_url'], result['approval_url'])
        self.assertEqual(self.invoke('status')['state'], 'awaiting_claim')
        self.assertEqual(self.invoke('--kind', 'hermes', success=False)['state'], 'profile_in_use')
        self.site.claimed = True
        self.runtime.exchange()
        self.assertTrue(self.invoke(*self.setup)['paired'])
        self.assertNotIn('approval_url', self.invoke('status'))
        self.assertEqual(len(self.site.pairs), 1)
        self.assertFalse(self.endpoint.calls)

    def test_diagnostics_and_conservative_repair(self):
        self.invoke(*self.setup)
        self.running = False
        with patch.object(cli, 'ensure_running', side_effect=lambda _: setattr(self, 'running', True)) as start:
            self.assertEqual(self.invoke('doctor', success=False)['state'], 'stopped')
            start.assert_not_called()
            self.assertTrue(self.invoke('doctor', '--fix')['autostart'])
            start.assert_called_once()
        self.assertEqual(len(self.site.pairs), 1)

    def test_ambiguous_or_missing_credentials_never_pair(self):
        with patch.object(automation, 'discover', return_value=[
                dict(kind='hermes', endpoint='ready'), dict(kind='openclaw', endpoint='needs_key')]):
            self.assertEqual(self.invoke(success=False)['state'], 'choose_agent')
        self.assertEqual(self.invoke(*self.setup, '--key-env', 'MISSING_TEST_KEY_789', success=False)['state'], 'missing_key')
        self.assertFalse(self.site.pairs)

    def test_slow_start_waits_for_readiness_and_stops_on_exit(self):
        with patch.object(cli, 'control', side_effect=[FileNotFoundError()] * 45 + [{}]), \
                patch.object(cli.subprocess, 'Popen') as launch, patch.object(cli.time, 'sleep'):
            launch.return_value.poll.return_value = None
            cli.ensure_running(self.store)
            launch.assert_called_once()
        with patch.object(cli, 'control', side_effect=FileNotFoundError), \
                patch.object(cli.subprocess, 'Popen') as launch, patch.object(cli.time, 'sleep') as pause:
            launch.return_value.poll.return_value = 1
            with self.assertRaises(ValueError):
                cli.ensure_running(self.store)
            pause.assert_not_called()

    def test_link_validation(self):
        self.assertEqual(automation.link('https://example.org/beta/', 'ABCD2345'),
                         'https://example.org/beta/#connect-agent/ABCD2345')
        for bad in ('ABCD/234', 'ABCD1234', 'ABCD2345?auto=true'):
            with self.assertRaises(ValueError):
                automation.link('https://example.org/', bad)
