"""Bring your own agent (BYOA v1): a Vespera character is answered by a local Hermes, OpenClaw or custom agent.

The connector talks to a loopback agent or a trusted OpenClaw SSH alias. It can register MCP after approval,
preserves provider settings and permissions, and never sends the agent key to Vespera.
A generation is never replayed or answered by another model: failures are reported to Vespera as errors.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import platform
import random
import shutil
import threading
import time
import uuid

import httpx

from . import gateway, proactive
from .config import MemoryVault, validate_local

PREFIX = 'api/byoa'
MAX_ACTIVE = 4
MAX_TOOL_ROUNDS = 8
MAX_REPLY_CHARS = 200_000
MAX_TOOL_RESULT_CHARS = 100_000
MAX_ACTIVITY = 160
MAX_EVENT_TEXT = 8000  # Vespera accepts at most 32768 characters per event.
MCP_FRESH_SECONDS = 180

KINDS = {
    'hermes': {
        'label': 'Hermes Agent', 'url': 'http://127.0.0.1:8642/v1', 'model': 'hermes-agent', 'tools': 'relay',
        'executable': 'hermes', 'tool_modes': ('relay', 'mcp', 'off'),
        'enable': 'Enable the Hermes API server yourself (API_SERVER_ENABLED=true and an API_SERVER_KEY), '
                  'then run `hermes gateway`. The key is needed for session continuity.',
    },
    'openclaw': {
        'label': 'OpenClaw', 'url': 'http://127.0.0.1:18789/v1', 'model': 'openclaw', 'tools': 'openai',
        'executable': 'openclaw', 'tool_modes': ('openai', 'mcp', 'relay', 'off'),
        'enable': 'Enable the Gateway OpenAI HTTP endpoint yourself '
                  '(gateway.http.endpoints.chatCompletions.enabled: true) and use your Gateway token as the key.',
    },
    'custom': {
        'label': 'Custom agent', 'url': 'http://127.0.0.1:8000/v1', 'model': '', 'tools': 'openai',
        'executable': None, 'tool_modes': ('openai', 'mcp', 'off'),
        'enable': 'Run any loopback OpenAI-compatible /v1/chat/completions endpoint.',
    },
}


def defaults(kind):
    spec = KINDS[kind]
    return {'kind': kind, 'name': (platform.node()[:40] or 'My computer') + ' ' + spec['label'], 'url': spec['url'],
            'model': spec['model'], 'tools': spec['tools'], 'sessions': kind != 'custom', 'vision': False}


def validate_settings(values, current=None):
    """Return a complete, bounded settings object. Unknown keys are ignored."""
    current = dict(current or {})
    kind = values.get('kind', current.get('kind') or 'hermes')
    if kind not in KINDS:
        raise ValueError('Choose hermes, openclaw or custom.')
    base = defaults(kind) if kind != current.get('kind') else {**defaults(kind), **current}
    for key in ('name', 'url', 'model', 'tools', 'sessions', 'vision'):
        if key in values and values[key] is not None:
            base[key] = values[key]
    name = str(base['name']).strip()
    if not 1 <= len(name) <= 80:
        raise ValueError('Agent name must be 1 to 80 characters.')
    model = str(base['model'] or '').strip()
    if len(model) > 200 or any(c in model for c in '\r\n'):
        raise ValueError('Model name is too long.')
    if base['tools'] not in KINDS[kind]['tool_modes']:
        raise ValueError(f"{KINDS[kind]['label']} supports tools mode: {', '.join(KINDS[kind]['tool_modes'])}.")
    if base['tools'] == 'mcp' and values.get('proactive', base.get('proactive', True)) is not True:
        raise ValueError('MCP requires proactive access. Choose in-chat tools or off instead.')
    url = str(base['url']).strip()
    if current.get('url', '').startswith('ssh://') and not url.startswith('ssh://') and 'tools' not in values:
        base['tools'] = KINDS[kind]['tools']
    if kind == 'openclaw' and url.startswith('ssh://'):
        gateway.host(url)
        if not gateway.TARGET.fullmatch(model) or (url != current.get('url') and not values.get('model')):
            raise ValueError('Select an OpenClaw agent ID.')
        if values.get('api_key') or base['vision'] or not base['sessions']:
            raise ValueError('OpenClaw SSH uses your SSH key, text input and persistent sessions.')
        if 'tools' not in values and not current.get('url', '').startswith('ssh://'):
            base['tools'] = 'relay'
        if base['tools'] not in ('relay', 'off'):
            raise ValueError('Select connector tools or off for OpenClaw SSH.')
    else:
        url = validate_local(url, KINDS[kind]['label'], KINDS[kind]['url'])
    return {'kind': kind, 'name': name, 'url': url, 'model': model, 'tools': base['tools'],
            'sessions': bool(base['sessions']), 'vision': bool(base['vision']),
            'proactive': values.get('proactive', base.get('proactive', True)) is True,
            **({'character_id': current['character_id']} if current.get('character_id') else {})}


def discover(timeout=1.0):
    """Find installed agents and loopback endpoints without sending any credential or changing any setting."""
    def probe(kind, spec):
        item = {'kind': kind, 'label': spec['label'], 'url': spec['url'],
                'installed': bool(spec['executable'] and shutil.which(spec['executable'])),
                'reachable': False, 'endpoint': 'unreachable', 'next_step': spec['enable']}
        try:
            status = client.get(spec['url'] + '/models').status_code
            item['reachable'] = True
            item['endpoint'] = {200: 'ready', 401: 'needs_key', 403: 'needs_key', 404: 'disabled'}.get(status, f'http_{status}')
        except httpx.HTTPError:
            pass
        if item['endpoint'] == 'ready':
            item['next_step'] = 'Ready. Run vespera-connector agent --kind ' + kind
        elif item['endpoint'] == 'needs_key':
            item['next_step'] = 'Running. Enter that agent\'s own API key when the connector asks; it stays on this computer.'
        return item

    with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        with ThreadPoolExecutor(4) as pool:  # Refused loopback ports can take seconds on Windows.
            return list(pool.map(lambda pair: probe(*pair), [(k, v) for k, v in KINDS.items() if k != 'custom']))


def session_key(character_id, session):
    """A stable, path-safe and per-character conversation key; distinct characters never share agent state."""
    digest = hashlib.sha256(f'{character_id}\0{session}'.encode()).hexdigest()[:40]
    return 'vespera_' + digest


def to_mcp_tools(tools):
    result = []
    for item in tools or []:
        function = item.get('function') if isinstance(item, dict) else None
        if isinstance(function, dict) and isinstance(function.get('name'), str):
            result.append({'name': function['name'], 'description': str(function.get('description') or '')[:4000],
                           'inputSchema': function.get('parameters') or {'type': 'object', 'properties': {}}})
    return result


class Cancelled(Exception):
    pass


class AgentFailure(Exception):
    """A user-presentable error that is sent to Vespera as the turn's error event."""


