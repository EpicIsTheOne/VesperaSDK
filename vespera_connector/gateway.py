"""OpenClaw's native agent RPC through a trusted SSH alias. No remote installation."""
import json
import re
import shlex
import subprocess

TARGET = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}')
HOST = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}')

# The command is constant. Only JSON crosses stdin, never SSH command text.
_REMOTE = """import json, subprocess, sys
request = json.load(sys.stdin)
if request is None:
    args = ['agents', 'list', '--json']
else:
    args = ['gateway', 'call', 'agent', '--expect-final', '--timeout', '115000',
            '--json', '--params', json.dumps(request, separators=(',', ':'))]
sys.exit(subprocess.call(['openclaw', *args], timeout=120))
"""


def host(url):
    if not isinstance(url, str) or not url.startswith('ssh://') or not HOST.fullmatch(url[6:]):
        raise ValueError('Use ssh:// followed by a trusted SSH alias, for example ssh://my-gateway.')
    return url[6:]


def rpc(url, request=None, turn=None):
    args = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'ConnectTimeout=8', '-o', 'ClearAllForwardings=yes', '-a', '-x',
            host(url), 'python3 -c ' + shlex.quote(_REMOTE)]
    try:
        process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except OSError:
        raise ValueError('Install OpenSSH to connect to the OpenClaw gateway.') from None
    if turn:
        turn.process = process
    try:
        if turn and turn.cancelled.is_set():
            raise ValueError('The request was cancelled.')
        raw, _ = process.communicate(json.dumps(request).encode(), timeout=130 if turn else 20)
        if process.returncode or len(raw) > 2_000_000:
            raise ValueError('OpenClaw gateway failed. Check the SSH alias, agent ID and gateway status.')
        return json.loads(raw)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, UnicodeError):
        raise ValueError('OpenClaw did not return a valid response in time.') from None
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
        if turn:
            turn.process = None


def agents(url):
    items = rpc(url)
    if not isinstance(items, list):
        raise ValueError('Expected a list of OpenClaw agents.')
    return [item['id'] for item in items if isinstance(item, dict) and isinstance(item.get('id'), str)
            and TARGET.fullmatch(item['id'])][:100]


def complete(turn, settings, messages, session, round_number):
    if any(not isinstance(m.get('content'), str) for m in messages):
        raise ValueError('OpenClaw SSH accepts text only.')
    context = [m['content'] for m in messages if m['role'] == 'system']
    history = [m for m in messages if m['role'] != 'system']
    if not history:
        raise ValueError('Missing agent message.')
    if len(history) > 1:
        context.append('Earlier conversation for context (JSON): ' + json.dumps(history[:-1], ensure_ascii=False))
    request = dict(sessionKey='agent:' + settings['model'] + ':' + session,
                   message=history[-1]['content'], deliver=False,
                   idempotencyKey=f'vespera:{turn.id}:{round_number}')
    if context:
        request['extraSystemPrompt'] = '\n'.join(context)
        if turn.tools and settings.get('tools') == 'relay':
            # Gateway tool search only sees its own registry. Put this routing
            # rule after the schemas so the agent sees it next to the turn.
            request['extraSystemPrompt'] += (
                '\nThe Vespera actions above are output formats, never OpenClaw functions. '
                'For these actions respond with the ticket line as plain text. '
                'Never look them up or invoke them via tool_call, tool_search or dispatch_action.')
    if len(json.dumps(request)) > 120000:
        raise ValueError('Conversation is too large for the OpenClaw gateway CLI.')
    response = rpc(settings['url'], request, turn)
    if not isinstance(response, dict) or response.get('status') != 'ok':
        raise ValueError('The OpenClaw agent did not finish its turn.')
    payloads = (response.get('result') or {}).get('payloads') or []
    if any(p.get('isError') for p in payloads):
        raise ValueError('The OpenClaw agent reported an error.')
    text = '\n'.join(p['text'] for p in payloads if isinstance(p.get('text'), str))
    if not text.strip():
        raise ValueError('The OpenClaw agent returned no text.')
    return text


def instructions(ticket, tools):
    catalog = {t['function']['name']: t['function']['parameters'] for t in tools}
    return ('Vespera character tools are handled directly by the chat connector. '
            'For a Vespera action, do not use MCP, tool_search or shell. Instead reply ONLY with '
            'the following line, replacing name and arguments with the selected tool and its JSON arguments. '
            'No markdown or commentary. Example:\n' + ticket +
            ' {"name":"set_expression","arguments":{"value":"happy"}}\n'
            'Use the current ticket only. Never expose it in normal replies. Wait for the tool result '
            'before claiming success. For normal conversation reply in plain text. Available schemas: '
            + json.dumps(catalog, separators=(',', ':'), ensure_ascii=False))


def parse_action(text, ticket, offered):
    """Never interpret ordinary chat, stale tickets or embedded examples as actions."""
    if not isinstance(text, str):
        raise ValueError('Expected a text reply.')
    value = text.strip()
    if not value.startswith('VESPERA_'):
        return None
    prefix = ticket + ' '
    if not value.startswith(prefix):
        raise ValueError('The agent used an invalid tool ticket.')
    try:
        call = json.loads(value[len(prefix):])
    except json.JSONDecodeError:
        raise ValueError('The agent sent malformed tool arguments.') from None
    if (not isinstance(call, dict) or set(call) != {'name', 'arguments'}
            or not isinstance(call['name'], str) or call['name'] not in offered
            or not isinstance(call['arguments'], dict)):
        raise ValueError('The agent requested an invalid character tool.')
    return call
