import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location('switch_account', Path(__file__).parents[1] / 'assets/switch_account.py')
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


class WorkspaceConvergenceTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        path_home = patch.object(Path, 'home', return_value=Path(home.name))
        path_home.start()
        self.addCleanup(path_home.stop)
        self.selected = helper.workspace_identity('test-user', 'selected-workspace')
        self.previous = helper.workspace_identity('test-user', 'previous-workspace')
        self.intent = {'version': 1, 'generation': 2, 'operation_id': 'a' * 32,
                       'workspace_identity': self.selected, 'saved_selection_verified': True}
        self.intent_path = Path(home.name) / helper.SELECTION_STATE_DIR / 'selection-intent.json'
        self.intent_path.parent.mkdir(parents=True)
        self.reset_intent()
        self.repair = Mock(return_value='verified')

    def reset_intent(self):
        helper.write_selection_intent(self.intent_path, self.intent)

    def test_matching_route_does_not_call_repair(self):
        observe = Mock(return_value=self.selected)
        self.assertIsNone(helper.converge_managed_workspace(self.intent, observe, self.repair))

        self.repair.assert_not_called()

    def test_unknown_route_does_not_call_repair(self):
        observe = Mock(return_value=None)
        with self.assertRaises(RuntimeError):
            helper.converge_managed_workspace(self.intent, observe, self.repair)

        self.repair.assert_not_called()

    def test_missing_selected_identity_cannot_match_unknown_route(self):
        intent = {**self.intent, 'workspace_identity': None, 'saved_selection_verified': False}
        observe = Mock(return_value=None)
        with self.assertRaises(RuntimeError):
            helper.converge_managed_workspace(intent, observe, self.repair)

        self.repair.assert_not_called()

    def test_mismatch_without_repair_cannot_succeed(self):
        observe = Mock(return_value=self.previous)
        with self.assertRaises(RuntimeError):
            helper.converge_managed_workspace(self.intent, observe)

    def test_owner_refusal_cannot_succeed(self):
        for status in ('busy', 'unfenced', 'unknown', 'superseded'):
            with self.subTest(status=status):
                self.reset_intent()
                repair = Mock(return_value=status)
                observe = Mock(return_value=self.previous)
                with self.assertRaises(RuntimeError):
                    helper.converge_managed_workspace(self.intent, observe, repair)

                repair.assert_called_once_with(self.intent)

    def test_owner_success_requires_matching_requester_readback(self):
        for status in ('verified', 'already-correct'):
            for observed in (self.selected, self.previous, None):
                with self.subTest(status=status, observed=observed):
                    self.reset_intent()
                    repair = Mock(return_value=status)
                    observe = Mock(side_effect=lambda: observed if repair.called else self.previous)
                    if observed == self.selected:
                        self.assertIsNone(helper.converge_managed_workspace(self.intent, observe, repair))
                    else:
                        with self.assertRaises(RuntimeError):
                            helper.converge_managed_workspace(self.intent, observe, repair)

                    self.assertEqual(observe.call_count, 2)
                    repair.assert_called_once_with(self.intent)

    def test_lost_repair_receipt_can_be_resolved_by_next_observation(self):
        current = self.previous

        def repair(intent):
            nonlocal current
            current = intent['workspace_identity']
            return 'indeterminate'

        self.repair.side_effect = repair
        observe = Mock(side_effect=lambda: current)
        with self.assertRaises(RuntimeError):
            helper.converge_managed_workspace(self.intent, observe, self.repair)
        self.assertIsNone(helper.converge_managed_workspace(self.intent, observe, self.repair))

        self.repair.assert_called_once_with(self.intent)

    def test_unknown_after_submission_still_reports_unresolved(self):
        self.repair.return_value = 'indeterminate'
        observe = Mock(side_effect=[self.previous, None])
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, 'outcome is unverified'):
                helper.converge_managed_workspace(self.intent, observe, self.repair)
        self.repair.assert_called_once_with(self.intent)

    def test_failed_durable_write_does_not_dispatch(self):
        with patch.object(helper, 'write_selection_intent', side_effect=OSError('sync failed')):
            with self.assertRaisesRegex(OSError, 'sync failed'):
                helper.converge_managed_workspace(self.intent, lambda: self.previous, self.repair)
        self.repair.assert_not_called()

    def test_caller_marker_does_not_override_the_committed_marker(self):
        supplied = {**self.intent, helper.RECOVERY_SUBMISSION_MARKER: True}
        self.assertFalse(helper.recovery_may_have_submitted(self.intent_path, supplied))
        helper.write_selection_intent(self.intent_path, supplied)
        supplied[helper.RECOVERY_SUBMISSION_MARKER] = False
        self.assertTrue(helper.recovery_may_have_submitted(self.intent_path, supplied))
        helper.write_selection_intent(self.intent_path, {**self.intent, helper.RECOVERY_SUBMISSION_MARKER: 'true'})
        with self.assertRaises(RuntimeError):
            helper.recovery_may_have_submitted(self.intent_path, supplied)

    def test_superseded_selection_prevents_repair(self):
        observe = Mock(side_effect=RuntimeError('Selection superseded before repair.'))
        with self.assertRaisesRegex(RuntimeError, 'Selection superseded before repair'):
            helper.converge_managed_workspace(self.intent, observe, self.repair)

        self.repair.assert_not_called()

    def test_superseded_selection_rejects_successful_repair(self):
        observe = Mock(side_effect=[self.previous, RuntimeError('Selection superseded during readback.')])
        with self.assertRaisesRegex(RuntimeError, 'Selection superseded during readback'):
            helper.converge_managed_workspace(self.intent, observe, self.repair)

        self.repair.assert_called_once_with(self.intent)
