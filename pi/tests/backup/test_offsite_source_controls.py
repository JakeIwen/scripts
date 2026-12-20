"""Source-local intent, clock safety, dashboard isolation and operator recovery."""
import json
from unittest.mock import patch

from backup_locks import TIME_MACHINE
from offsite_control import ControlConflict, control_lock, save_control
from offsite_repository import durable_json
import offsite_schedule as schedule
import offsite_schedule_state as state
from pi.tests.backup.offsite_source_fixtures import SourceCase


class SourceControlsTests(SourceCase):
    def test_default_wire_is_read_only_independent_of_last_status_and_preserves_legacy(self):
        save_control(self.cfg, self.control(), sources=list(self.cfg.sources()))
        for target_kind, label in [('local', self.f.label), ('remote', 'foreign')]:
            durable_json(self.cfg.state / 'status.json', {'target_kind': target_kind, 'label': label})
            value = json.loads(self.cli('dashboard'))
            self.assertFalse(value['controls']['supported'])
            view = value['source_controls']
            self.assertEqual(view['label'], self.f.label)
            self.assertEqual(view['revision'], '0' * 32)
            self.assertEqual(set(view['plan']), set(state.ORDER))
            self.assertEqual(view['sources'], {name: {'paused_until': None, 'queued': False,
                                                      'not_before': None, 'suspended': False}
                                               for name in state.ORDER})
        self.assertFalse(self.intent.exists())

    def test_invalid_inputs_leave_state_and_other_sources_unchanged(self):
        view = self.source_status()
        for name, action, extra, code, overrides in [
            ('bogus', 'run-now', (), 2, {}),
            ('borg', 'discard', (), 2, {}),
            ('borg', 'pause', (), 1, {}),
            ('borg', 'run-now', ('--minutes', '30'), 1, {}),
            ('borg', 'pause', ('--minutes', '14'), 2, {}),
            ('borg', 'run-now', (), 1, {'label': 'wrong-label'}),
            ('borg', 'run-now', (), 1, {'view': {**view, 'revision': 'f' * 32}}),
            ('borg', 'run-now', (), 1, {'view': {**view, 'control_revision': 'f' * 32}}),
        ]:
            with self.subTest(name=name, action=action, extra=extra, overrides=overrides):
                if code == 2:
                    # argparse rejects malformed argv before the mutation handler.
                    with self.assertRaises(SystemExit) as failure:
                        self.edit(name, action, *extra, **overrides)
                    self.assertEqual(failure.exception.code, 2)
                else:
                    self.edit(name, action, *extra, expected=code, **overrides)
                self.assertEqual(self.source_status(), view)
                self.assertFalse(self.intent.exists())
        with control_lock(self.cfg):
            self.edit('borg', 'run-now', expected=1)
        self.assertFalse(self.intent.exists())

    def test_multi_selection_pause_refuses_but_outside_pause_and_queue_clear_work(self):
        save_control(self.cfg, self.control(), sources=['borg', TIME_MACHINE])
        before = self.source_status()
        self.assertIn('multi-source plan', self.edit('borg', 'pause', '--minutes', 'indefinite', expected=1))
        self.assertEqual(self.source_status(), before)
        self.edit('borg', 'run-now')
        self.edit('exfat512', 'run-now')
        self.edit('exfat512', 'pause', '--minutes', 'indefinite')
        views = self.source_status()
        self.assertTrue(views['sources']['borg']['queued'])
        self.assertFalse(views['sources']['exfat512']['queued'])
        self.assertEqual(views['sources']['exfat512']['paused_until'], state.INDEFINITE)
        self.assertEqual(views['control_revision'], before['control_revision'])
        self.edit('borg', 'resume')
        self.assertFalse(self.source_status()['sources']['borg']['queued'])
        self.assertEqual(self.source_status()['sources']['exfat512']['paused_until'], state.INDEFINITE)

    def test_timed_pause_needs_regular_sync_marker_and_survives_clock_rollback(self):
        save_control(self.cfg, self.control(), sources=['borg'])
        self.synchronized.unlink()
        self.edit('exfat512', 'pause', '--minutes', '15', expected=1)
        real_file = self.f.root / 'clock-marker'
        real_file.touch()
        self.synchronized.symlink_to(real_file)
        self.edit('exfat512', 'pause', '--minutes', '15', expected=1)
        self.assertFalse(self.intent.exists())
        self.synchronized.unlink()
        self.synchronized.mkdir()
        self.edit('exfat512', 'pause', '--minutes', '15', expected=1)
        self.synchronized.rmdir()
        self.synchronized.touch()
        self.clock.advance(1000)
        now = self.clock.time()
        self.edit('exfat512', 'pause', '--minutes', '15')
        until = now + 900
        self.clock.advance(-500)
        self.assertEqual(self.source_status()['sources']['exfat512']['paused_until'], until)
        self.clock.advance(1400)
        self.assertIsNone(self.source_status()['sources']['exfat512']['paused_until'])

    def test_global_pause_remains_available_and_legacy_resume_refuses_held_selection(self):
        save_control(self.cfg, self.control(), sources=['borg'])
        self.edit('borg', 'pause', '--minutes', 'indefinite')
        self.cli('pause', '--remote', '--label', self.f.label, '--revision', self.control()['revision'])
        self.assertTrue(self.source_status()['paused'])
        self.edit('exfat512', 'run-now', expected=1)
        with patch('offsite_remote.transport_config', side_effect=AssertionError('unexpected launch check')):
            text = self.cli('resume', '--remote', '--label', self.f.label, '--revision', self.control()['revision'],
                            expected=1)
        self.assertIn('source is held', text)
        self.edit('borg', 'resume')
        self.assertTrue(self.source_status()['paused'])
        self.assertIsNone(self.source_status()['sources']['borg']['paused_until'])

    def test_operator_disable_refuses_work_until_cleared_and_does_not_erase_intent(self):
        self.edit('borg', 'run-now')
        self.edit('exfat512', 'pause', '--minutes', 'indefinite')
        with self.idle(), self.assertRaises(ControlConflict):
            schedule.disable(self.cfg)
        self.edit('exfat512', 'resume')
        with self.idle(), self.assertRaises(ControlConflict):
            schedule.disable(self.cfg)
        self.edit('borg', 'resume')
        before = self.intent.read_bytes()
        with self.idle():
            schedule.disable(self.cfg)
        self.assertEqual(self.intent.read_bytes(), before)
        self.assertNotIn('source_controls', json.loads(self.cli('dashboard')))

    def test_invalid_intent_disables_only_source_controls_but_never_allows_remote_backup(self):
        save_control(self.cfg, self.control(), sources=['borg'])
        durable_json(self.cfg.state / 'status.json', {'target_kind': 'remote', 'label': self.f.label,
                                                      'control_revision': self.control()['revision']})
        self.edit('borg', 'pause', '--minutes', 'indefinite')
        intent = json.loads(self.intent.read_text())
        row = intent['sources']['borg']
        for corrupt in ({**intent, 'repo_id': 'f' * 64},
                        {**intent, 'sources': {**intent['sources'], 'borg': {**row, 'paused_until': True}}},
                        {**intent, 'sources': {**intent['sources'], 'borg': {
                            **row, 'paused_until': None, 'requested_after': state.NO_RECEIPT,
                            'priority_attempt': True}}}):
            with self.subTest(corrupt=corrupt):
                durable_json(self.intent, corrupt)
                broken = self.intent.read_bytes()
                view = json.loads(self.cli('dashboard'))
                self.assertNotIn('source_controls', view)
                self.assertTrue(view['controls']['supported'])
                self.ready(1)
                with self.idle():
                    schedule.disable(self.cfg)
                self.assertEqual(self.intent.read_bytes(), broken)
                self.cli('backup', '--remote', '--label', self.f.label, '--only', 'exfat512', expected=1)
                self.assertFalse(self.named('restic'))
                durable_json(self.cfg.state / state.SCHEDULE, self.opt)

    def test_disable_allows_invalid_progress_or_registration_without_erasing_valid_hold(self):
        self.edit('exfat512', 'pause', '--minutes', 'indefinite')
        before = self.intent.read_bytes()
        original_control = self.control()
        for corrupt_path, value in [(self.ledger, {}), (self.control_path, {**original_control, 'repo_id': 'f' * 64})]:
            with self.subTest(path=corrupt_path):
                durable_json(corrupt_path, value)
                self.assertNotIn('source_controls', json.loads(self.cli('dashboard')))
                with self.idle():
                    schedule.disable(self.cfg)
                self.assertEqual(self.intent.read_bytes(), before)
                text = self.cli('backup', '--remote', '--label', self.f.label, '--only', 'exfat512', expected=1)
                self.assertIn('source is held', text)
                durable_json(self.cfg.state / state.SCHEDULE, self.opt)
                self.ledger.unlink(missing_ok=True)
                durable_json(self.control_path, original_control)
        self.assertFalse(self.named('restic'))

    def test_manual_unheld_selection_does_not_clear_a_peer_hold(self):
        self.edit('exfat512', 'pause', '--minutes', 'indefinite')
        self.cli('backup', '--remote', '--label', self.f.label, '--only', 'exfat512', '--only', 'borg', expected=1)
        self.assertFalse(self.named('restic'))
        self.cli('backup', '--remote', '--label', self.f.label, '--only', 'movingparts')
        self.assertEqual(self.source_status()['sources']['exfat512']['paused_until'], state.INDEFINITE)
