import base64
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('switch_account', Path(__file__).parents[1] / 'assets/switch_account.py')
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)
real_operation_lock = helper.operation_lock


def record(user='user-one', workspace='workspace-one', **overrides):
    payload = {'iss': 'https://auth.openai.com', 'exp': 100,
               'https://api.openai.com/auth': {'chatgpt_user_id': user, 'chatgpt_account_id': workspace}}
    payload.update(overrides.pop('claims', {}))
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip('=')
    return {'id': 'saved-session', 'name': 'Example Account',
            'auth_data': {'type': 'chat_g_p_t', 'account_id': workspace,
                          'id_token': 'header.' + encoded + '.signature',
                          'access_token': 'synthetic-access', 'refresh_token': 'synthetic-refresh'}, **overrides}


class IdentityTests(unittest.TestCase):
    def test_rotated_sessions_and_labels_match(self):
        first = record()
        second = record(id='different-local-id', name='Renamed', claims={'exp': 200, 'iss': 'https://auth.example.invalid'})
        second['auth_data']['access_token'] = 'new-synthetic-access'
        self.assertEqual(helper.auth_identity(first)['identity'], helper.auth_identity(second)['identity'])

    def test_workspace_and_user_are_both_required(self):
        base = helper.auth_identity(record())['identity']
        self.assertNotEqual(base, helper.auth_identity(record(user='user-two'))['identity'])
        self.assertNotEqual(base, helper.auth_identity(record(workspace='workspace-two'))['identity'])
        self.assertIsNone(helper.auth_identity(record(user=None)))
        self.assertIsNone(helper.auth_identity(record(workspace=None)))

    def test_conflicting_stored_workspace_is_rejected(self):
        value = record()
        value['auth_data']['account_id'] = 'different-workspace'
        self.assertIsNone(helper.auth_identity(value))

    def test_user_id_fallback_and_precedence(self):
        original = helper.auth_identity(record())['identity']
        fallback = record(claims={'https://api.openai.com/auth': {'user_id': 'user-one', 'chatgpt_account_id': 'workspace-one'}})
        preferred = record(claims={'https://api.openai.com/auth': {'user_id': 'user-two', 'chatgpt_user_id': 'user-one', 'chatgpt_account_id': 'workspace-one'}})
        self.assertEqual(original, helper.auth_identity(fallback)['identity'])
        self.assertEqual(original, helper.auth_identity(preferred)['identity'])

    def test_credentials_and_raw_ids_are_not_returned(self):
        value = record()
        serialized = json.dumps(helper.auth_identity(value))
        for private in [value['auth_data']['id_token'], 'synthetic-access', 'synthetic-refresh', 'user-one', 'workspace-one']:
            self.assertNotIn(private, serialized)
        self.assertEqual(len(helper.auth_identity(value)['identity']), 64)

    def test_malformed_token_does_not_fall_back_to_name(self):
        value = record()
        value['auth_data']['id_token'] = 'not-a-jwt'
        self.assertIsNone(helper.auth_identity(value))

    def test_legacy_chatgpt_type_aliases_match_current_type(self):
        value = record()
        expected = helper.auth_identity(value)
        for spelling in ('chat_gpt', 'chatgpt', 'chat_g_pt'):
            with self.subTest(spelling=spelling):
                value['auth_data']['type'] = spelling
                self.assertEqual(helper.auth_identity(value), expected)


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.accounts = [
            {'id': 'first-session', 'name': 'Personal account', 'is_active': False},
            {'id': 'second-session', 'name': 'Work account', 'is_active': True},
        ]

    def test_missing_id_never_falls_back_to_account_label(self):
        for account_id in (None, '', 'personal', 'work', 'unknown-session'):
            with self.subTest(account_id=account_id):
                with self.assertRaisesRegex(RuntimeError, 'missing or ambiguous'):
                    helper.select_account(self.accounts, account_id)

    def test_exact_id_selects_even_with_duplicate_labels(self):
        self.accounts[1]['name'] = self.accounts[0]['name']
        self.assertIs(helper.select_account(self.accounts, 'second-session'), self.accounts[1])

    def test_missing_id_aborts_before_closing_or_switching(self):
        api = unittest.mock.Mock()
        api.request.return_value = self.accounts
        with patch.object(helper, 'MACHINES', {'laptop': {'name': 'Test Laptop'}}), \
             patch.object(helper, 'verify_target', return_value='laptop'), \
             patch.object(helper, 'operation_lock', return_value=nullcontext()), \
             patch.object(helper, 'api_server', return_value=nullcontext(api)), \
             patch.object(helper, 'reopen_codex') as reopen, redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, 'missing or ambiguous'):
                helper.operate('laptop', None)
        api.request.assert_called_once_with('list_accounts')
        reopen.assert_not_called()

    def test_cli_rejects_legacy_positional_account(self):
        with patch.object(helper.sys, 'argv', ['switch_account.py', 'local', 'personal']), \
             patch.object(helper, 'load_devices') as load, \
             patch.object(helper.sys, 'stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as failure:
                helper.main()
        self.assertEqual(failure.exception.code, 2)
        load.assert_not_called()


class RunningSessionTests(unittest.TestCase):
    def setUp(self):
        self.selected = {'id': 'new-session', 'name': 'Example (Work)', 'is_active': False}
        self.active = {'id': 'old-session', 'name': 'Example (Personal)'}
        self.running = True
        self.events = []
        self.identity = helper.auth_identity(record())['identity']
        self.api = unittest.mock.Mock()
        self.api.request.side_effect = self.request
        self.home = Path(self.enter_temp_home())
        self.intent_path = self.home / helper.SELECTION_STATE_DIR / 'selection-intent.json'
        self.intent_path.parent.mkdir(parents=True)
        for setting in (
            patch.object(helper.Path, 'home', return_value=self.home),
            patch.object(helper, 'MACHINES', {'laptop': {'name': 'Test Laptop'}}),
            patch.object(helper, 'verify_target', return_value='laptop'),
            patch.object(helper, 'operation_lock', return_value=nullcontext()),
            patch.object(helper, 'api_server', return_value=nullcontext(self.api)),
            patch.object(helper, 'read_saved_records', return_value={self.selected['id']: record()}),
        ):
            setting.start()
            self.addCleanup(setting.stop)
        self.reopen_patch = patch.object(helper, 'reopen_codex')
        self.reopen = self.reopen_patch.start()
        self.addCleanup(self.reopen_patch.stop)
        read_writer = patch.object(helper, 'read_writer_identity', return_value=self.identity)
        self.read_writer = read_writer.start()
        self.addCleanup(read_writer.stop)

    def enter_temp_home(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return temporary.name

    def intent(self):
        return json.loads(self.intent_path.read_text())

    def request(self, command, payload=None):
        self.events.append(command)
        if command == 'list_accounts':
            return [self.selected]
        if command == 'get_active_account_info':
            return self.active
        if command == 'check_codex_processes':
            return {'can_switch': not self.running}
        if command == 'kill_codex_processes':
            # Model a running session that refuses graceful quit.
            if payload.get('forceClose'):
                self.running = False
                return {'failed_pids': [], 'killed_pids': [123]}
            return {'failed_pids': [123], 'killed_pids': []}
        if command == 'switch_account':
            self.assertFalse(self.running, 'Account credentials must not change while Codex runs.')
            self.assertEqual(payload['accountId'], self.selected['id'])
            self.assertFalse(self.intent()['saved_selection_verified'])
            self.active = self.selected
            return None
        self.fail('Unexpected API request: ' + command)

    def run_switch(self, **kwargs):
        with redirect_stdout(io.StringIO()) as stdout:
            helper.operate('laptop', self.selected['id'], **kwargs)
        return stdout.getvalue()

    def test_running_session_that_refuses_quit_is_switched_and_reopened(self):
        self.run_switch()
        self.assertEqual(self.active['id'], self.selected['id'])
        self.reopen.assert_called_once_with()
        kill_index = self.events.index('kill_codex_processes')
        switch_index = self.events.index('switch_account')
        self.assertIn('check_codex_processes', self.events[kill_index + 1:switch_index])
        self.assertEqual(self.events[switch_index + 1], 'get_active_account_info')

    def test_failed_force_close_never_switches_and_attempts_reopen(self):
        def request(command, payload=None):
            if command == 'kill_codex_processes':
                return {'failed_pids': [123], 'killed_pids': []}
            return self.request(command, payload)
        self.api.request.side_effect = request
        with self.assertRaisesRegex(RuntimeError, 'could not be force closed'):
            self.run_switch()
        self.assertEqual(self.active['id'], 'old-session')
        self.assertNotIn('switch_account', self.events)
        self.reopen.assert_called_once_with()

    def test_desktop_still_running_after_force_close_never_switches(self):
        def request(command, payload=None):
            if command == 'kill_codex_processes':
                return {'failed_pids': [], 'killed_pids': [123]}
            return self.request(command, payload)
        self.api.request.side_effect = request
        with patch.object(helper.time, 'monotonic', side_effect=[0, 16]):
            with self.assertRaisesRegex(RuntimeError, 'still running'):
                self.run_switch()
        self.assertEqual(self.active['id'], 'old-session')
        self.assertNotIn('switch_account', self.events)
        self.reopen.assert_called_once_with()

    def test_preflight_does_not_interrupt_running_sessions(self):
        self.run_switch(check_only=True)
        self.assertTrue(self.running)
        self.assertNotIn('kill_codex_processes', self.events)
        self.assertNotIn('switch_account', self.events)
        self.reopen.assert_not_called()
        self.read_writer.assert_not_called()
        self.assertFalse(self.intent_path.exists())

    def test_already_active_account_does_not_interrupt_running_sessions(self):
        self.active = self.selected
        receipt = 'a' * 32
        stdout = self.run_switch(receipt=receipt)
        self.assertTrue(self.running)
        self.assertNotIn('kill_codex_processes', self.events)
        self.assertNotIn('switch_account', self.events)
        self.reopen.assert_called_once_with()
        self.read_writer.assert_called_once_with()
        self.assertIn(helper.WORKSPACE_VERIFIED, stdout)
        self.assertEqual(stdout.splitlines()[-1], 'workspace-receipt=' + receipt)
        self.assertEqual(self.intent()['workspace_identity'], self.identity)
        self.assertTrue(self.intent()['saved_selection_verified'])
        self.assertEqual(self.intent_path.stat().st_mode & 0o777, 0o600)

    def test_reselect_detects_workspace_or_user_mismatch_without_switching(self):
        self.active = self.selected
        for user, workspace in [('user-one', 'previous-workspace'), ('other-user', 'workspace-one')]:
            with self.subTest(user=user, workspace=workspace), redirect_stdout(io.StringIO()) as stdout:
                self.read_writer.return_value = helper.workspace_identity(user, workspace)
                with self.assertRaisesRegex(RuntimeError, 'workspace differs'):
                    helper.operate('laptop', self.selected['id'], receipt='a' * 32)
                self.assertNotIn(helper.WORKSPACE_VERIFIED, stdout.getvalue())
                self.assertNotIn('workspace-receipt=', stdout.getvalue())
        self.assertEqual(self.events, (['list_accounts'] + ['get_active_account_info'] * 3) * 2)
        self.assertTrue(self.running)

    def test_reselection_supersedes_previous_intent_without_claiming_writer_success(self):
        self.active = self.selected
        self.run_switch()
        original = self.intent()
        self.read_writer.return_value = None
        with self.assertRaisesRegex(RuntimeError, 'workspace could not be verified'):
            self.run_switch()
        current = self.intent()
        self.assertEqual(current['generation'], original['generation'] + 1)
        self.assertNotEqual(current['operation_id'], original['operation_id'])
        self.assertEqual(current['workspace_identity'], original['workspace_identity'])
        self.assertTrue(current['saved_selection_verified'])

    def test_failed_native_switch_leaves_intent_unverified(self):
        def request(command, payload=None):
            if command == 'switch_account':
                raise RuntimeError('Switch failed')
            return self.request(command, payload)

        self.api.request.side_effect = request
        with self.assertRaisesRegex(RuntimeError, 'Switch failed'):
            self.run_switch()
        self.assertFalse(self.intent()['saved_selection_verified'])
        self.read_writer.assert_not_called()

    def test_failed_atomic_write_preserves_previous_intent_and_prevents_new_switch(self):
        self.active = self.selected
        self.run_switch()
        previous = self.intent()
        self.active = {'id': 'old-session'}
        self.events.clear()
        with patch.object(helper.os, 'replace', side_effect=OSError('Write failed')):
            with self.assertRaisesRegex(OSError, 'Write failed'):
                self.run_switch()
        self.assertEqual(self.intent(), previous)
        self.assertEqual(list(self.intent_path.parent.glob('.selection-*')), [])
        self.assertNotIn('kill_codex_processes', self.events)
        self.assertNotIn('switch_account', self.events)

    def test_failed_desktop_launch_keeps_verified_selection_available_for_recovery(self):
        self.reopen.side_effect = RuntimeError('Desktop launch failed')
        with self.assertRaisesRegex(RuntimeError, 'Desktop launch failed'), redirect_stderr(io.StringIO()):
            self.run_switch()
        self.assertEqual(self.active, self.selected)
        self.assertTrue(self.intent()['saved_selection_verified'])
        self.read_writer.assert_not_called()

    def test_unidentifiable_selection_leaves_previous_intent_and_native_state_alone(self):
        self.active = self.selected
        self.run_switch()
        old = self.intent()
        invalid_records = [{}, {self.selected['id']: record(workspace=None)},
                           {self.selected['id']: record(auth_data='invalid')}]
        for active in (self.selected, {'id': 'old-session'}):
            self.active = active
            for records in invalid_records:
                for check_only in (False, True):
                    with self.subTest(active=active['id'], check_only=check_only, records=records), \
                         patch.object(helper, 'read_saved_records', return_value=records):
                        self.events.clear()
                        self.reopen.reset_mock()
                        self.read_writer.reset_mock()
                        repair = unittest.mock.Mock()
                        with self.assertRaisesRegex(RuntimeError, 'workspace could not be verified'):
                            self.run_switch(check_only=check_only, repair=repair)
                        self.assertEqual(self.events, ['list_accounts'])
                        self.assertEqual(self.intent(), old)
                        self.assertEqual(self.active, active)
                        self.reopen.assert_not_called()
                        self.read_writer.assert_not_called()
                        repair.assert_not_called()

    def test_api_key_account_is_directed_to_the_native_switcher(self):
        accounts = {self.selected['id']: record(auth_data={'type': 'api_key', 'key': 'synthetic-key'})}
        with patch.object(helper, 'read_saved_records', return_value=accounts):
            with self.assertRaisesRegex(RuntimeError, 'Use Codex Switcher directly for API-key accounts') as failure:
                self.run_switch()
        self.assertNotIn('synthetic-key', str(failure.exception))
        self.assertEqual(self.events, ['list_accounts'])
        self.assertFalse(self.intent_path.exists())
        self.reopen.assert_not_called()

    def test_reselect_hands_stale_workspace_to_recovery_and_checks_readback(self):
        self.active = self.selected
        self.read_writer.side_effect = [helper.workspace_identity('user-one', 'old-workspace'), self.identity]

        def repair(intent):
            self.assertEqual({**intent, 'recovery_may_have_submitted': True}, self.intent())
            self.assertEqual(intent['workspace_identity'], self.identity)
            self.assertTrue(intent['saved_selection_verified'])
            with self.assertRaisesRegex(RuntimeError, 'Another account switch is already running'):
                with helper.operation_lock('operation'):
                    self.fail('Repair did not hold the operation lock')
            return 'verified'

        owner = unittest.mock.Mock(side_effect=repair)
        with patch.object(helper, 'operation_lock', real_operation_lock):
            self.assertIn(helper.WORKSPACE_VERIFIED, self.run_switch(repair=owner))
        owner.assert_called_once()
        self.assertEqual(self.read_writer.call_count, 2)
        self.assertNotIn('kill_codex_processes', self.events)
        self.assertNotIn('switch_account', self.events)

    def test_changed_saved_selection_cannot_certify_the_previous_request(self):
        self.active = self.selected

        def read_writer():
            self.active = {'id': 'different-selection'}
            return self.identity

        self.read_writer.side_effect = read_writer
        with redirect_stdout(io.StringIO()) as stdout:
            with self.assertRaisesRegex(RuntimeError, 'selection changed during workspace verification'):
                helper.operate('laptop', self.selected['id'], receipt='a' * 32)
        self.assertNotIn(helper.WORKSPACE_VERIFIED, stdout.getvalue())
        self.assertNotIn('workspace-receipt=', stdout.getvalue())

    def test_switch_with_unavailable_writer_readback_reports_unknown(self):
        self.read_writer.return_value = None
        with redirect_stdout(io.StringIO()) as stdout:
            with self.assertRaisesRegex(RuntimeError, 'workspace could not be verified'):
                helper.operate('laptop', self.selected['id'], receipt='a' * 32)
        self.assertEqual(self.active, self.selected)
        self.assertIn('Saved account selection verified.', stdout.getvalue())
        self.assertNotIn(helper.WORKSPACE_VERIFIED, stdout.getvalue())
        self.assertNotIn('workspace-receipt=', stdout.getvalue())
        self.reopen.assert_called_once_with()

    def test_operation_lock_covers_the_readback(self):
        self.active = self.selected
        entering_readback = threading.Event()
        release_readback = threading.Event()
        errors = []

        def read_writer():
            entering_readback.set()
            if not release_readback.wait(3):
                raise AssertionError('The test did not release the writer readback.')
            return self.identity

        def first_request():
            try:
                helper.operate('laptop', self.selected['id'], receipt='a' * 32)
            except Exception as error:
                errors.append(error)

        self.read_writer.side_effect = read_writer
        with TemporaryDirectory() as home, patch.object(helper.Path, 'home', return_value=Path(home)), \
             patch.object(helper, 'operation_lock', real_operation_lock), \
             redirect_stdout(io.StringIO()) as stdout:
            worker = threading.Thread(target=first_request)
            worker.start()
            try:
                self.assertTrue(entering_readback.wait(3))
                with self.assertRaisesRegex(RuntimeError, 'Another account switch is already running'):
                    helper.operate('laptop', 'different-selection', receipt='b' * 32)
            finally:
                release_readback.set()
                worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.events, ['list_accounts'] + ['get_active_account_info'] * 3)
        self.assertIn('workspace-receipt=' + 'a' * 32, stdout.getvalue())
        self.assertNotIn('workspace-receipt=' + 'b' * 32, stdout.getvalue())


class AllDevicesTests(unittest.TestCase):
    def setUp(self):
        self.identity = helper.auth_identity(record())['identity']
        self.devices = {key: {'name': key, 'identity': str(index) * 64, 'ssh': key}
                        for index, key in enumerate(['laptop', 'desktop', 'work-mac'], 1)}
        self.snapshot = {key: [{'id': key + '-session', 'name': 'Example (Personal)', 'identity': self.identity,
                               'is_active': False, 'token_expiry': 100, 'last_used_at': ''}] for key in self.devices}
        self.patch = patch.object(helper, 'MACHINES', self.devices)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_duplicate_credentials_form_one_common_account(self):
        self.snapshot['desktop'].append({**self.snapshot['desktop'][0], 'id': 'active-older-session',
                                         'is_active': True, 'token_expiry': 1})
        common = helper.common_accounts(self.snapshot)
        self.assertEqual(len(common), 1)
        self.assertEqual(common[0]['active_count'], 1)
        self.assertEqual(helper.all_plan(self.snapshot, self.identity)['desktop']['id'], 'active-older-session')

    def test_same_workspace_with_different_member_is_not_common(self):
        self.snapshot['work-mac'][0]['identity'] = helper.auth_identity(record(user='user-two'))['identity']
        self.assertEqual(helper.common_accounts(self.snapshot), [])

    def test_failed_availability_preflight_changes_nothing(self):
        with patch.object(helper, 'operation_lock', return_value=nullcontext()), \
             patch.object(helper, 'gather_devices', side_effect=RuntimeError('offline')), \
             patch.object(helper, 'switch_target') as switch:
            with self.assertRaisesRegex(RuntimeError, 'offline'):
                helper.operate_all(self.identity)
            switch.assert_not_called()

    def test_missing_identity_preflight_changes_nothing(self):
        self.snapshot['work-mac'] = []
        with patch.object(helper, 'operation_lock', return_value=nullcontext()), \
             patch.object(helper, 'gather_devices', return_value=self.snapshot), \
             patch.object(helper, 'switch_target') as switch:
            with self.assertRaisesRegex(RuntimeError, 'missing'):
                helper.operate_all(self.identity)
            switch.assert_not_called()

    def test_switches_are_concurrent(self):
        barrier = threading.Barrier(3)
        completed = []
        def switch(key, account, identity):
            barrier.wait(timeout=2)
            completed.append(key)
        with patch.object(helper, 'operation_lock', return_value=nullcontext()), \
             patch.object(helper, 'gather_devices', return_value=self.snapshot), \
             patch.object(helper, 'switch_target', side_effect=switch), redirect_stdout(io.StringIO()):
            helper.operate_all(self.identity)
        self.assertCountEqual(completed, self.devices)

    def test_partial_failure_reports_individual_outcomes(self):
        def switch(key, account, identity):
            if key == 'desktop':
                raise RuntimeError('reopening failed')
        output = io.StringIO()
        with patch.object(helper, 'operation_lock', return_value=nullcontext()), \
             patch.object(helper, 'gather_devices', return_value=self.snapshot), \
             patch.object(helper, 'switch_target', side_effect=switch), redirect_stdout(output):
            with self.assertRaisesRegex(RuntimeError, 'desktop'):
                helper.operate_all(self.identity)
        self.assertIn('desktop: failed', output.getvalue())
        self.assertIn('laptop: Example (Personal)', output.getvalue())
        self.assertNotIn('workspace verified on all', output.getvalue())

    def test_worker_requires_a_receipt_for_this_request(self):
        identity = self.snapshot['desktop'][0]['identity']
        with patch.object(helper, 'machine_key', return_value='laptop'), \
             patch.object(helper, 'ssh_command') as ssh:
            for stale_output in ('Codex desktop is running.\n', helper.WORKSPACE_VERIFIED + '\nworkspace-receipt=' + 'b' * 32):
                ssh.return_value = stale_output
                with self.assertRaisesRegex(RuntimeError, 'workspace could not be verified'):
                    helper.switch_target('desktop', self.snapshot['desktop'][0], identity)

            def current_result(target, arguments, capture):
                self.assertEqual(arguments[-2], '--workspace-receipt')
                return helper.WORKSPACE_VERIFIED + '\nworkspace-receipt=' + arguments[-1] + '\n'

            ssh.side_effect = current_result
            self.assertEqual(helper.switch_target('desktop', self.snapshot['desktop'][0], identity),
                             helper.WORKSPACE_VERIFIED)

    def test_worker_reports_an_older_helper_without_echoing_the_receipt(self):
        def legacy_helper(target, arguments, capture):
            raise helper.RequestFailure('SSH request failed', stderr='unrecognized arguments: --workspace-receipt ' + arguments[-1])

        with patch.object(helper, 'machine_key', return_value='laptop'), \
             patch.object(helper, 'ssh_command', side_effect=legacy_helper):
            with self.assertRaisesRegex(RuntimeError, 'Update the account helper') as failure:
                helper.switch_target('desktop', self.snapshot['desktop'][0], self.identity)
        self.assertNotIn('--workspace-receipt', str(failure.exception))

    def test_local_and_ssh_failures_preserve_both_output_streams(self):
        progress = 'Account switch verified.\n'
        failure_detail = 'Error: The account changed, but Codex desktop reopening could not be verified.\n'
        for target in ('laptop', 'desktop'):
            with self.subTest(target=target):
                result = helper.subprocess.CompletedProcess([], 1, stdout=progress, stderr=failure_detail)
                with patch.object(helper, 'machine_key', return_value='laptop'), \
                     patch.object(helper.subprocess, 'run', return_value=result):
                    with self.assertRaises(helper.RequestFailure) as failure:
                        helper.switch_target(target, self.snapshot[target][0], self.identity)
                self.assertEqual(failure.exception.stdout, progress)
                self.assertEqual(failure.exception.stderr, failure_detail)
                self.assertIn(progress.strip(), str(failure.exception))
                self.assertIn(failure_detail.strip(), str(failure.exception))

    def test_all_outcomes_show_verified_switch_before_local_or_ssh_reopen_failure(self):
        for failed_target in ('laptop', 'desktop'):
            with self.subTest(failed_target=failed_target):
                def run(command, **kwargs):
                    arguments = helper.shlex.split(command[-1]) if command[0] == '/usr/bin/ssh' else command
                    target = arguments[arguments.index('--run-on') + 1]
                    if target == failed_target:
                        return helper.subprocess.CompletedProcess(
                            command, 1, stdout='Account switch verified.\n',
                            stderr='Error: The account changed, but Codex desktop reopening could not be verified.\n')
                    receipt = arguments[arguments.index('--workspace-receipt') + 1]
                    return helper.subprocess.CompletedProcess(command, 0,
                        stdout=helper.WORKSPACE_VERIFIED + '\nworkspace-receipt=' + receipt + '\n', stderr='')
                outcome = io.StringIO()
                with patch.object(helper, 'operation_lock', return_value=nullcontext()), \
                     patch.object(helper, 'gather_devices', return_value=self.snapshot), \
                     patch.object(helper, 'machine_key', return_value='laptop'), \
                     patch.object(helper.subprocess, 'run', side_effect=run), redirect_stdout(outcome):
                    with self.assertRaisesRegex(RuntimeError, failed_target):
                        helper.operate_all(self.identity)
                text = outcome.getvalue()
                self.assertIn(failed_target + ': failed', text)
                self.assertIn('Account switch verified.', text)
                self.assertIn('The account changed, but Codex desktop reopening could not be verified.', text)
                self.assertNotIn('workspace verified on all', text)
                for target in self.devices:
                    if target != failed_target:
                        self.assertIn(target + ': Example (Personal) — ' + helper.WORKSPACE_VERIFIED, text)

    def test_identity_change_aborts_before_close_or_switch(self):
        api = unittest.mock.Mock()
        api.request.return_value = self.snapshot['laptop']
        wrong_record = record(user='user-two')
        with patch.object(helper, 'verify_target', return_value='laptop'), \
             patch.object(helper, 'operation_lock', return_value=nullcontext()), \
             patch.object(helper, 'api_server', return_value=nullcontext(api)), \
             patch.object(helper, 'read_saved_records', return_value={'laptop-session': wrong_record}), \
             patch.object(helper, 'reopen_codex') as reopen, redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, 'identity changed'):
                helper.operate('laptop', 'laptop-session', expect_identity=self.identity)
        api.request.assert_called_once_with('list_accounts')
        reopen.assert_not_called()


if __name__ == '__main__':
    unittest.main()
