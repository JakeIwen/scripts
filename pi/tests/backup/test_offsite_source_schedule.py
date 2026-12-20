"""Queued work bypasses only cadence; fixtures exercise real scheduler control flow."""
import json
import os
from unittest.mock import patch

from backup_locks import TIME_MACHINE
from offsite_control import SOURCE_PAUSE_CAUSE, save_control
import offsite_schedule as schedule
import offsite_schedule_state as state
from pi.tests.backup.offsite_source_fixtures import SourceCase


class SourceSchedulingTests(SourceCase):
    def test_queue_coalesces_waits_for_retry_floor_and_requires_verified_receipt(self):
        self.only_due(TIME_MACHINE)
        self.edit(TIME_MACHINE, 'pause', '--minutes', 'indefinite')
        progress = self.progress()
        progress['next_at'] = self.clock.time() + 600
        state.save_progress(self.cfg, self.opt, progress)
        self.stamp.touch()
        ack = json.loads(self.edit('exfat512', 'run-now'))
        self.assertEqual(ack, {'ok': True, 'action': 'run-now', 'source': 'exfat512'})
        self.assertFalse(self.stamp.exists())
        baseline = progress['sources']['exfat512']['receipt']
        self.edit('exfat512', 'run-now')
        self.assertEqual(json.loads(self.intent.read_text())['sources']['exfat512']['requested_after'], baseline)
        view = self.source_status()['sources']['exfat512']
        self.assertTrue(view['queued'])
        self.assertEqual(view['not_before'], progress['next_at'])
        self.ready(os.EX_TEMPFAIL)
        self.tick()
        self.assertFalse(self.named('restic'))
        intent_bytes = self.intent.read_bytes()
        self.clock.advance(600)
        self.f.state['backup_failure'] = True
        self.f.save()
        self.tick()
        self.assertTrue(self.source_status()['sources']['exfat512']['queued'])
        self.assertEqual(self.progress()['sources']['exfat512']['receipt'], baseline)
        self.f.reload()
        self.f.state['backup_failure'] = False
        self.f.save()
        self.clock.advance(state.BACKOFF[0])
        self.tick()
        self.assertEqual(self.progress()['last_reason'], state.Reason.OK)
        self.assertNotEqual(self.progress()['sources']['exfat512']['receipt'], baseline)
        self.assertEqual(self.intent.read_bytes(), intent_bytes)
        self.assertFalse(self.source_status()['sources']['exfat512']['queued'])
        self.clock.advance(state.TICK)
        self.ready(os.EX_TEMPFAIL)

    def test_pending_time_machine_leaves_crash_deadline_and_suspension_in_force(self):
        self.only_due(TIME_MACHINE)
        self.tick()
        tm = self.progress()['sources'][TIME_MACHINE]
        self.assertEqual(tm['attempt'], tm['last_ok'])  # The fixture's success took zero wall-clock seconds.
        self.edit(TIME_MACHINE, 'run-now')
        self.ready(os.EX_TEMPFAIL)
        self.clock.advance(state.TICK)
        self.ready()
        progress = self.progress()
        for mode in ('later crash', 'deadline', 'exhaustion', 'ambiguous equal-second attempt'):
            with self.subTest(mode=mode):
                candidate = {**progress, 'sources': {**progress['sources'], TIME_MACHINE: dict(tm)}}
                row = candidate['sources'][TIME_MACHINE]
                if mode in ('later crash', 'ambiguous equal-second attempt'):
                    candidate['last_reason'] = state.Reason.STARTED
                    if mode == 'later crash':
                        row.update(attempt=self.clock.time(), retry_at=self.clock.time() + state.WEEK)
                elif mode == 'deadline':
                    candidate['last_reason'] = state.Reason.DEADLINE
                    row.update(attempt=self.clock.time(), tm_deadlines=1,
                               retry_at=self.clock.time() + state.TM_DEADLINE_GAP)
                else:
                    candidate['last_reason'] = state.Reason.EXHAUSTED
                    row.update(tm_deadlines=state.TM_LIMIT, retry_at=0)
                state.save_progress(self.cfg, self.opt, candidate)
                self.ready(os.EX_TEMPFAIL)
                view = self.source_status()['sources'][TIME_MACHINE]
                self.assertTrue(view['queued'])
                self.assertEqual(view['suspended'], mode == 'exhaustion')

    def test_queue_does_not_bypass_time_machine_handles_or_unlimited_admission(self):
        self.only_due(TIME_MACHINE)
        self.tick()
        self.edit(TIME_MACHINE, 'run-now')
        self.clock.advance(state.TICK)
        before = self.ledger.read_bytes()
        self.f.reload()
        self.f.state['handles'] = True
        self.f.save()
        self.ready(os.EX_TEMPFAIL)
        self.tick()
        self.assertEqual(self.ledger.read_bytes(), before)
        self.f.state['handles'] = False
        self.f.save()
        self.probes.peer['Online'] = False
        self.ready(os.EX_TEMPFAIL)
        self.tick()
        self.assertEqual(self.progress()['last_reason'], state.Reason.NETWORK)
        self.assertTrue(self.source_status()['sources'][TIME_MACHINE]['queued'])
        self.assertFalse(self.cfg.drain.exists())

    def test_rank_keeps_time_machine_first_then_new_request_before_ordinary(self):
        self.edit('movingparts', 'run-now')
        self.tick()
        self.assertIsNotNone(self.progress()['sources'][TIME_MACHINE]['receipt'])
        self.assertIsNone(self.progress()['sources']['movingparts']['receipt'])
        self.clock.advance(state.TICK)
        self.tick()
        self.assertIsNotNone(self.progress()['sources']['movingparts']['receipt'])
        self.assertIsNone(self.progress()['sources']['exfat512']['receipt'])

    def test_two_failing_requests_return_to_rotation_even_after_repeated_run_now(self):
        self.only_due('borg')
        requested = ('exfat512', 'movingparts')
        progress = self.progress()
        for name in requested:
            progress['sources'][name]['attempt'] = self.clock.time() - 1
        state.save_progress(self.cfg, self.opt, progress)
        for name in requested:
            self.edit(name, 'run-now')

        self.f.state['backup_failure'] = True
        self.f.save()
        for name in requested:
            self.tick()
            progress = self.progress()
            self.assertEqual(self.control()['sources'], [name])
            self.assertEqual(progress['last_reason'], state.Reason.FAILED)
            self.clock.advance(progress['next_at'] - self.clock.time())

        for name in requested:
            self.edit(name, 'run-now')
            self.assertTrue(self.source_status()['sources'][name]['queued'])
        self.f.reload()
        self.f.state['backup_failure'] = False
        self.f.save()
        self.tick()
        self.assertIsNotNone(self.progress()['sources']['borg']['receipt'])
        for name in requested:
            self.assertTrue(self.source_status()['sources'][name]['queued'])
            self.clock.advance(state.TICK)
            self.tick()
            self.assertEqual(self.control()['sources'], [name])
            self.assertEqual(self.progress()['last_reason'], state.Reason.OK)
            self.assertFalse(self.source_status()['sources'][name]['queued'])

    def test_edit_after_source_selection_refuses_frozen_admission_without_attempt(self):
        self.only_due('exfat512')
        before = self.ledger.read_bytes()
        revision = self.control()['revision']
        original = schedule.admit_backup

        def admit(repo, selected, **expected):
            # A peer edit changes only the source CAS revision, not the worker's.
            self.edit('movingparts', 'pause', '--minutes', 'indefinite')
            return original(repo, selected, **expected)

        with patch.object(schedule, 'admit_backup', side_effect=admit):
            self.assertIn('control changed', self.tick())
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertEqual(self.control()['revision'], revision)
        self.assertFalse(self.named('restic'))
        self.tick()
        self.assertEqual(self.progress()['last_reason'], state.Reason.OK)

    def test_pause_of_running_singleton_is_cooperative_and_cleanup_failure_retains_backoff(self):
        for fail_release in (False, True):
            with self.subTest(fail_release=fail_release):
                self.only_due(TIME_MACHINE)
                self.edit(TIME_MACHINE, 'run-now')
                progress = self.progress()
                progress['failures'] = 2
                state.save_progress(self.cfg, self.opt, progress)
                label = self.cfg.sources()[TIME_MACHINE].label
                self.f.reload()
                self.f.state['mounts'].pop(str(self.cfg.mount_root / label), None)
                if fail_release:
                    self.f.state['release_failure'] = label
                self.f.save()

                def stop(_commands, name, args):
                    if name == 'restic' and 'backup' in args:
                        self.assertTrue(self.cfg.drain.is_file())
                        self.assertTrue(self.source_status()['sources'][TIME_MACHINE]['queued'])
                        revision = self.control()['revision']
                        self.edit(TIME_MACHINE, 'pause', '--minutes', 'indefinite')
                        self.assertNotEqual(self.control()['revision'], revision)

                self.on_command = stop
                self.tick()
                self.assertFalse(self.control()['paused'])
                self.assertFalse(self.cfg.drain.exists())
                self.assertEqual(self.status()['cause'], SOURCE_PAUSE_CAUSE)
                self.assertFalse(self.source_status()['sources'][TIME_MACHINE]['queued'])
                progress = self.progress()
                expected = ((state.Reason.FAILED, 3, state.BACKOFF[2]) if fail_release else
                            (state.Reason.PAUSE, 2, state.NETWORK_RETRY))
                self.assertEqual((progress['last_reason'], progress['failures'],
                                  progress['next_at'] - self.clock.time()), expected)
                self.edit(TIME_MACHINE, 'resume')
                self.clock.advance(expected[2])

    def test_legacy_resume_rechecks_hold_under_final_lock_after_remote_preflight(self):
        save_control(self.cfg, self.control(), sources=['exfat512'])
        self.clock.advance(900)
        self.edit('exfat512', 'pause', '--minutes', '15')
        held = self.pause()
        self.clock.advance(900)

        def verify(_repo):
            self.clock.advance(-1)  # The existing hold becomes active again without a revision change.

        with patch('offsite_remote.RemoteRepository.verify', autospec=True, side_effect=verify) as check:
            result = self.cli('resume-run', '--remote', '--label', self.f.label, '--revision', held['revision'], expected=1)
            check.assert_called_once()
        self.assertIn('source is held', result)
        self.assertEqual(self.control(), held)
        self.assertFalse(self.named('restic'))
