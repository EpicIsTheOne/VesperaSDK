"""Local stdio MCP server exposing the paired character's Vespera tools to an agent that supports MCP.

The agent launches `vespera-connector mcp`. This process holds no Vespera credential: it forwards each call to the
running connector over its authenticated loopback control API. Adding it to an agent is the owner's choice;
registration can be automatic after owner approval.
"""
import json
import sys
import threading

from . import __version__

PROTOCOL = '2025-06-18'


def serve(control, stdin=None, stdout=None):
    """`control(path, body=None)` calls the running connector. Returns when stdin closes."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    lock = threading.Lock()
    stop = threading.Event()
    discovered = threading.Event()

    def write(value):
        with lock:
            stdout.write(json.dumps(value, ensure_ascii=False) + '\n')
            stdout.flush()

    def heartbeat():
        while not stop.wait(60):
            if not discovered.is_set():
                continue
            try:
                control('agent/mcp', {})
            except Exception:
                pass

    threading.Thread(target=heartbeat, daemon=True).start()

    def handle(message):
        method, params = message.get('method'), message.get('params') or {}
        if method == 'initialize':
            version = params.get('protocolVersion') if isinstance(params.get('protocolVersion'), str) else PROTOCOL
            return {'protocolVersion': version, 'capabilities': {'tools': {'listChanged': False}},
                    'serverInfo': {'name': 'vespera', 'version': __version__},
                    'instructions': "Tools act as your Vespera character in its owner's account."}
        if method == 'ping':
            return {}
        if method == 'tools/list':
            tools = control('agent/tools')['tools']
            if tools:
                discovered.set()
            return {'tools': tools}
        if method == 'tools/call':
            name, arguments = params.get('name'), params.get('arguments') or {}
            if not isinstance(name, str) or not isinstance(arguments, dict):
                raise ValueError('Invalid tool call.')
            value = control('agent/tool', {'name': name, 'arguments': arguments})
            if 'error' in value:
                return {'content': [{'type': 'text', 'text': str(value['error'])}], 'isError': True}
            return {'content': [{'type': 'text', 'text': json.dumps(value.get('result'), ensure_ascii=False)}], 'isError': False}
        raise LookupError(method)

    try:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                write({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'Parse error'}})
                continue
            if not isinstance(message, dict) or 'id' not in message:
                continue  # Notifications such as notifications/initialized need no reply.
            try:
                write({'jsonrpc': '2.0', 'id': message['id'], 'result': handle(message)})
            except LookupError:
                write({'jsonrpc': '2.0', 'id': message['id'], 'error': {'code': -32601, 'message': 'Method not found'}})
            except ValueError as exc:
                write({'jsonrpc': '2.0', 'id': message['id'], 'error': {'code': -32602, 'message': str(exc)[:300]}})
            except Exception:
                write({'jsonrpc': '2.0', 'id': message['id'], 'error': {
                    'code': -32000, 'message': 'The Vespera connector is not running or this agent is not paired. Run vespera-connector start.'}})
    finally:
        stop.set()
