"""Register a local MCP server only in a profile that matches the approved agent."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import urlsplit

LIMIT = 1024 * 1024
MANUAL = 'Could not identify one compatible local profile. Use agent mcp-config for manual setup.'
READY = 'Vespera MCP is configured. If it stays inactive, reload MCP or restart the agent.'
CONFLICT = 'An existing Vespera MCP entry was preserved. Check it against agent mcp-config.'


def binding(store, settings):
    # An old automatically installed command must not follow a connector to another character.
    parts = [store.data['identity'], store.data['vespera_url'], settings['character_id'],
             settings['kind'], settings['url'], settings['model']]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def read(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > LIMIT or info.st_nlink != 1:
        raise ValueError('Unsupported config file.')
    if hasattr(os, 'geteuid') and (info.st_uid != os.geteuid() or info.st_mode & 0o022):
        raise ValueError('Expected an owner-controlled file.')
    with path.open('rb') as stream:
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError('Config too large.')
    return data.decode('utf-8')


def matches(key, secret, port, expected):
    return (isinstance(secret, str) and hmac.compare_digest(key.encode(), secret.encode())
            and str(port) == str(expected))


def hermes(port, key):
    roots = [Path.home() / '.hermes']
    if os.environ.get('LOCALAPPDATA'):
        roots.append(Path(os.environ['LOCALAPPDATA']) / 'hermes')
    if os.environ.get('HERMES_HOME'):
        roots = [Path(os.environ['HERMES_HOME'])]
    for root in dict.fromkeys(roots):
        homes = [root]
        profiles = root / 'profiles'
        if profiles.is_dir() and not profiles.is_symlink():
            for child in profiles.iterdir():
                if len(homes) > 128:
                    raise ValueError('Too many profiles.')
                homes.append(child)
        for home in homes:
            if home.is_symlink() or not (home / '.env').is_file():
                continue
            values = {}
            for line in read(home / '.env').splitlines():
                m = re.fullmatch(r'\s*(?:export\s+)?API_SERVER_(KEY|PORT)\s*=\s*(.*?)\s*', line)
                if m:
                    values[m[1]] = m[2].strip('"\'')
            if matches(key, values.get('KEY'), values.get('PORT', '8642'), port):
                yield home / 'config.yaml'


def openclaw(port, key):
    root = Path(os.environ.get('OPENCLAW_STATE_DIR') or Path.home() / '.openclaw')
    paths = [root / 'openclaw.json']
    if os.environ.get('OPENCLAW_CONFIG_PATH'):
        paths = [Path(os.environ['OPENCLAW_CONFIG_PATH'])]
    elif not os.environ.get('OPENCLAW_STATE_DIR'):
        for sibling in Path.home().glob('.openclaw-*'):
            if len(paths) > 128:
                raise ValueError('Too many profiles.')
            paths.append(sibling / 'openclaw.json')
    for path in paths:
        if not path.is_file() or path.parent.is_symlink():
            continue
        config = json.loads(read(path))
        gateway = config.get('gateway', {})
        # A gateway-wide registry would expose the character to unrelated agents.
        if (matches(key, gateway.get('auth', {}).get('token'), gateway.get('port', 18789), port)
                and len(config.get('agents', {}).get('list', [])) <= 1 and '$include' not in config):
            yield path


def parse(text, kind):
    if kind == 'hermes':
        import yaml
        # Reject aliases, tags and repeated keys rather than retargeting a shared mapping.
        for token in yaml.scan(text):
            if isinstance(token, (yaml.AliasToken, yaml.AnchorToken, yaml.TagToken)):
                raise ValueError('Unsupported YAML.')
        class Loader(yaml.SafeLoader):
            def construct_mapping(self, node, deep=False):
                value = super().construct_mapping(node, deep)
                if len(value) != len(node.value):
                    raise ValueError('Duplicate keys.')
                return value
        config = yaml.load(text, Loader=Loader)
        return {} if config is None else config
    def unique(items):
        value = dict(items)
        if len(value) != len(items):
            raise ValueError('Duplicate keys.')
        return value
    return json.loads(text, object_pairs_hook=unique)


def insert(text, kind, spec):
    config = parse(text, kind)
    line = '\r\n' if '\r\n' in text else '\n'
    encoded = json.dumps(spec, ensure_ascii=True)
    if kind == 'hermes':
        servers = config.setdefault('mcp_servers', {})
    else:
        servers = config.setdefault('mcp', {}).setdefault('servers', {})
    if 'vespera' in servers:
        current = servers['vespera']
        if current == spec or current == dict(command=spec['command'], args=spec['args'][:-2]):
            return None, READY
        # A previous pairing of this exact connector and agent may have a stale binding.
        if (isinstance(current, dict) and set(current) == {'command', 'args'}
                and current['command'] == spec['command'] and isinstance(current['args'], list)
                and current['args'][:-1] == spec['args'][:-1]
                and re.fullmatch('[0-9a-f]{64}', current['args'][-1])
                and text.count(current['args'][-1]) == 1):
            result = text.replace(current['args'][-1], spec['args'][-1])
            servers['vespera'] = spec
            if parse(result, kind) == config:
                return result, READY
        return None, CONFLICT
    if kind == 'hermes':
        entry = 'vespera: ' + encoded + line
        if re.search(r'(?m)^mcp_servers:[ \t]*(?:#.*)?\r?$', text):
            header = re.search(r'(?m)^mcp_servers:.*\n', text)
            indent = re.match(r' +', text[header.end():])
            pos = header.end()
            result = text[:pos] + (indent[0] if indent else '  ') + entry + text[pos:]
        elif re.search(r'(?m)^mcp_servers:[ \t]*\{\}[ \t]*\r?$', text):
            result = re.sub(r'(?m)^mcp_servers:[ \t]*\{\}', lambda _: 'mcp_servers:' + line + '  ' + entry, text)
        else:
            result = text + line + 'mcp_servers:' + line + '  ' + entry
        servers['vespera'] = spec
    else:
        servers['vespera'] = spec
        result = json.dumps(config, indent=2, ensure_ascii=False, allow_nan=False).replace('\n', line) + line
    if parse(result, kind) != config:
        raise ValueError('Config changed unexpectedly.')
    return result, READY


def register(store, settings, command):
    kind = settings['kind']
    if kind not in ('hermes', 'openclaw') or settings['url'].startswith('ssh://'):
        return MANUAL
    key = store.credential('agent-key')
    if not key:
        return MANUAL
    port = urlsplit(settings['url']).port
    candidates = list((hermes if kind == 'hermes' else openclaw)(port, key))
    if len(candidates) != 1 or not candidates[0].is_absolute():
        return MANUAL
    path = candidates[0]
    spec = dict(command=command[0], args=command[1:] + ['--mcp-binding', binding(store, settings)])
    # Serialize connector writers and recheck external edits before atomic replacement.
    lock = path.with_name(path.name + '.vespera.lock')
    lock.open('x').close()
    try:
        original = read(path)
        result, message = insert(original, kind, spec)
        if result is None:
            return message
        output = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
        temp = Path(output.name)
        try:
            with output:
                output.write(result.encode())
            if read(path) != original:
                return MANUAL
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
        return message
    finally:
        lock.unlink(missing_ok=True)