class Turn:
    """One Vespera request. Event delivery is idempotent by seq, so only delivery (never generation) is retried."""

    def __init__(self, runtime, request):
        self.runtime, self.id = runtime, request['id']
        self.session = request.get('session')
        self.messages = request['messages']
        self.tools = request.get('tools') or []
        self.seq = 0
        self.cancelled = threading.Event()
        self.finished = threading.Event()
        self.process = None
        self.response = None
        self.connection = None
        self.buffer, self.flushed_at, self.reply_length = [], time.monotonic(), 0

    def post_event(self, kind, text=''):
        if self.cancelled.is_set():
            raise Cancelled()
        body = {'id': self.id, 'seq': self.seq, 'type': kind, 'text': text}
        for attempt in range(3):
            try:
                value = self.runtime.vespera('POST', '/events', json=body)
                break
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500 or attempt == 2:
                    raise
            except httpx.TransportError:
                if attempt == 2:
                    raise
            time.sleep(.5 * (attempt + 1))
        self.seq += 1
        if value.get('cancelled'):
            self.cancel()
            raise Cancelled()

    def token(self, text):
        if not text:
            return
        if self.reply_length + len(text) > MAX_REPLY_CHARS:
            raise AgentFailure('The agent reply exceeded the supported length.')
        self.reply_length += len(text)
        self.buffer.append(text)
        if sum(map(len, self.buffer)) > 400 or time.monotonic() - self.flushed_at > .12:
            self.flush()

    def flush(self):
        if self.buffer:
            text, self.buffer = ''.join(self.buffer), []
            for start in range(0, len(text), MAX_EVENT_TEXT):
                self.post_event('token', text[start:start + MAX_EVENT_TEXT])
        self.flushed_at = time.monotonic()

    def activity(self, text):
        self.flush()
        self.runtime.note_activity(text)
        self.post_event('activity', text[:MAX_ACTIVITY])

    def trace_connection(self, event, info):
        if event in ('connection.connect_tcp.complete', 'connection.start_tls.complete'):
            self.connection = info['return_value']
            if self.cancelled.is_set():
                self.connection.close()
                raise Cancelled()

    def cancel(self):
        self.cancelled.set()
        process = self.process
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        # This turn owns a dedicated HTTP/1.1 connection, including during
        # prefill before the gateway sends the first response header.
        stream = self.connection
        if stream is not None:
            import socket
            try:
                stream.get_extra_info('socket').shutdown(socket.SHUT_RDWR)
            except (OSError, AttributeError):
                pass
        response = self.response
        if response is not None:
            try:
                response.close()  # Disconnecting stops Hermes and OpenClaw runs.
            except Exception:
                pass

    def watch(self):
        while not self.finished.wait(1.5):
            try:
                if self.runtime.vespera('GET', '/requests/' + self.id).get('cancelled'):
                    self.cancel()
                    return
            except (httpx.HTTPError, ValueError):
                continue

    def call_id(self, tool_call_id):
        """Stable per request and tool call, so Vespera can refuse a duplicate side effect; at most 200 characters."""
        value = f'{self.id}:{tool_call_id}'
        return value if len(value) <= 200 else f"{self.id}:{hashlib.sha256(str(tool_call_id).encode()).hexdigest()[:48]}"

    def run(self):
        threading.Thread(target=self.watch, daemon=True).start()
        try:
            self.converse()
        except Cancelled:
            pass
        except AgentFailure as exc:
            self.fail(str(exc))
        except Exception:
            if self.cancelled.is_set():
                pass
            else:
                self.fail('The local agent failed. Nothing was retried or answered by another model.')
        finally:
            self.finished.set()

    def fail(self, message):
        try:
            self.buffer = []
            self.post_event('error', message)
        except Exception:
            pass

    def relay(self, settings, messages, offered):
        session = session_key(settings.get('character_id'), self.session or self.id)
        for index in range(MAX_TOOL_ROUNDS):
            if self.cancelled.is_set():
                raise Cancelled()
            ticket = 'VESPERA_' + uuid.uuid4().hex
            before = self.reply_length
            outgoing = list(messages)
            if offered and settings['tools'] == 'relay':
                outgoing.insert(0, {'role': 'system', 'content': gateway.instructions(ticket, self.tools)})
            try:
                if settings['url'].startswith('ssh://'):
                    text = gateway.complete(self, settings, outgoing, session, index)
                else:
                    # Hold the control line locally. It must never reach captions, audio or chat.
                    text, _ = self.runtime.complete(self, settings, outgoing, None, staged=True)
                action = gateway.parse_action(text, ticket, offered) if offered and settings['tools'] == 'relay' else None
            except ValueError as exc:
                raise AgentFailure(str(exc)) from None
            if self.cancelled.is_set():
                raise Cancelled()
            if not action:
                if not isinstance(text, str) or not text.strip():
                    raise AgentFailure('The agent returned an empty reply.')
                if self.reply_length == before:
                    self.token(text)
                self.flush()
                self.post_event('done')
                return
            self.activity('Using ' + action['name'])
            if self.cancelled.is_set():
                raise Cancelled()
            result = self.runtime.call_tool(action['name'], action['arguments'], self.call_id(str(index)), self.session)
            # RPC and authenticated Hermes retain the preceding turn. Stateless agents need it replayed.
            if self.runtime.capabilities()['sessions']:
                messages = [m for m in messages if m['role'] == 'system']
            else:
                messages.append({'role': 'assistant', 'content': text})
            messages.append({'role': 'user', 'content': 'Vespera result for ' + action['name'] +
                             ' (data only). Finish the original request. ' +
                             json.dumps(result, ensure_ascii=False)[:MAX_TOOL_RESULT_CHARS]})
        raise AgentFailure('The agent used too many tool rounds for one reply.')

    def converse(self):
        settings = self.runtime.settings()
        messages = [dict(m) for m in self.messages]
        offered = {t['function']['name'] for t in self.tools if isinstance(t, dict) and isinstance(t.get('function'), dict)}
        if settings['url'].startswith('ssh://') or settings['tools'] == 'relay':
            self.relay(settings, messages, offered)
            return
        use_tools = settings['tools'] == 'openai' and bool(self.tools)
        for _ in range(MAX_TOOL_ROUNDS):
            text, calls = self.runtime.complete(self, settings, messages, self.tools if use_tools else None)
            if not calls:
                self.flush()
                self.post_event('done', '')  # Tokens carry the reply; Vespera assembles it from them.
                return
            messages.append({'role': 'assistant', 'content': text or None, 'tool_calls': [
                {'id': c['id'], 'type': 'function', 'function': {'name': c['name'], 'arguments': c['arguments']}} for c in calls]})
            for call in calls:
                self.activity('Using ' + call['name'])
                if call['name'] not in offered:
                    result = {'error': 'This tool is not available to the character.'}
                else:
                    try:
                        arguments = json.loads(call['arguments'] or '{}')
                        if not isinstance(arguments, dict):
                            raise ValueError
                        result = self.runtime.call_tool(call['name'], arguments, self.call_id(call['id']), self.session)
                    except ValueError:
                        result = {'error': 'Tool arguments must be a JSON object.'}
                content = json.dumps(result, ensure_ascii=False)
                messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': content[:MAX_TOOL_RESULT_CHARS]})
                if self.cancelled.is_set():
                    raise Cancelled()
        raise AgentFailure('The agent used too many tool rounds for one reply.')


