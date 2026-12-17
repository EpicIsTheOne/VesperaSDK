"""Per-user Linux installation, encrypted credentials and startup for named agents."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time

import httpx

from .config import private_write, user_config_dir


def profile_directory(name):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,47}', name):
        raise ValueError('Use 1-48 letters, digits, dots, hyphens or underscores for the profile.')
    return Path(user_config_dir('VesperaConnector', 'Ephix')) / 'agents' / name


def external_env():
    # PyInstaller places bundled libraries first. System programs need their own.
    env = os.environ.copy()
    if getattr(sys, 'frozen', False):
        env.pop('LD_LIBRARY_PATH', None)
        if env.get('LD_LIBRARY_PATH_ORIG'):
            env['LD_LIBRARY_PATH'] = env['LD_LIBRARY_PATH_ORIG']
    return env


class SystemdVault:
    """Only ciphertext is written to disk. systemd binds it to the host and UID."""
    def __init__(self, directory):
        self.directory = Path(directory) / 'credentials'
        self.cache = {}

    @staticmethod
    def _crypt(operation, label, data):
        try:
            result = subprocess.run(['systemd-creds', '--user', '--name=' + label, operation, '-', '-'],
                                    input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    env=external_env(), check=True, timeout=12)
        except (OSError, subprocess.SubprocessError):
            raise ValueError('User credential encryption failed. Check systemd-creds --user support and the original host and user.') from None
        if not result.stdout:
            raise ValueError('Empty credential response from systemd.')
        return result.stdout

    def probe(self):
        sample = secrets.token_bytes(32)
        label = 'vespera-probe'
        if self._crypt('decrypt', label, self._crypt('encrypt', label, sample)) != sample:
            raise ValueError('The system credential round trip failed.')

    def _target(self, service, name):
        label = 'vespera-' + hashlib.sha256((service + '\0' + name).encode()).hexdigest()
        return label, self.directory / (label + '.cred')

    def get_password(self, service, name):
        label, path = self._target(service, name)
        if label not in self.cache:
            try:
                encoded = path.read_text('ascii')
            except FileNotFoundError:
                return None
            try:
                blob = base64.b64decode(json.loads(encoded), validate=True)
                self.cache[label] = self._crypt('decrypt', label, blob).decode('utf-8')
            except (TypeError, ValueError):
                raise ValueError('Cannot unlock this profile. Restore its original systemd credentials.') from None
        return self.cache[label]

    def set_password(self, service, name, value):
        label, path = self._target(service, name)
        sealed = self._crypt('encrypt', label, value.encode('utf-8'))
        private_write(path, base64.b64encode(sealed).decode('ascii'))
        self.cache[label] = value

    def delete_password(self, service, name):
        label, path = self._target(service, name)
        path.unlink(missing_ok=True)
        self.cache.pop(label, None)


def choose_vault(store, preference):
    # Never switch backends under an existing identity, even during a locked login.
    if store.path.exists():
        active = store.data.get('vault', 'keyring')
        if preference not in ('auto', active):
            raise ValueError('This profile already uses ' + active + '. Choose a new --profile to use another vault.')
        return active
    if preference != 'systemd':
        try:
            store.check_vault()
            store.credential('agent-token')
            return 'keyring'
        except Exception:
            if preference == 'keyring':
                raise ValueError('Unlock Secret Service or KWallet to use this profile.') from None
    vault = SystemdVault(store.directory)
    try:
        vault.probe()
    except ValueError:
        raise ValueError('No supported secure store. Unlock Secret Service or KWallet, use systemd-creds --user (systemd 256+), or pass --session for a temporary connection.') from None
    store.data['vault'] = 'systemd'
    store.vault = vault
    return 'systemd'


def unit_name(directory):
    default = Path(user_config_dir('VesperaConnector', 'Ephix')).resolve()
    path = Path(directory or default).resolve()
    if path == default:
        return 'vespera-connector.service'
    suffix = hashlib.sha256(os.fsencode(path)).hexdigest()[:16]
    return 'vespera-connector-' + suffix + '.service'


def quote(value):
    if any(ord(c) < 32 for c in value):
        raise ValueError('The executable and profile paths must not contain control characters.')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'


def systemctl(*args):
    return subprocess.run(['systemctl', '--user', *args], env=external_env(), stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=25)


def autostart(enable, directory, command):
    name = unit_name(directory)
    path = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home()/'.config') / 'systemd/user' / name
    line = ' '.join(quote(str(arg)) for arg in command)
    if path.exists() and not path.read_text().startswith('[Unit]\nDescription=Vespera local connector\n'):
        raise ValueError('A different service already uses ' + name)
    try:
        if enable:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('[Unit]\nDescription=Vespera local connector\n[Service]\nExecStart=' + line +
                            '\nUMask=0077\nRestart=on-failure\nRestartSec=5\n[Install]\nWantedBy=default.target\n')
        systemctl('daemon-reload')
        systemctl('enable' if enable else 'disable', name)
        if not enable:
            path.unlink(missing_ok=True)
            systemctl('daemon-reload')
    except (OSError, subprocess.SubprocessError):
        raise ValueError('User systemd is unavailable. Start a user session or run setup with --no-autostart.') from None


def desktop_entry(directory, profile):
    apps = Path(os.environ.get('XDG_DATA_HOME') or Path.home()/'.local/share') / 'applications'
    apps.mkdir(parents=True, exist_ok=True)
    path = apps / (unit_name(directory).removesuffix('.service') + '.desktop')
    args = [sys.executable, 'ui', '--config-dir', str(directory)]
    line = ' '.join(quote(arg).replace('$$', '\\$').replace('\\', '\\\\') for arg in args)
    path.write_text('[Desktop Entry]\nType=Application\nName=Vespera Agent' +
                    (' (' + profile + ')' if profile else '') + '\nExec=' + line +
                    '\nTerminal=false\nCategories=Network;Chat;\n')


def prepare(store, args):
    if not getattr(sys, 'frozen', False):
        raise ValueError('Run the packaged Linux installer to set up a persistent agent.')
    if args.session:
        return
    store.directory = store.directory.resolve()
    store.path = store.directory / 'config.json'
    vault = choose_vault(store, args.vault)
    if args.vespera:
        store.configure({'vespera_url': args.vespera})
    print('Credential storage: ' + ('encrypted systemd user credentials' if vault == 'systemd' else 'desktop keyring'))
    store.save()
    desktop_entry(store.directory, args.profile)
    if args.no_autostart:
        return
    if not shutil.which('systemctl'):
        print('No user systemd service manager. Start the installed connector manually after login.')
        return
    try:
        systemctl('show-environment')
    except (OSError, subprocess.SubprocessError):
        print('No active systemd user session. Start the installed connector manually after login.')
        return
    autostart(True, store.directory, [sys.executable, 'run', '--config-dir', str(store.directory)])
    store.data['autostart_enabled'] = True
    store.save()
    from .cli import control
    try:
        control(store, 'status')
    except (OSError, ValueError, httpx.HTTPError):
        systemctl('start', unit_name(store.directory))
        for _ in range(100):
            try:
                control(store, 'status', timeout=2)
                break
            except (OSError, ValueError, httpx.HTTPError):
                time.sleep(.15)
        else:
            raise ValueError('The service did not start. Check systemctl --user status ' + unit_name(store.directory))
    print('Enabled ' + unit_name(store.directory) + ' for this user. For boot before login, enable user lingering if needed.')
