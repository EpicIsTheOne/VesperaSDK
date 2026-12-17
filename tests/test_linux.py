"""Linux profile and installer invariants, also runnable on Windows."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import linux_installer
from vespera_connector import linux
from vespera_connector.config import MemoryVault, Store


class LinuxSetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        config = patch.object(linux, 'user_config_dir', return_value=str(self.root))
        config.start()
        self.addCleanup(config.stop)

    def test_profile_isolation_and_validation(self):
        first = linux.profile_directory('work-1')
        self.assertEqual(first, self.root / 'agents/work-1')
        self.assertEqual(linux.unit_name(None), 'vespera-connector.service')
        self.assertEqual(linux.unit_name(first), linux.unit_name(first.resolve()))
        self.assertNotEqual(linux.unit_name(first), linux.unit_name(linux.profile_directory('home')))
        for invalid in ('', '.', '..', '../elsewhere', 'x/y', 'a\n', 'x' * 49):
            with self.assertRaises(ValueError):
                linux.profile_directory(invalid)

    def test_service_and_shortcut_use_same_profile(self):
        directory = linux.profile_directory('home')
        unit = linux.unit_name(directory)
        with patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root), XDG_DATA_HOME=str(self.root)), \
                patch.object(linux, 'systemctl') as ctl:
            linux.autostart(True, directory, ['/a b/%i/$var', 'run', '--config-dir', str(directory)])
            path = self.root / 'systemd/user' / unit
            self.assertIn('ExecStart="/a b/%%i/$$var" "run"', path.read_text())
            ctl.assert_called_with('enable', unit)
            linux.desktop_entry(directory, 'home')
            desktop = next((self.root / 'applications').glob('*.desktop')).read_text()
            self.assertIn('Vespera Agent (home)', desktop)
            self.assertIn('agents', desktop)
            linux.autostart(False, directory, ['exe'])
            self.assertFalse(path.exists())
            path.write_text('another service')
            with self.assertRaises(ValueError):
                linux.autostart(True, directory, ['exe'])
            self.assertEqual(path.read_text(), 'another service')
        with self.assertRaises(ValueError):
            linux.quote('path\nBad=1')

    def test_reopen_systemd_and_delete(self):
        def crypt(operation, label, data):
            return data[::-1]
        with patch.object(linux.SystemdVault, '_crypt', side_effect=crypt), \
                patch('vespera_connector.config.keyring', object()), patch.object(sys, 'platform', 'linux'):
            store = Store(self.root)
            with patch.object(store, 'check_vault', side_effect=ValueError):
                self.assertEqual(linux.choose_vault(store, 'auto'), 'systemd')
            store.save()
            store.set_credential('agent-token', 'test-token')
            for file in self.root.rglob('*'):
                if file.is_file():
                    self.assertNotIn(b'test-token', file.read_bytes())
            reopened = Store(self.root)
            self.assertEqual(linux.choose_vault(reopened, 'auto'), 'systemd')
            self.assertEqual(reopened.credential('agent-token'), 'test-token')
            with self.assertRaises(ValueError):
                linux.choose_vault(reopened, 'keyring')
            reopened.set_credential('agent-token', '')
            self.assertFalse(Store(self.root).credential('agent-token'))

    def test_missing_vault_requires_explicit_session(self):
        store = Store(self.root, MemoryVault())
        with patch.object(store, 'credential', side_effect=ValueError), \
                patch.object(linux.SystemdVault, 'probe', side_effect=ValueError):
            with self.assertRaisesRegex(ValueError, '--session'):
                linux.choose_vault(store, 'auto')
        store.set_credential('agent-token', 'temporary')
        store.save()
        self.assertFalse(store.path.exists())

    def test_candidate_integrity_and_architecture(self):
        binary = self.root / 'vespera-connector'
        data = b'\x7fELF\x02\x01' + bytes(12) + b'\x3e\x00'
        binary.write_bytes(data)
        (self.root / 'SOURCE.json').write_text(json.dumps(dict(machine='x86_64',
            source_inputs={}, sha256=hashlib.sha256(data).hexdigest())))
        arches = {62: ('x86_64',)}
        self.assertEqual(linux_installer.candidate(self.root, arches)[1], data)
        with self.assertRaisesRegex(ValueError, 'architecture'):
            linux_installer.candidate(self.root, {183: ('aarch64',)})
        binary.write_bytes(data + b'changed')
        with self.assertRaisesRegex(ValueError, 'Changed candidate'):
            linux_installer.candidate(self.root, arches)