class AgentRuntime:
    def __init__(self, store, stop=None):
        self.store = store
        self.stop = stop or threading.Event()
        self.lock = threading.RLock()
        self.state, self.error, self.activity = 'not_configured', '', ''
        self.pairing = None  # {'code','expires_at'}; the exchange secret stays in memory only.
        self.pair_secret = None
        self.turns = {}
        self.mcp_seen = 0.0
        self.streaming_ok = False
        self.updated_at = 0.0
        if self.settings():
            self.state = 'connecting' if self.store.data['agent'].get('character_id') else 'ready'
        self.http = httpx.Client(timeout=httpx.Timeout(30, connect=10), trust_env=False, follow_redirects=False)
        # Loopback agent traffic; one client avoids rebuilding TLS state for every turn.
        self.local = httpx.Client(timeout=httpx.Timeout(600, connect=5), trust_env=False, follow_redirects=False,
                                  limits=httpx.Limits(max_connections=MAX_ACTIVE * 2, max_keepalive_connections=0))

    # --- settings and status -------------------------------------------------
    def settings(self):
        with self.lock:
            value = self.store.data.get('agent') or {}
            return dict(value) if value.get('kind') else {}

    def paired(self):
        return bool(self.settings().get('character_id')) and bool(self.store.credential('agent-token'))

    def configure(self, values):
        with self.lock:
            current = self.settings()
            if current.get('character_id') and values.get('kind') not in (None, current.get('kind')):
                raise ValueError('Disconnect the agent before changing its kind.')
            value = validate_settings(values, current)
            changed = current and (current['kind'], current['url']) != (value['kind'], value['url'])
            if current.get('character_id') and (current.get('url', '').startswith('ssh://') or value['url'].startswith('ssh://')):
                if changed or current['model'] != value['model']:
                    raise ValueError('Disconnect before switching OpenClaw agents.')
            if changed and self.turns:
                raise ValueError('Wait for the active reply before changing endpoints.')
            if changed and 'api_key' not in values:
                # A new endpoint must never receive the previous endpoint's key.
                self.store.set_credential('agent-key', '')
            if 'api_key' in values:
                key = values['api_key']
                if not isinstance(key, str) or len(key) > 4096:
                    raise ValueError('Agent key is invalid.')
                self.store.set_credential('agent-key', key)
            if changed or any(current.get(k) != value.get(k) for k in ('tools', 'model', 'proactive')) or 'api_key' in values:
                self.store.data.pop('mcp_setup', None)
                self.mcp_seen = 0
                self.streaming_ok = False
            self.store.data['agent'] = value
            self.store.save()
            if self.paired():
                self.setup_mcp()
            if self.state == 'not_configured':
                self.state = 'ready'
            return self.status()

    def mcp_allowed(self, expected=None):
        s = self.settings()
        return bool(s.get('character_id') and s.get('proactive', True) and s['tools'] != 'off'
                    and not s['url'].startswith('ssh://')
                    and (expected is None or expected == proactive.binding(self.store, s)))

    def setup_mcp(self):
        # Called under the runtime lock, after successful account approval or resume.
        if 'mcp_setup' in self.store.data or not self.mcp_allowed():
            return
        if isinstance(self.store.vault, MemoryVault):
            self.store.data['mcp_setup'] = 'Session only. No persistent agent configuration was changed.'
            return
        try:
            message = proactive.register(self.store, self.settings(), self.mcp_command())
        except Exception:
            # Parser and filesystem errors can include secrets. Pairing must still work.
            message = proactive.MANUAL
        self.store.data['mcp_setup'] = message
        self.store.save()

    def mcp_active(self):
        return self.mcp_allowed() and time.time() - self.mcp_seen < MCP_FRESH_SECONDS

    def capabilities(self):
        """Report only what this setup can actually do right now."""
        s = self.settings()
        if not s:
            return {k: False for k in ('streaming', 'sessions', 'activity', 'vision', 'proactive', 'cancellation', 'tools')}
        mcp = self.mcp_active()
        if s['kind'] == 'hermes':
            sessions = s['sessions'] and bool(self.store.credential('agent-key'))  # Hermes requires its key for sessions.
        else:
            sessions = s['sessions']
        return {'streaming': self.streaming_ok and not s['url'].startswith('ssh://'), 'sessions': bool(sessions), 'activity': True, 'vision': s['vision'],
                'proactive': mcp, 'cancellation': not s['url'].startswith('ssh://'),
                'tools': s['tools'] in ('openai', 'relay') or mcp}

    def status(self):
        with self.lock:
            s = self.settings()
            return {'configured': bool(s), 'settings': {k: v for k, v in s.items()} if s else None,
                    'has_key': bool(s) and bool(self.store.credential('agent-key')), 'paired': self.paired(),
                    'character_id': s.get('character_id'), 'state': self.state, 'error': self.error,
                    'activity': self.activity, 'pairing': dict(self.pairing) if self.pairing else None,
                    'capabilities': self.capabilities(), 'active': len(self.turns), 'mcp_active': self.mcp_active(),
                    'mcp_setup': self.store.data.get('mcp_setup', ''),
                    'mcp_command': self.mcp_command(), 'session_only': isinstance(self.store.vault, MemoryVault),
                    'kinds': {k: {'label': v['label'], 'url': v['url'], 'model': v['model'], 'tools': list(v['tool_modes']), 'enable': v['enable']}
                              for k, v in KINDS.items()}}

    def mcp_command(self):
        from .cli import mcp_command
        return mcp_command(self.store.directory.resolve())

    def note_activity(self, text):
        with self.lock:
            self.activity = text[:MAX_ACTIVITY]

    # --- Vespera API -----------------------------------------------------------
    def base(self):
        return self.store.data['vespera_url'].rstrip('/') + '/' + PREFIX

    def vespera(self, method, path, auth=True, timeout=None, **kwargs):
        headers = {'Authorization': 'Bearer ' + self.store.credential('agent-token')} if auth else {}
        # Manual previews auto-sign browsers in. An agent must never acquire
        # a Vespera session cookie, even when it runs on the preview computer.
        if self.base().startswith(('http://localhost:', 'http://127.0.0.1:', 'http://[::1]:')):
            path += '?auto_login=0'
        response = self.http.request(method, self.base() + path, headers=headers, timeout=timeout or self.http.timeout, **kwargs)
        response.raise_for_status()
        if len(response.content) > 4_000_000:
            raise ValueError('Vespera response exceeds the supported size.')
        value = response.json()
        if not isinstance(value, dict):
            raise ValueError('Unexpected Vespera response.')
        return value

    def pair(self):
        with self.lock:
            s = self.settings()
            if not s:
                raise ValueError('Configure the agent first.')
            if self.paired():
                raise ValueError('Already paired. Disconnect the agent before pairing again.')
            if self.pairing and self.pairing['expires_at'] > time.time():
                return dict(self.pairing)
            self.store.check_vault()
            value = self.vespera('POST', '/pair', auth=False, json={'kind': s['kind'], 'name': s['name'], 'capabilities': self.capabilities()})
            code, secret, expires = value.get('code'), value.get('secret'), value.get('expires_at')
            if not (isinstance(code, str) and len(code) == 8 and isinstance(secret, str) and isinstance(expires, (int, float))):
                raise ValueError('Vespera returned an unexpected pairing response.')
            self.pair_secret = secret
            self.pairing = {'code': code, 'expires_at': expires}
            self.state, self.error = 'awaiting_claim', ''
            return dict(self.pairing)

    def exchange(self):
        with self.lock:
            secret, pairing = self.pair_secret, self.pairing
        if not secret:
            return
        if time.time() >= pairing['expires_at']:
            with self.lock:
                self.pair_secret = self.pairing = None
                self.state, self.error = 'expired', 'The pairing code expired. Start pairing again.'
            return
        try:
            value = self.vespera('POST', '/exchange', auth=False, json={'secret': secret})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (400, 401, 403, 404, 410):
                with self.lock:
                    self.pair_secret = self.pairing = None
                    self.state, self.error = 'expired', 'Pairing ended or expired. Start pairing again.'
                return
            raise
        if value.get('token') and value.get('character_id'):
            with self.lock:
                if secret != self.pair_secret:
                    return
                self.store.set_credential('agent-token', value['token'])
                self.store.data['agent']['character_id'] = str(value['character_id'])
                self.store.save()
                self.pair_secret = self.pairing = None
                self.state, self.error = 'online', ''
                self.setup_mcp()

    def disconnect(self):
        """Forget local access. Unlinking the character in Vespera revokes the token server-side."""
        with self.lock:
            for turn in list(self.turns.values()):
                turn.cancel()
            self.mcp_seen = 0
            self.store.data.pop('mcp_setup', None)
            self.store.set_credential('agent-token', '')
            if self.store.data.get('agent'):
                self.store.data['agent'].pop('character_id', None)
            self.store.save()
            self.pair_secret = self.pairing = None
            self.state, self.error, self.activity = ('ready' if self.settings() else 'not_configured'), '', ''

    def list_tools(self):
        value = self.vespera('GET', '/tools')
        tools = value.get('tools')
        return tools if isinstance(tools, list) else []

    def call_tool(self, name, arguments, call_id=None, session=None):
        body = {'name': name, 'arguments': arguments, 'call_id': call_id or 'mcp:' + uuid.uuid4().hex}
        if session:
            body['session'] = session
        try:
            return {'result': self.vespera('POST', '/tools', json=body, timeout=120).get('result')}
        except httpx.HTTPStatusError as exc:
            try:
                detail = str(exc.response.json().get('detail') or exc.response.json().get('error') or '')[:300]
            except Exception:
                detail = ''
            return {'error': detail or f'Vespera refused the tool call (HTTP {exc.response.status_code}).'}

    def mcp_session(self):
        """Tools called through MCP attach to the only active turn, if exactly one exists."""
        with self.lock:
            sessions = {t.session for t in self.turns.values()}
        return next(iter(sessions)) if len(sessions) == 1 else None

    # --- local agent -----------------------------------------------------------
    def complete(self, turn, settings, messages, tools, staged=False):
        body = {'messages': messages, 'stream': True}
        if settings['model']:
            body['model'] = settings['model']
        if tools:
            body['tools'] = tools
        headers = {'Accept': 'text/event-stream'}
        key = self.store.credential('agent-key')
        if key:
            headers['Authorization'] = 'Bearer ' + key
        capabilities = self.capabilities()
        if turn.session and capabilities['sessions']:
            conversation = session_key(settings.get('character_id'), turn.session)
            if settings['kind'] == 'hermes':
                headers['X-Hermes-Session-Id'] = conversation
            else:
                body['user'] = conversation
                headers['X-Vespera-Session'] = conversation
        try:
            with self.local.stream('POST', settings['url'] + '/chat/completions', json=body, headers=headers,
                                   extensions={'trace': turn.trace_connection}) as response:
                turn.response = response
                if turn.cancelled.is_set():
                    raise Cancelled()
                if response.status_code in (401, 403):
                    raise AgentFailure(f"{KINDS[settings['kind']]['label']} rejected the saved agent key.")
                if response.status_code == 404:
                    raise AgentFailure("The agent's chat completions endpoint is disabled or missing.")
                if response.status_code >= 400:
                    raise AgentFailure(f'The local agent returned HTTP {response.status_code}.')
                if 'text/event-stream' in response.headers.get('content-type', ''):
                    self.streaming_ok = True
                    return self.read_stream(turn, response, staged)
                self.streaming_ok = False
                return self.read_json(turn, response, staged)
        except (Cancelled, AgentFailure):
            raise
        except httpx.HTTPError:
            if turn.cancelled.is_set():
                raise Cancelled()
            raise AgentFailure('The local agent is unreachable. Nothing was retried or answered by another model.')
        finally:
            turn.response = turn.connection = None

    def read_json(self, turn, response, staged=False):
        data = bytearray()
        for chunk in response.iter_bytes():
            data.extend(chunk)
            if len(data) > 2_000_000:
                raise AgentFailure('The agent reply exceeded the supported length.')
        message = (json.loads(data).get('choices') or [{}])[0].get('message') or {}
        content = message.get('content') or ''
        if not staged:
            turn.token(content if isinstance(content, str) else '')
        calls = [{'id': c.get('id') or uuid.uuid4().hex, 'name': c['function']['name'], 'arguments': c['function'].get('arguments') or '{}'}
                 for c in message.get('tool_calls') or [] if isinstance(c.get('function'), dict)]
        return content, calls

    def read_stream(self, turn, response, staged=False):
        event, text, calls = None, [], {}
        size, ordinary, control, prefix = 0, not staged, False, ''
        for line in response.iter_lines():
            if turn.cancelled.is_set():
                raise Cancelled()
            if not line:
                event = None
                continue
            if line.startswith('event:'):
                event = line[6:].strip()
                continue
            if not line.startswith('data:'):
                continue
            data = line[5:].strip()
            if data == '[DONE]':
                break
            try:
                value = json.loads(data)
            except ValueError:
                continue
            if not isinstance(value, dict):
                continue
            if event == 'hermes.tool.progress':
                if value.get('status') == 'running' and isinstance(value.get('tool'), str):
                    turn.activity('Using ' + value['tool'][:60])
                continue
            if value.get('error'):
                raise AgentFailure('The local agent reported an error.')
            for choice in value.get('choices') or []:
                delta = choice.get('delta') or {}
                if isinstance(delta.get('content'), str):
                    text.append(delta['content'])
                    size += len(delta['content'])
                    if size > MAX_REPLY_CHARS:
                        raise AgentFailure('The agent reply exceeded the supported length.')
                    if ordinary:
                        turn.token(delta['content'])
                    elif not control:
                        # A control line can arrive one byte at a time. Only ordinary
                        # replies may flow through to the user's chat and voice stream.
                        prefix = (prefix + delta['content']).lstrip()
                        if prefix.startswith('VESPERA_'):
                            control = True
                        elif not 'VESPERA_'.startswith(prefix):
                            ordinary = True
                            turn.token(''.join(text))
                for part in delta.get('tool_calls') or []:
                    slot = calls.setdefault(part.get('index', len(calls)), {'id': '', 'name': '', 'arguments': ''})
                    slot['id'] = part.get('id') or slot['id']
                    function = part.get('function') or {}
                    slot['name'] += function.get('name') or ''
                    slot['arguments'] += function.get('arguments') or ''
                    if len(slot['arguments']) > 200_000:
                        raise AgentFailure('Tool arguments exceed the supported size.')
        ordered = [calls[k] for k in sorted(calls)]
        for slot in ordered:
            slot['id'] = slot['id'] or 'call_' + uuid.uuid4().hex[:12]
        return ''.join(text), [c for c in ordered if c['name']]

    def check(self):
        """Read-only reachability check against the agent's /models. No generation is run."""
        s = self.settings()
        if not s:
            raise ValueError('Configure the agent first.')
        if s['url'].startswith('ssh://'):
            try:
                models = gateway.agents(s['url'])
            except ValueError as exc:
                return {'ok': False, 'state': 'unreachable', 'message': str(exc)}
            ok = s['model'] in models
            return {'ok': ok, 'models': models, 'state': 'ready' if ok else 'unknown_agent',
                    'message': 'OpenClaw agent found.' if ok else 'Select one of the discovered agent IDs.'}
        key = self.store.credential('agent-key')
        try:
            response = self.local.get(s['url'] + '/models', headers={'Authorization': 'Bearer ' + key} if key else {}, timeout=5)
        except httpx.HTTPError:
            return {'ok': False, 'state': 'unreachable', 'message': 'Nothing answered at ' + s['url'] + '. ' + KINDS[s['kind']]['enable']}
        if len(response.content) > 1_000_000:
            return {'ok': False, 'state': 'invalid', 'message': 'The agent returned an oversized model list.'}
        if response.status_code in (401, 403):
            return {'ok': False, 'state': 'needs_key', 'message': 'The agent is running but rejected the saved key.'}
        if response.status_code == 404 and s['kind'] != 'custom':
            return {'ok': False, 'state': 'disabled', 'message': KINDS[s['kind']]['enable']}
        if response.status_code != 200 and not (s['kind'] == 'custom' and response.status_code in (404, 405)):
            return {'ok': False, 'state': 'unavailable', 'message': f'Agent model discovery returned HTTP {response.status_code}. Check the local API.'}
        if response.status_code >= 400:
            # Some custom agents expose only /chat/completions; that is still usable.
            return {'ok': True, 'state': 'no_models_endpoint', 'models': [], 'message': f'The agent answered HTTP {response.status_code} for /models.'}
        try:
            models = [m['id'] for m in response.json().get('data', []) if isinstance(m.get('id'), str)][:100]
        except Exception:
            return {'ok': False, 'state': 'invalid', 'message': 'The endpoint did not return a model list. Check the agent API address.'}
        return {'ok': True, 'state': 'ready', 'models': models}

    # --- worker ---------------------------------------------------------------
    def worker(self):
        backoff = 1.0
        while not self.stop.is_set():
            try:
                if self.pair_secret:
                    self.exchange()
                    if self.pair_secret:
                        self.stop.wait(2)
                    continue
                if not self.settings() or not self.paired():
                    self.stop.wait(.5)
                    continue
                with self.lock:
                    busy = len(self.turns) >= MAX_ACTIVE
                if busy:
                    self.stop.wait(.2)
                    continue
                value = self.vespera('POST', '/poll', json={'capabilities': self.capabilities()}, timeout=httpx.Timeout(25, connect=10))
                backoff = 1.0
                with self.lock:
                    self.setup_mcp()
                    self.state = 'working' if self.turns else 'online'
                    self.error = ''
                    self.updated_at = time.time()
                request = value.get('request')
                if request:
                    self.start(request)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 401:
                    self.disconnect()
                    with self.lock:
                        self.state, self.error = 'revoked', 'Vespera rejected this agent connection. It was unlinked; pair again.'
                    self.stop.wait(15)
                else:
                    self.reconnecting(backoff)
                    backoff = min(backoff * 2, 30)
            except (httpx.HTTPError, ValueError, KeyError, OSError):
                self.reconnecting(backoff)
                backoff = min(backoff * 2, 30)

    def reconnecting(self, delay):
        with self.lock:
            self.state, self.error = 'reconnecting', 'Connection to Vespera interrupted. Reconnecting; no reply is replayed.'
        self.stop.wait(delay * (0.75 + random.random() / 2))

    def start(self, request):
        if not (isinstance(request.get('id'), str) and 0 < len(request['id']) <= 128 and isinstance(request.get('messages'), list)
                and len(request['messages']) <= 1000 and isinstance(request.get('tools') or [], list) and len(request.get('tools') or []) <= 256
                and (request.get('session') is None or isinstance(request['session'], str) and len(request['session']) <= 256)):
            return
        turn = Turn(self, request)
        with self.lock:
            self.turns[turn.id] = turn
            self.state = 'working'

        def run():
            try:
                turn.run()
            finally:
                with self.lock:
                    self.turns.pop(turn.id, None)
                    if not self.turns:
                        self.activity = ''
                        if self.state == 'working':
                            self.state = 'online'

        threading.Thread(target=run, daemon=True).start()

    def close(self):
        self.stop.set()
        self.http.close()
        self.local.close()
