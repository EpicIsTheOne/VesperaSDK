"""Noninteractive BYOA setup. Only the account owner can complete a claim."""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time

import httpx

from .agent import KINDS, discover
from .config import Store, validate_site


def link(site, code):
    if not re.fullmatch('[A-HJ-NP-Z2-9]{8}', code):
        raise ValueError('Invalid pairing code.')
    return validate_site(site) + '#connect-agent/' + code


def problem(state, action, **extra):
    return dict(ok=False, state=state, next_step=action, **extra)


def run(args):
    from .cli import control, ensure_running
    action = args.setting or 'setup'
    if args.action not in ('agent', 'linux-setup') or action not in ('discover', 'doctor', 'setup', 'status', 'check'):
        return problem('invalid_command', 'Use agent setup, discover, status, check or doctor.')
    if args.ui or args.session or (args.fix and action != 'doctor'):
        return problem('invalid_options', 'Use a persistent profile without --ui. Only doctor accepts --fix.')
    if action == 'discover':
        if (args.agent_url or '').startswith('ssh://'):
            from .gateway import agents
            return dict(ok=True, targets=agents(args.agent_url))
        return dict(ok=True, agents=discover())

    store = Store(args.config_dir)
    if args.action == 'linux-setup':
        if not sys.platform.startswith('linux') or action != 'setup':
            return problem('invalid_command', 'Run linux-setup on Linux.')
        from .linux import prepare
        # Apply the site only after checking for an existing pending approval.
        from argparse import Namespace
        with contextlib.redirect_stdout(io.StringIO()):
            prepare(store, Namespace(**{**vars(args), 'vespera': None}))
    try:
        host = control(store, 'status')
    except (OSError, ValueError, httpx.ConnectError):
        if action != 'setup' and not args.fix:
            return problem('stopped', 'Run agent doctor --fix --json with this profile to start the connector.')
        ensure_running(store)
        host = control(store, 'status')
    if host['session_only']:
        return problem('session_only', 'Choose a separate persistent profile.')
    status = control(store, 'agent/status')
    settings = status.get('settings') or {}
    site = host['vespera_url']
    pending = status.get('pairing')
    if pending and pending['expires_at'] <= time.time():
        pending = None
    if action == 'setup':
        if args.vespera and validate_site(args.vespera) != site:
            if pending or status['paired'] or host['paired']:
                return problem('profile_in_use', 'Use another --profile for a different site.')
            site = validate_site(args.vespera)
            control(store, 'configure', {'vespera_url': site})
        if any(value is not None and value != settings.get(field) for field, value in (
                ('kind', args.kind), ('url', args.agent_url and args.agent_url.rstrip('/')), ('model', args.model))) and settings:
            return problem('profile_in_use', 'Use another --profile for a different agent.')
        if status['paired'] and getattr(args, 'proactive', None) is not None:
            status = control(store, 'agent/configure', {'proactive': args.proactive})
        if not pending and not status['paired']:
            kind = args.kind or settings.get('kind')
            if not kind and args.agent_url:
                kind = 'openclaw' if args.agent_url.startswith('ssh://') else 'custom'
            if not kind:
                ready = [item['kind'] for item in discover() if item['endpoint'] in ('ready', 'needs_key')]
                if len(ready) != 1 or args.key_env:
                    return problem('choose_agent', 'Run agent discover --json and specify --kind.', candidates=ready)
                kind = ready[0]
            values = {k: getattr(args, k) for k in ('name', 'tools', 'model', 'sessions', 'vision') if getattr(args, k) is not None}
            if getattr(args, 'proactive', None) is not None:
                values['proactive'] = args.proactive
            values.update(kind=kind, url=args.agent_url or settings.get('url') or KINDS[kind]['url'])
            if values['url'].startswith('ssh://') and not values.get('model') and not settings.get('model'):
                from .gateway import agents
                targets = agents(values['url'])
                if len(targets) != 1:
                    return problem('choose_target', 'Choose an OpenClaw target with --model.', targets=targets)
                values['model'] = targets[0]
            if args.key_env:
                if not os.environ.get(args.key_env):
                    return problem('missing_key', 'Set the named environment variable privately and retry.')
                values['api_key'] = os.environ[args.key_env]
            status = control(store, 'agent/configure', values)
            settings = status['settings']
    result = {key: status[key] for key in ('paired', 'state', 'character_id', 'capabilities')}
    result.update(ok=True, profile=args.profile, kind=settings.get('kind'), autostart=host['autostart_enabled'])
    if status.get('mcp_setup'):
        result['mcp_setup'] = status['mcp_setup']
    if not settings:
        return problem('not_configured', 'Run agent --json with --kind and a profile.')
    if action == 'doctor' and args.fix and host['autostart_available']:
        try:
            control(store, 'autostart', {'enabled': True})
            result['autostart'] = True
        except httpx.HTTPStatusError:
            return problem('startup_unavailable', 'Check login startup permissions or the Linux systemd user manager. The connector is running.')
    if action != 'status':
        check = control(store, 'agent/check', {})
        result['endpoint'] = check['state']
        if not check['ok']:
            result.update(ok=False, next_step=check['message'])
            return result
    if action == 'setup' and not status['paired'] and not pending:
        pending = control(store, 'agent/pair', {})
    if pending:
        result.update(state='awaiting_claim', code=pending['code'], expires_at=pending['expires_at'],
                      approval_url=link(site, pending['code']),
                      next_step='Give this private link to the owner. Wait for approval, then run agent status --json.')
    elif not status['paired']:
        result.update(ok=action == 'check', next_step='Run agent --json for this profile to request approval.')
    elif status['state'] == 'reconnecting':
        result.update(ok=False, next_step='Check Vespera connectivity. The connector will retry automatically.')
    return result


def main(args):
    try:
        value = run(args)
    except httpx.HTTPStatusError as exc:
        value = problem('request_failed', 'Check the BYOA site, profile settings and credential storage.',
                        http_status=exc.response.status_code)
    except ValueError as exc:
        if any(term in str(exc).lower() for term in ('vault', 'credential', 'keyring', 'secure store')):
            value = problem('storage_unavailable', 'Unlock the OS keyring or use linux-setup with a supported systemd user vault.')
        else:
            value = problem('invalid_configuration', 'Check the selected agent, profile, loopback /v1 URL and Vespera site.')
    except (OSError, httpx.HTTPError, KeyError, RuntimeError, subprocess.SubprocessError):
        value = problem('setup_failed', 'Check the endpoint, site, unlocked OS vault and user startup service. Retry with the same profile.')
    print(json.dumps(value), flush=True)
    if not value['ok']:
        raise SystemExit(1)
