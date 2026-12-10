import importlib.util
import json
import os
from pathlib import Path
import select
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('switch_account', Path(__file__).parents[1] / 'assets/switch_account.py')
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)

SELECTED = helper.workspace_identity('fixture-user', 'selected-workspace')
PREVIOUS = helper.workspace_identity('fixture-user', 'previous-workspace')
INTENT = {'version': 1, 'generation': 2, 'operation_id': 'a' * 32,
          'workspace_identity': SELECTED, 'saved_selection_verified': True}
OBSERVED = 'Observed fixture workspace.'


def run_fixture_worker(home, mode):
    def observe_writer():
        print(OBSERVED, flush=True)
        if mode == 'reload-unavailable':
            return None
        return SELECTED if mode == 'matching' else PREVIOUS

    def repair(intent):
        with (home / 'dispatches').open('a') as dispatches:
            dispatches.write(intent['operation_id'] + '\n')
            dispatches.flush()
            os.fsync(dispatches.fileno())
        if mode == 'exit':
            os._exit(73)
        if mode == 'disconnect':
            raise EOFError('private fixture transport output')
        if mode == 'hold':
            print('Recovery callback entered.', file=sys.stderr, flush=True)
            if sys.stdin.readline() != 'release\n':
                raise AssertionError('Test did not release the recovery callback')
        return 'indeterminate'

    with patch.object(Path, 'home', return_value=home):
        intent = INTENT
        if mode in ('reload', 'reload-unavailable', 'newer'):
            intent = json.loads((home / helper.SELECTION_INTENT).read_text())
        try:
            helper.converge_managed_workspace(intent, observe_writer, repair)
        except RuntimeError as error:
            print(error, file=sys.stderr)
            return 1
    return 0


class RecoverySubmissionTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.intent_path = self.home / helper.SELECTION_STATE_DIR / 'selection-intent.json'
        self.intent_path.parent.mkdir(mode=0o700, parents=True)
        helper.write_selection_intent(self.intent_path, INTENT)

    def worker_command(self, mode):
        return [sys.executable, '-B', str(Path(__file__).resolve()), '--worker', str(self.home), mode]

    def worker(self, mode):
        return subprocess.run(self.worker_command(mode), capture_output=True, text=True, timeout=5)

    def assert_unresolved(self, result):
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [OBSERVED])
        self.assertEqual(result.stderr.strip(), helper.RECOVERY_UNRESOLVED)

    def assert_single_dispatch(self):
        self.assertEqual((self.home / 'dispatches').read_text().splitlines(), [INTENT['operation_id']])

    def test_process_exit_with_unresolved_effect_blocks_resubmission(self):
        first = self.worker('exit')
        self.assertEqual(first.returncode, 73, first.stderr)
        self.assertEqual(first.stdout.splitlines(), [OBSERVED])
        marked = {**INTENT, 'recovery_may_have_submitted': True}
        self.assertEqual(json.loads(self.intent_path.read_text()), marked)

        self.assert_unresolved(self.worker('reload'))
        self.assert_unresolved(self.worker('reload-unavailable'))
        self.assert_single_dispatch()
        self.assertEqual(json.loads(self.intent_path.read_text()), marked)

    def test_transport_loss_blocks_resubmission_but_later_match_can_verify(self):
        self.assert_unresolved(self.worker('disconnect'))
        self.assert_unresolved(self.worker('reconcile'))

        matched = self.worker('matching')
        self.assertEqual(matched.returncode, 0, matched.stderr)
        self.assertEqual(matched.stdout.splitlines(), [OBSERVED])
        self.assertEqual(matched.stderr, '')
        self.assert_single_dispatch()

    def test_superseded_reconciliation_does_not_mark_the_new_selection(self):
        self.assert_unresolved(self.worker('reconcile'))
        with patch.object(Path, 'home', return_value=self.home), helper.operation_lock('operation'):
            newer = helper.record_selection_intent(self.intent_path, SELECTED)
            newer['saved_selection_verified'] = True
            helper.write_selection_intent(self.intent_path, newer)

        superseded = self.worker('reconcile')
        self.assertEqual(superseded.returncode, 1, superseded.stderr)
        self.assertEqual(superseded.stdout.splitlines(), [OBSERVED])
        self.assertIn('selection intent changed', superseded.stderr)
        self.assert_single_dispatch()
        self.assertEqual(json.loads(self.intent_path.read_text()), newer)
        self.assert_unresolved(self.worker('newer'))
        self.assertEqual((self.home / 'dispatches').read_text().splitlines(),
                         [INTENT['operation_id'], newer['operation_id']])

    def test_overlapping_worker_cannot_submit_while_first_owns_the_lock(self):
        with subprocess.Popen(self.worker_command('hold'), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as first:
            try:
                self.assertTrue(select.select([first.stderr], [], [], 5)[0], 'Worker did not enter recovery')
                self.assertEqual(first.stderr.readline().strip(), 'Recovery callback entered.')

                overlapping = self.worker('reconcile')
                self.assertEqual(overlapping.returncode, 1, overlapping.stderr)
                self.assertEqual(overlapping.stdout.splitlines(), [OBSERVED])
                self.assertIn('Another account switch is already running', overlapping.stderr)
                self.assert_single_dispatch()
            finally:
                try:
                    stdout, stderr = first.communicate('release\n', timeout=5)
                except subprocess.TimeoutExpired:
                    first.kill()
                    first.communicate()
                    raise
        self.assert_unresolved(subprocess.CompletedProcess(first.args, first.returncode, stdout, stderr))
        self.assert_unresolved(self.worker('reconcile'))
        self.assert_single_dispatch()


if __name__ == '__main__':
    if sys.argv[1:2] == ['--worker']:
        sys.exit(run_fixture_worker(Path(sys.argv[2]), sys.argv[3]))
    unittest.main()
