"""CLI and graphical settings control the same local process and configuration."""
import argparse
import getpass
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import webbrowser

import httpx

from .config import Store, MemoryVault


def command():
    return [sys.executable] if getattr(sys, 'frozen', False) else [sys.executable, '-m', 'vespera_connector']


def control(store, path, body=None, timeout=25, binding=None):
    value = json.loads((store.directory / 'runtime.json').read_text('utf-8'))
    with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        url = f"http://127.0.0.1:{int(value['port'])}/api/{path}"
        auth = {'Authorization': 'Bearer ' + value['token']}
        if binding is not None:
            auth['X-Vespera-MCP-Binding'] = binding
        response = client.get(url, headers=auth) if body is None else client.post(url, headers=auth, json=body)
        response.raise_for_status()
        return response.json()


def ensure_running(store):
    try:
        control(store, 'status')
        return
    except (OSError, ValueError, httpx.HTTPError):
        pass
    store.save()
    flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS if sys.platform == 'win32' else 0
    child = subprocess.Popen(command() + ['run', '--config-dir', str(store.directory)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=flags, start_new_session=sys.platform != 'win32')
    # A cold one-file build on a slower host can still be unpacking after 4s.
    # Match the service startup window, but stop immediately if the child exits.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            control(store, 'status', timeout=2)
            return
        except (OSError, ValueError, httpx.HTTPError):
            if child.poll() is not None:
                break
            time.sleep(.1)
    raise ValueError('Connector did not start. Run vespera-connector run to see the error.')


def autostart(enable, directory=None):
    args = command() + ['run']
    if directory:
        args += ['--config-dir', str(directory)]
    if not getattr(sys, 'frozen', False):
        raise ValueError('Autostart requires an installed packaged connector, so its executable path remains stable.')
    if sys.platform == 'win32':
        import winreg
        from .linux import unit_name
        # Keep the default Run value and use the same stable profile suffix as Linux.
        suffix = unit_name(directory).removesuffix('.service').removeprefix('vespera-connector')
        entry = 'VesperaConnector' + suffix
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Run') as key:
            if enable:
                winreg.SetValueEx(key, entry, 0, winreg.REG_SZ, subprocess.list2cmdline(args))
            else:
                try: winreg.DeleteValue(key, entry)
                except FileNotFoundError: pass
    elif sys.platform.startswith('linux'):
        from .linux import autostart as linux_autostart
        linux_autostart(enable, directory, args)
    else:
        raise ValueError('Autostart supports Windows and Linux.')


def mcp_command(directory=None):
    """The exact stdio command an agent can launch to reach this connector's character tools."""
    args = command() + ['mcp']
    if directory:
        args += ['--config-dir', str(directory)]
    return args


def mcp_instructions(kind, directory=None):
    args = mcp_command(directory)
    if kind == 'openclaw':
        return json.dumps({'mcp': {'servers': {'vespera': {'command': args[0], 'args': args[1:]}}}}, indent=2)
    if kind == 'hermes':
        return ('For manual setup add this to the mcp_servers section of your Hermes config.yaml, then restart `hermes gateway`:\n'
                '  mcp_servers:\n    vespera:\n      command: ' + json.dumps(args[0]) + '\n      args: ' + json.dumps(args[1:]))
    return ('For manual setup, register this stdio MCP server in your agent:\n'
            '  command: ' + json.dumps(args[0]) + '\n  args: ' + json.dumps(args[1:]))


def ask(prompt, default, interactive):
    if not interactive:
        return default
    return input(f'{prompt} [{default}]: ').strip() or default


def agent_setup(store, args, custom_directory):
    from .agent import KINDS
    interactive = sys.stdin.isatty() and not args.yes
    if args.vespera:
        control(store, 'configure', {'vespera_url': args.vespera})
    status = control(store, 'agent/status')
    current = status.get('settings') or {}
    if status['paired'] and not any([args.kind, args.agent_url, args.model, args.tools, args.key_env, args.name,
                                     args.vision is not None, args.sessions is not None, args.proactive is not None]):
        print('Already connected to character ' + status['character_id'] + '. Use a different --profile to add another agent.')
        return
    found = control(store, 'agent/discover', {})['agents']
    for item in found:
        print(f"{item['label']}: {'installed' if item['installed'] else 'not installed'}, endpoint {item['endpoint'].replace('_', ' ')} at {item['url']}")
    ready = [i['kind'] for i in found if i['endpoint'] in ('ready', 'needs_key')] + [i['kind'] for i in found if i['installed']]
    kind = args.kind or ('openclaw' if (args.agent_url or '').startswith('ssh://') else None) or current.get('kind') or (ready[0] if ready else 'custom')
    if not args.kind and not status['paired']:
        kind = ask('Agent kind (hermes, openclaw, custom)', kind, interactive)
    if kind not in KINDS:
        raise ValueError('Choose hermes, openclaw or custom.')
    same = current.get('kind') == kind
    values = {'kind': kind}
    values['url'] = args.agent_url or ask(f"{KINDS[kind]['label']} /v1 address", current.get('url') if same else KINDS[kind]['url'], interactive)
    ssh = kind == 'openclaw' and values['url'].startswith('ssh://')
    if ssh:
        from .gateway import agents
        ids = agents(values['url'])
        if not ids:
            raise ValueError('No OpenClaw agents were found.')
        print('OpenClaw agents: ' + ', '.join(ids))
        selected = current.get('model') if same and current.get('url') == values['url'] else None
        if not args.model and not interactive and len(ids) > 1 and selected not in ids:
            raise ValueError('Choose a discovered agent with --model ID.')
        values['model'] = args.model or ask('Agent ID', selected if selected in ids else ids[0], interactive)
        if values['model'] not in ids:
            raise ValueError('Choose an agent ID from this gateway.')
        if not args.name and not selected:
            values['name'] = values['model']
    elif args.model is not None:
        values['model'] = args.model
    elif kind == 'custom':
        values['model'] = ask('Model name sent to the agent (blank lets the agent choose)', current.get('model', '') if same else '', interactive)
    for key in ('name', 'tools'):
        if getattr(args, key) is not None:
            values[key] = getattr(args, key)
    if args.proactive is not None:
        values['proactive'] = args.proactive
    if args.sessions is not None:
        values['sessions'] = args.sessions
    if args.vision is not None:
        values['vision'] = args.vision
    if args.key_env:
        if args.key_env not in os.environ:
            raise ValueError(f'Environment variable {args.key_env} is not set.')
        values['api_key'] = os.environ[args.key_env]
    elif interactive and not ssh:
        key = getpass.getpass(f"{KINDS[kind]['label']} API key (Enter keeps saved or none; - clears). It never leaves this computer: ")
        if key:
            values['api_key'] = '' if key == '-' else key
    status = control(store, 'agent/configure', values)
    check = control(store, 'agent/check', {})
    print(('Agent reachable.' + (f" Models: {', '.join(check['models'][:5])}" if check.get('models') else '')) if check['ok'] else 'Warning: ' + check['message'])
    if status['paired']:
        print(f"Settings updated. This agent embodies Vespera character {status['character_id']}.")
        return
    if status['settings'].get('proactive', True) and status['settings']['tools'] != 'off' and not ssh:
        print('After approval, Vespera will add MCP to a matching local Hermes or OpenClaw profile. Use --no-proactive to opt out.')
    pairing = control(store, 'agent/pair', {})
    minutes = max(1, int((pairing['expires_at'] - time.time()) // 60))
    site = control(store, 'status')['vespera_url']
    print(f"\nPairing code: {pairing['code']}\nIn Vespera ({site}), open My library, Characters, Connect your agent, "
          f"and enter this code. It expires in about {minutes} minutes. Waiting...", flush=True)
    from .automation import link
    approval = link(site, pairing['code'])
    print('Private approval link: ' + approval, flush=True)
    if not args.no_browser and interactive:
        webbrowser.open(approval)
    while True:
        time.sleep(1)
        state = control(store, 'agent/status')
        if state['paired']:
            break
        if not state.get('pairing'):
            raise ValueError(state.get('error') or 'Pairing ended. Start again.')
    caps = state['capabilities']
    print(f"Connected to character {state['character_id']}. Capabilities: " + ', '.join(k for k, v in caps.items() if v))
    if state.get('mcp_setup'):
        print(state['mcp_setup'])
    suffix = ' --profile ' + args.profile if args.profile else ''
    print('The connector reconnects automatically. Check with: vespera-connector agent status' + suffix)


def agent_command(store, args, custom_directory):
    action = args.setting or 'setup'
    if action == 'setup':
        agent_setup(store, args, custom_directory)
    elif action == 'status':
        print(json.dumps({k: v for k, v in control(store, 'agent/status').items() if k != 'kinds'}, indent=2))
    elif action == 'discover' and (args.agent_url or '').startswith('ssh://'):
        from .gateway import agents
        print(json.dumps(agents(args.agent_url), indent=2))
    elif action == 'discover':
        print(json.dumps(control(store, 'agent/discover', {})['agents'], indent=2))
    elif action == 'check':
        print(json.dumps(control(store, 'agent/check', {}), indent=2))
    elif action == 'mcp-config':
        print(mcp_instructions((control(store, 'agent/status').get('settings') or {}).get('kind', 'custom'), custom_directory))
    elif action == 'disconnect':
        control(store, 'agent/disconnect', {})
        print('This computer no longer answers for the character. Unlink the agent in Vespera to revoke its token there too.')


class ConnectorParser(argparse.ArgumentParser):
    def error(self, message):
        if '--json' in sys.argv:
            # argparse may include raw arguments in errors. Never echo credentials.
            print(json.dumps({'ok': False, 'state': 'invalid_arguments',
                              'next_step': 'Check agent --help and use a valid profile or configuration directory.'}))
            raise SystemExit(2)
        super().error(message)


def main():
    parser = ConnectorParser(description='Connect an existing local CLIProxy, or your own Hermes, OpenClaw or custom agent, to Vespera. No management key is needed.')
    parser.add_argument('action', nargs='?', default='ui', choices=['setup', 'configure', 'status', 'start', 'stop', 'run', 'ui', 'disconnect', 'autostart', 'agent', 'mcp', 'linux-setup'])
    parser.add_argument('setting', nargs='?', help='autostart: enable|disable. agent: setup (default), status, discover, check, doctor, mcp-config, disconnect')
    parser.add_argument('--vespera', help='Vespera HTTPS address, including /beta/ for Beta')
    parser.add_argument('--local-url', help='Loopback CLIProxy /v1 address')
    parser.add_argument('--no-browser', action='store_true', help='Print the pairing link and code for headless setup')
    parser.add_argument('--session', action='store_true', help='Keep credentials only in memory; stay in the foreground. Useful on headless Linux without a keyring.')
    parser.add_argument('--config-dir', help='Use a separate local configuration directory')
    parser.add_argument('--profile', help='Use a named agent profile (one character per profile)')
    parser.add_argument('--vault', choices=['auto', 'keyring', 'systemd'], default='auto', help='Credential storage for Linux setup')
    parser.add_argument('--ui', action='store_true', help='Open graphical setup after Linux installation')
    parser.add_argument('--no-autostart', action='store_true', help='Skip Linux startup service installation')
    agent = parser.add_argument_group('agent', 'Bring your own Hermes, OpenClaw or custom agent (vespera-connector agent)')
    agent.add_argument('--kind', choices=['hermes', 'openclaw', 'custom'])
    agent.add_argument('--agent-url', help="Loopback /v1 address or ssh://alias for an OpenClaw gateway")
    agent.add_argument('--model', help='Model or agent target sent to the agent, for example openclaw/default')
    agent.add_argument('--name', help='Agent name shown in Vespera')
    agent.add_argument('--tools', choices=['openai', 'mcp', 'relay', 'off'], help='How character tools reach the agent')
    agent.add_argument('--proactive', action=argparse.BooleanOptionalAction, default=None,
                       help='Register proactive MCP on a matching local profile after pairing (default on)')
    agent.add_argument('--mcp-binding', help=argparse.SUPPRESS)
    agent.add_argument('--sessions', action=argparse.BooleanOptionalAction, default=None, help='Let the agent keep each conversation itself')
    agent.add_argument('--vision', action=argparse.BooleanOptionalAction, default=None, help='The agent accepts image inputs')
    agent.add_argument('--key-env', help='Read the agent API key from this environment variable (for headless setup)')
    agent.add_argument('-y', '--yes', action='store_true', help='Do not prompt; use flags, saved settings and discovery')
    agent.add_argument('--json', action='store_true', help='Noninteractive agent setup or diagnostics. Return one JSON object without waiting for approval.')
    agent.add_argument('--fix', action='store_true', help='Allow agent doctor to start a stopped connector.')
    args = parser.parse_args()
    if args.profile:
        if args.config_dir:
            parser.error('Use --profile or --config-dir, not both.')
        from .linux import profile_directory
        try:
            args.config_dir = str(profile_directory(args.profile))
        except ValueError as error:
            parser.error(str(error))
    if args.action != 'linux-setup' and (args.ui or args.no_autostart or args.vault != 'auto'):
        parser.error('--ui, --vault and --no-autostart apply to linux-setup only.')
    if args.json or (args.action == 'agent' and args.setting == 'doctor'):
        from .automation import main as automate
        return automate(args)
    if args.fix:
        parser.error('--fix requires agent doctor.')
    if args.action == 'autostart' and args.setting not in (None, 'enable', 'disable'):
        parser.error('autostart takes enable or disable')
    if args.action == 'agent' and args.setting not in (None, 'setup', 'status', 'discover', 'check', 'mcp-config', 'disconnect'):
        parser.error('agent takes setup, status, discover, check, mcp-config or disconnect')
    if args.action == 'mcp':
        from .config import MemoryVault as Memory
        from .mcp import serve as serve_mcp
        mcp_store = Store(args.config_dir, vault=Memory())
        serve_mcp(lambda path, body=None: control(mcp_store, path, body, timeout=150, binding=args.mcp_binding))
        return
    try:
        store = Store(args.config_dir, vault=MemoryVault()) if args.session else Store(args.config_dir)
        if args.action == 'linux-setup':
            if not sys.platform.startswith('linux'):
                raise ValueError('Linux setup requires Linux.')
            from .linux import prepare
            prepare(store, args)
            args.action = 'ui' if args.ui else 'agent'
        session_thread = None
        if args.session and args.action not in ('run', 'setup', 'ui', 'agent'):
            raise ValueError('--session is supported with setup, agent, ui, or run.')
        if args.session and args.action != 'run':
            import threading
            from .runtime import serve
            try:
                control(store, 'status')
            except (OSError, ValueError, httpx.HTTPError):
                pass
            else:
                raise ValueError('Stop the existing connector before starting a session-only connector.')
            session_thread = threading.Thread(target=serve, args=(store,), daemon=True)
            session_thread.start()
            for _ in range(50):
                try:
                    control(store, 'status'); break
                except (OSError, ValueError, httpx.HTTPError): time.sleep(.1)
            print('Session-only mode: credentials are never saved. Keep this process running; pair again after it stops.')
        if args.action == 'run':
            from .runtime import serve
            serve(store)
        elif args.action == 'autostart':
            if not args.setting:
                raise ValueError('Choose autostart enable or disable.')
            autostart(args.setting == 'enable', store.directory)
            store.data['autostart_enabled'] = args.setting == 'enable'
            store.save()
            print('Startup preference saved. A fresh sign-in is needed to verify startup.')
        elif args.action == 'status':
            try: print(json.dumps(control(store, 'status'), indent=2))
            except (OSError, httpx.HTTPError): print('Connector is stopped.')
        elif args.action == 'stop':
            control(store, 'shutdown', {}); print('Connector is stopping.')
        elif args.action in ('start', 'ui'):
            ensure_running(store)
            if args.action == 'ui':
                value = json.loads((store.directory / 'runtime.json').read_text('utf-8'))
                webbrowser.open(f"http://127.0.0.1:{value['port']}/#token={value['token']}")
            else: print('Connector started.')
        elif args.action == 'agent':
            if args.setting == 'discover' and not session_thread:
                from .agent import discover
                from .gateway import agents
                print(json.dumps(agents(args.agent_url) if (args.agent_url or '').startswith('ssh://') else discover(), indent=2))
                return
            if not session_thread:
                ensure_running(store)
            agent_command(store, args, args.config_dir)
            if session_thread and (args.setting or 'setup') == 'setup':
                print('Session-only mode: keep this process running while the character uses your agent.')
            elif session_thread:
                session_thread = None
        elif args.action == 'disconnect':
            ensure_running(store); control(store, 'disconnect', {}); print('Disconnected and revoked in Vespera.')
        elif args.action in ('configure', 'setup'):
            site = args.vespera or input(f"Vespera site [{store.data['vespera_url']}]: ").strip() or store.data['vespera_url']
            local = args.local_url or input(f"CLIProxy address [{store.data['local_url']}]: ").strip() or store.data['local_url']
            key = getpass.getpass('CLIProxy client API key (Enter keeps existing; type - to clear): ')
            values = {'vespera_url': site, 'local_url': local}
            if key: values['api_key'] = '' if key == '-' else key
            ensure_running(store)
            control(store, 'configure', values)
            if args.action == 'configure':
                print('Configuration saved.'); return
            pairing = control(store, 'setup', {})
            print(f"Open {pairing['verification_uri']} and enter {pairing['user_code']}\nWaiting for your approval. This code expires in 10 minutes.")
            if not args.no_browser: webbrowser.open(pairing['verification_uri_complete'])
            while True:
                state = control(store, 'status')
                if state['paired']:
                    print('Connected. Choose and test a model in Vespera Settings → Models & providers.'); break
                if not state.get('pairing'):
                    raise ValueError(state.get('error') or 'Pairing ended.')
                time.sleep(1)
        if session_thread:
            session_thread.join()
    except KeyboardInterrupt:
        print('\nSetup cancelled. The background connector can be stopped with vespera-connector stop.')
    except Exception as exc:
        # Do not print HTTP request details, which may include device codes or credentials.
        message = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError) else 'Operation failed. Check connectivity and unlock your OS credential store.'
        print(message, file=sys.stderr)
        raise SystemExit(1)
