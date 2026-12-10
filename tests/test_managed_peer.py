import importlib.util
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location('switch_account', Path(__file__).parents[1] / 'assets/switch_account.py')
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


class ManagedPeerTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve() / '.codex'
        self.record = self.home / 'app-server-daemon/daemon.pid'
        self.record.parent.mkdir(parents=True, mode=0o700)
        package = self.home / 'packages/app-server-daemon'
        self.executable = package / 'releases/fixture/bin/codex'
        self.executable.parent.mkdir(parents=True)
        self.executable.touch()
        (package / 'current').symlink_to('releases/fixture')

        self.pid = 1421
        self.identity = {'bootId': '6E8B56CE-2499-4A47-AD48-F4B84AFCE14E', 'uniqueId': 781,
                         'startSeconds': 1700000000, 'startMicroseconds': 287346}
        self.channel = Mock()
        self.channel.getsockopt.return_value = struct.pack('=i', self.pid)
        platform = patch.object(helper.sys, 'platform', 'darwin')
        platform.start()
        self.addCleanup(platform.stop)
        kernel = patch.object(helper, 'darwin_process_identity', return_value=(os.geteuid(), self.executable, self.identity))
        self.process = kernel.start()
        self.addCleanup(kernel.stop)
        self.write_record({'pid': self.pid, 'processIdentity': self.identity})

    def write_record(self, record):
        self.record.write_text(json.dumps(record))
        self.record.chmod(0o600)

    def bind(self):
        return helper.managed_peer_identity(self.channel, self.home)

    def test_binds_the_connected_peer_to_the_current_managed_release(self):
        binding = self.bind()
        self.assertTrue(binding)
        self.assertEqual(self.bind(), binding)
        self.channel.getsockopt.assert_called_with(0, 2, 4)
        self.process.assert_called_with(self.pid)

    def test_rejects_another_executable_or_uid_with_the_same_pid_record(self):
        other_binary = self.home / 'codex'
        other_binary.touch()
        for uid, executable in [(os.geteuid(), other_binary), (os.geteuid() + 1, self.executable)]:
            with self.subTest(uid=uid, executable=executable):
                self.process.return_value = uid, executable, self.identity
                with self.assertRaises(ValueError):
                    self.bind()

    def test_rejects_unavailable_peer_pid_or_process_details(self):
        self.channel.getsockopt.return_value = struct.pack('=i', 0)
        with self.assertRaises(ValueError):
            self.bind()
        self.process.assert_not_called()

        self.channel.getsockopt.return_value = struct.pack('=i', self.pid)
        self.process.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            self.bind()

    def test_rejects_stale_and_legacy_pid_records(self):
        records = [
            {'pid': self.pid + 1, 'processIdentity': self.identity},
            {'pid': self.pid, 'processStartTime': 'Thu Dec 10 12:00:00 2026'},
            {'pid': self.pid, 'processIdentity': {'startSeconds': self.identity['startSeconds'],
                                                   'startMicroseconds': self.identity['startMicroseconds']}},
        ]
        for field, replacement in [('bootId', 'C2623547-AE88-46CA-A964-ADBFD05B8869'), ('uniqueId', 782),
                                   ('startSeconds', 1700000001), ('startMicroseconds', 287347)]:
            records.append({'pid': self.pid, 'processIdentity': {**self.identity, field: replacement}})
        for record in records:
            with self.subTest(record=record):
                self.write_record(record)
                with self.assertRaises(ValueError):
                    self.bind()

    def test_atomic_replacement_changes_the_binding_even_if_the_record_contents_match(self):
        first = self.bind()
        replacement = self.record.with_name('replacement')
        replacement.write_bytes(self.record.read_bytes())
        replacement.chmod(0o600)
        replacement.replace(self.record)
        self.assertNotEqual(self.bind(), first)
