"""BYOA connector behavior against fixture Vespera and fixture local agents. No real account or agent is used."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest

SDK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SDK))  # Works from the project root and from sdk/.

import httpx  # noqa: E402
from vespera_connector.agent import AgentRuntime, Turn, session_key, validate_settings, to_mcp_tools  # noqa: E402
from vespera_connector.config import MemoryVault, Store  # noqa: E402
from vespera_connector import mcp  # noqa: E402

TOOLS = [{'type': 'function', 'function': {'name': 'set_expression', 'description': 'Change expression',
                                           'parameters': {'type': 'object', 'properties': {'value': {'type': 'string'}}}}}]


def wait_for(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.02)
    return False


def start(handler):
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    server.daemon_threads = True
    server.handle_error = lambda *args: None  # Clients that disconnect (cancellation, teardown) are expected.
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class FakeVespera:
    """Implements the connector side of docs/byoa.md."""

    def __init__(self):
        self.requests, self.events, self.tool_calls, self.pairs, self.polls = queue.Queue(), [], [], [], []
        self.cancelled, self.claimed, self.revoked = set(), False, False
        self.poll_failures = 0
        self.token = 'fixture-agent-token'
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass

            def reply(self, status, value):
                data = json.dumps(value).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers(); self.wfile.write(data)

            def authorized(self):
                if fake.revoked or self.headers.get('Authorization') != 'Bearer ' + fake.token:
                    self.reply(401, {'detail': 'revoked'}); return False
                return True

            def do_GET(self):
                self.path, _, query = self.path.partition('?')
                if query != 'auto_login=0':
                    self.reply(403, {'detail': 'Loopback connector must opt out of preview login.'})
                    return
                if not self.authorized(): return
                if self.path.startswith('/api/byoa/requests/'):
                    self.reply(200, {'cancelled': self.path.rsplit('/', 1)[1] in fake.cancelled})
                elif self.path == '/api/byoa/tools':
                    self.reply(200, {'tools': TOOLS})
                else:
                    self.reply(404, {})

            def do_POST(self):
                self.path, _, query = self.path.partition('?')
                if query != 'auto_login=0':
                    self.reply(403, {'detail': 'Loopback connector must opt out of preview login.'})
                    return
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
                if self.path == '/api/byoa/pair':
                    fake.pairs.append(body)
                    return self.reply(200, {'code': 'ABCD2345', 'secret': 'fixture-pair-secret', 'expires_at': time.time() + 600})
                if self.path == '/api/byoa/exchange':
                    assert body == {'secret': 'fixture-pair-secret'}
                    return self.reply(200, {'token': fake.token, 'character_id': 'char-1'} if fake.claimed else {'pending': True})
                if not self.authorized(): return
                if self.path == '/api/byoa/poll':
                    fake.polls.append(body['capabilities'])
                    if fake.poll_failures:
                        fake.poll_failures -= 1
                        return self.reply(503, {})
                    try:
                        return self.reply(200, {'request': fake.requests.get(timeout=.05)})
                    except queue.Empty:
                        return self.reply(200, {'request': None})
                if self.path == '/api/byoa/events':
                    fake.events.append(body)
                    return self.reply(200, {'ok': True, 'cancelled': body['id'] in fake.cancelled})
                if self.path == '/api/byoa/tools':
                    fake.tool_calls.append(body)
                    return self.reply(200, {'result': {'ok': True, 'applied': body['arguments']}})
                self.reply(404, {})

        self.server = start(Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}/'

    def events_for(self, request_id):
        return [e for e in self.events if e['id'] == request_id]

    def close(self):
        self.server.shutdown(); self.server.server_close()


class FakeAgent:
    """An OpenAI-compatible local agent: tool calls, Hermes progress frames, slow streams and failures."""

    def __init__(self, mode='normal'):
        self.mode, self.calls, self.disconnected = mode, [], threading.Event()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *args): pass

            def do_GET(self):
                data = b'{"data":[{"id":"fixture-agent"}]}'
                self.send_response(200); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)

            def frame(self, value, event=None):
                text = (f'event: {event}\n' if event else '') + 'data: ' + (value if isinstance(value, str) else json.dumps(value)) + '\n\n'
                self.wfile.write(text.encode()); self.wfile.flush()

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))))
                fake.calls.append({'body': body, 'headers': dict(self.headers)})
                if fake.mode == 'fail':
                    self.send_response(500); self.send_header('Content-Length', '2'); self.end_headers(); self.wfile.write(b'{}'); return
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream'); self.send_header('Connection', 'close'); self.end_headers()
                delta = lambda d, finish=None: {'choices': [{'index': 0, 'delta': d, 'finish_reason': finish}]}
                try:
                    if fake.mode == 'slow':
                        for _ in range(400):
                            self.frame(delta({'content': '.'})); time.sleep(.05)
                        return
                    if fake.mode == 'hermes':
                        self.frame({'tool': 'web_search', 'status': 'running', 'toolCallId': 't1', 'label': 'private query'}, 'hermes.tool.progress')
                    has_result = any(m.get('role') == 'tool' for m in body['messages'])
                    if body.get('tools') and not has_result:
                        self.frame(delta({'content': 'Let me smile. '}))
                        self.frame(delta({'tool_calls': [{'index': 0, 'id': 'call_1', 'type': 'function', 'function': {'name': 'set_expression', 'arguments': '{"val'}}]}))
                        self.frame(delta({'tool_calls': [{'index': 0, 'function': {'arguments': 'ue": "smile"}'}}]}, 'tool_calls'))
                    else:
                        for word in ['Hello', ' there', '!']:
                            self.frame(delta({'content': word}))
                        self.frame(delta({}, 'stop'))
                    self.frame('[DONE]')
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    fake.disconnected.set()

        self.server = start(Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}/v1'

    def close(self):
        self.server.shutdown(); self.server.server_close()


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.vespera = FakeVespera()
        self.agents = []
        self.store = Store(self.directory.name, MemoryVault())
        self.store.configure({'vespera_url': self.vespera.url})
        self.runtime = AgentRuntime(self.store)

    def tearDown(self):
        self.runtime.close()
        for agent in self.agents: agent.close()
        self.vespera.close()
        self.directory.cleanup()

    def agent(self, mode='normal'):
        agent = FakeAgent(mode); self.agents.append(agent); return agent

    def pair(self, **settings):
        self.runtime.configure(settings)
        pairing = self.runtime.pair()
        self.assertEqual(pairing['code'], 'ABCD2345')
        self.assertNotIn('secret', pairing)
        self.vespera.claimed = True
        threading.Thread(target=self.runtime.worker, daemon=True).start()
        self.assertTrue(wait_for(self.runtime.paired), 'exchange did not complete')

    def finished(self, request_id):
        return lambda: any(e['type'] in ('done', 'error') for e in self.vespera.events_for(request_id))

    def test_pair_stream_and_openai_tool_calls(self):
        agent = self.agent()
        self.pair(kind='openclaw', url=agent.url, api_key='fixture-gateway-token')
        self.assertEqual(self.vespera.pairs[0]['kind'], 'openclaw')
        self.assertTrue(self.vespera.pairs[0]['capabilities']['tools'])
        self.assertNotIn('fixture-gateway-token', json.dumps(self.vespera.pairs))
        self.vespera.requests.put({'id': 'r1', 'session': 's-1', 'messages': [{'role': 'user', 'content': 'hi'}], 'tools': TOOLS})
        self.assertTrue(wait_for(self.finished('r1')))
        events = self.vespera.events_for('r1')
        self.assertEqual([e['seq'] for e in events], list(range(len(events))))
        self.assertIn(('activity', 'Using set_expression'), [(e['type'], e['text']) for e in events])
        self.assertEqual(events[-1]['type'], 'done')
        self.assertEqual(events[-1]['text'], '')
        self.assertEqual(''.join(e['text'] for e in events if e['type'] == 'token'), 'Let me smile. Hello there!')
        call = self.vespera.tool_calls[0]
        self.assertEqual((call['name'], call['arguments'], call['call_id'], call['session']), ('set_expression', {'value': 'smile'}, 'r1:call_1', 's-1'))
        first, second = agent.calls
        self.assertEqual(first['headers']['Authorization'], 'Bearer fixture-gateway-token')
        self.assertEqual(first['body']['model'], 'openclaw')
        self.assertEqual(first['body']['user'], session_key('char-1', 's-1'))
        self.assertEqual(second['body']['messages'][-1]['role'], 'tool')
        self.assertIn('"applied"', second['body']['messages'][-1]['content'])
        self.assertNotIn('fixture', Path(self.directory.name).joinpath('config.json').read_text() if Path(self.directory.name, 'config.json').exists() else '')

    def test_hermes_reports_only_real_capabilities(self):
        agent = self.agent('hermes')
        self.runtime.configure({'kind': 'hermes', 'url': agent.url, 'tools': 'mcp'})
        caps = self.runtime.capabilities()
        self.assertFalse(caps['tools']); self.assertFalse(caps['proactive']); self.assertFalse(caps['sessions'])
        with self.assertRaises(ValueError):
            self.runtime.configure({'tools': 'openai'})  # Hermes ignores client-supplied tools.
        self.runtime.configure({'api_key': 'fixture-hermes-key'})
        self.assertTrue(self.runtime.capabilities()['sessions'])
        self.pair()
        self.runtime.mcp_seen = time.time()
        self.assertTrue(self.runtime.capabilities()['tools'])
        self.vespera.requests.put({'id': 'r2', 'session': 'chat-9', 'messages': [{'role': 'user', 'content': 'hi'}], 'tools': TOOLS})
        self.assertTrue(wait_for(self.finished('r2')))
        call = agent.calls[0]
        self.assertNotIn('tools', call['body'])
        self.assertEqual(call['headers']['X-Hermes-Session-Id'], session_key('char-1', 'chat-9'))
        events = self.vespera.events_for('r2')
        self.assertEqual(events[0], {'id': 'r2', 'seq': 0, 'type': 'activity', 'text': 'Using web_search'})
        self.assertNotIn('private query', json.dumps(events))
        self.assertTrue(self.vespera.polls[-1]['tools'])
        self.runtime.mcp_seen = 0
        self.assertFalse(self.runtime.capabilities()['tools'])

    def test_cancellation_disconnects_the_agent_without_done(self):
        agent = self.agent('slow')
        self.pair(kind='custom', url=agent.url)
        self.vespera.requests.put({'id': 'r3', 'session': None, 'messages': [{'role': 'user', 'content': 'go'}], 'tools': []})
        self.assertTrue(wait_for(lambda: any(e['type'] == 'token' for e in self.vespera.events_for('r3'))))
        self.vespera.cancelled.add('r3')
        self.assertTrue(agent.disconnected.wait(10), 'agent stream was not closed')
        self.assertTrue(wait_for(lambda: not self.runtime.turns))
        self.assertFalse(any(e['type'] in ('done', 'error') for e in self.vespera.events_for('r3')))

    def test_agent_failure_is_reported_never_retried_or_replaced(self):
        agent = self.agent('fail')
        self.pair(kind='custom', url=agent.url, model='my-agent')
        self.vespera.requests.put({'id': 'r4', 'messages': [{'role': 'user', 'content': 'x'}]})
        self.assertTrue(wait_for(self.finished('r4')))
        time.sleep(.3)
        self.assertEqual(len(agent.calls), 1)
        self.assertEqual([e['type'] for e in self.vespera.events_for('r4')], ['error'])
        self.assertIn('HTTP 500', self.vespera.events_for('r4')[0]['text'])

    def test_reconnects_after_outage_and_detects_revocation(self):
        agent = self.agent()
        self.vespera.poll_failures = 2
        self.pair(kind='custom', url=agent.url)
        self.assertTrue(wait_for(lambda: self.runtime.state == 'reconnecting'))
        self.vespera.requests.put({'id': 'r5', 'messages': [{'role': 'user', 'content': 'x'}]})
        self.assertTrue(wait_for(self.finished('r5'), 15))
        self.assertTrue(wait_for(lambda: self.runtime.state == 'online'))
        self.vespera.revoked = True
        self.assertTrue(wait_for(lambda: self.runtime.state == 'revoked', 15))
        self.assertFalse(self.runtime.paired())
        self.assertNotIn('character_id', self.runtime.settings())
        self.runtime.disconnect()
        self.assertFalse(self.runtime.paired())
        self.assertEqual(self.store.credential('agent-token'), '')

    def test_long_replies_and_tool_ids_fit_vespera_limits(self):
        runtime = AgentRuntime(self.store)
        self.addCleanup(runtime.close)
        posted = []
        runtime.vespera = lambda method, path, **kw: posted.append(kw['json']) or {'ok': True, 'cancelled': False}
        turn = Turn(runtime, {'id': 'r' * 128, 'messages': []})
        turn.token('x' * 20000); turn.flush()
        self.assertTrue(all(len(e['text']) <= 32768 for e in posted))
        self.assertEqual(''.join(e['text'] for e in posted), 'x' * 20000)
        self.assertEqual([e['seq'] for e in posted], list(range(len(posted))))
        self.assertLessEqual(len(turn.call_id('c' * 300)), 200)
        self.assertNotEqual(turn.call_id('a' * 300), turn.call_id('b' * 300))

    def test_changing_endpoints_drops_old_credentials(self):
        self.runtime.configure({'kind': 'hermes', 'api_key': 'fixture-only'})
        self.runtime.configure({'kind': 'openclaw'})
        self.assertFalse(self.runtime.status()['has_key'])

    def test_settings_are_loopback_and_bounded(self):
        for url in ['http://192.168.1.2:8642/v1', 'http://example.com/v1', 'http://127.0.0.1:8642/v1?x=1']:
            with self.assertRaises(ValueError):
                validate_settings({'kind': 'custom', 'url': url})
        with self.assertRaises(ValueError):
            validate_settings({'kind': 'nope'})
        self.assertEqual(validate_settings({'kind': 'openclaw'})['url'], 'http://127.0.0.1:18789/v1')
        self.assertNotEqual(session_key('a', 's'), session_key('b', 's'))

    def test_mcp_bridge_lists_and_calls_tools(self):
        calls = []

        def control(path, body=None):
            calls.append((path, body))
            if path == 'agent/tools':
                return {'tools': to_mcp_tools(TOOLS)}
            if path == 'agent/tool':
                return {'result': {'ok': True}}
            return {'ok': True}

        lines = [{'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-03-26'}},
                 {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                 {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
                 {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'set_expression', 'arguments': {'value': 'smile'}}},
                 {'jsonrpc': '2.0', 'id': 4, 'method': 'resources/list'}]
        output = io.StringIO()
        mcp.serve(control, io.StringIO('\n'.join(map(json.dumps, lines)) + '\n'), output)
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([r['id'] for r in replies], [1, 2, 3, 4])
        self.assertEqual(replies[0]['result']['protocolVersion'], '2025-03-26')
        self.assertEqual(replies[1]['result']['tools'][0]['inputSchema']['properties']['value']['type'], 'string')
        self.assertFalse(replies[2]['result']['isError'])
        self.assertEqual(replies[3]['error']['code'], -32601)
        self.assertIn(('agent/tool', {'name': 'set_expression', 'arguments': {'value': 'smile'}}), calls)


class AgentProcessTests(unittest.TestCase):
    def test_one_runtime_serves_cli_ui_and_mcp(self):
        vespera = FakeVespera()
        with tempfile.TemporaryDirectory() as directory:
            env = {**os.environ, 'PYTHONPATH': str(SDK) + os.pathsep + os.environ.get('PYTHONPATH', '')}
            source = "from vespera_connector.config import Store,MemoryVault; from vespera_connector.runtime import serve; import sys; serve(Store(sys.argv[1],MemoryVault()))"
            process = subprocess.Popen([sys.executable, '-c', source, directory], env=env, cwd=directory,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                path = Path(directory, 'runtime.json')
                self.assertTrue(wait_for(lambda: path.exists() or process.poll() is not None, 20) and path.exists(), 'runtime did not start')
                endpoint = json.loads(path.read_text())
                auth = {'Authorization': 'Bearer ' + endpoint['token']}
                with httpx.Client(base_url=f"http://127.0.0.1:{endpoint['port']}", headers=auth, timeout=15, trust_env=False) as client:
                    self.assertEqual(client.post('/api/configure', json={'vespera_url': vespera.url}).status_code, 200)
                    response = client.post('/api/agent/configure', json={'kind': 'custom', 'url': vespera.url + 'v1', 'api_key': 'fixture-local-agent-key'})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertTrue(response.json()['has_key'])
                    self.assertEqual(client.post('/api/agent/configure', json={'url': 'http://10.0.0.2/v1'}).status_code, 400)
                    self.assertFalse(client.post('/api/agent/check', json={}).json()['ok'])
                    self.assertEqual({a['kind'] for a in client.post('/api/agent/discover', json={}).json()['agents']}, {'hermes', 'openclaw'})
                    self.assertEqual(client.post('/api/agent/pair', json={}).json()['code'], 'ABCD2345')
                    vespera.claimed = True
                    self.assertTrue(wait_for(lambda: client.get('/api/agent/status').json()['paired']))
                    status = client.get('/api/status').json()
                    self.assertEqual(status['agent']['character_id'], 'char-1')
                    self.assertNotIn('fixture-', json.dumps(status))
                    mcp_process = subprocess.run([sys.executable, '-m', 'vespera_connector', 'mcp', '--config-dir', directory], env=env, cwd=directory,
                                                 input='\n'.join(json.dumps(m) for m in [
                                                     {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}},
                                                     {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
                                                     {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'set_expression', 'arguments': {'value': 'wink'}}}]) + '\n',
                                                 capture_output=True, text=True, timeout=60)
                    replies = [json.loads(line) for line in mcp_process.stdout.splitlines()]
                    self.assertEqual(replies[1]['result']['tools'][0]['name'], 'set_expression', mcp_process.stderr)
                    self.assertEqual(json.loads(replies[2]['result']['content'][0]['text'])['applied'], {'value': 'wink'})
                    self.assertTrue(vespera.tool_calls[0]['call_id'].startswith('mcp:'))
                    self.assertTrue(client.get('/api/agent/status').json()['capabilities']['tools'])  # custom defaults to OpenAI tool calls
                    self.assertEqual(client.post('/api/agent/disconnect', json={}).status_code, 200)
                    self.assertFalse(client.get('/api/agent/status').json()['paired'])
                    self.assertEqual(client.post('/api/shutdown', json={}).json(), {'ok': True})
                process.wait(timeout=15)
                self.assertEqual(process.returncode, 0, process.stderr.read().decode())
            finally:
                if process.poll() is None: process.terminate(); process.wait(timeout=5)
                process.stdout.close(); process.stderr.close()
                vespera.close()


if __name__ == '__main__':
    unittest.main()
