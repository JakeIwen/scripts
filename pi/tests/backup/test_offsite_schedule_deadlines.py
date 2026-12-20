"""Protect against endless stalled transfers and recurring automatic Samba outages.

Synthetic counters, clocks and device commands, not real-world throughput or Mac handle behavior.
"""
import os
from unittest.mock import patch

from backup_locks import TIME_MACHINE
from offsite_repository import Commands, Interrupted, parse_line
from offsite_run import Backup
import offsite_schedule as schedule
import offsite_schedule_state as state
from pi.tests.backup.offsite_schedule_fixtures import ScheduledCase


class CaptureAndDeadlineTests(ScheduledCase):
    def test_busy_image_or_failed_identity_never_consumes_the_capture_week(self):
        self.only_due(TIME_MACHINE)
        before = self.ledger.read_bytes()
        self.f.state['handles'] = True
        self.f.save()
        self.ready(os.EX_TEMPFAIL)
        self.tick()
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertFalse(self.named('uplink'))
        self.assertFalse(self.named('restic'))
        self.f.state['handles'] = False
        self.f.state['repo_id'] = 'f' * 64
        self.f.save()
        self.ready()
        self.tick()
        self.assertEqual(self.progress()['sources'][TIME_MACHINE]['retry_at'], 0)
        self.assertEqual(self.progress()['last_reason'], state.Reason.FAILED)
        self.assertFalse(self.cfg.drain.exists())
        self.assertFalse(self.named('samba'))

    def test_image_reopened_during_remote_verification_is_not_reserved_or_closed(self):
        self.only_due(TIME_MACHINE)
        def change(commands, name, args):
            if name == 'restic' and 'cat' in args:
                self.f.reload()
                self.f.state['handles'] = True
                self.f.save()
        self.on_command = change
        self.tick()
        self.assertEqual(self.progress()['last_reason'], state.Reason.HANDLES)
        self.assertEqual(self.progress()['sources'][TIME_MACHINE]['retry_at'], 0)
        self.assertFalse(self.named('samba'))
        self.assertFalse(self.cfg.drain.exists())

    def test_hard_deadlines_suspend_only_tm_across_retries_and_explicit_reset_keeps_reservation(self):
        self.only_due(TIME_MACHINE)
        def expire(commands, name, args):
            if name == 'restic' and 'backup' in args:
                self.assertTrue(self.cfg.drain.is_file())
                self.assertEqual(self.progress()['sources'][TIME_MACHINE]['retry_at'], self.clock.time() + state.WEEK)
                self.clock.advance(schedule.TM_DEADLINE)
        self.on_command = expire
        self.tick()
        self.assertEqual(self.progress()['last_reason'], state.Reason.DEADLINE)
        self.assertFalse(self.cfg.drain.exists())
        progress = self.progress()
        self.assertEqual(progress['sources'][TIME_MACHINE]['tm_deadlines'], 1)
        self.assertEqual(progress['sources'][TIME_MACHINE]['retry_at'], self.clock.time() + 2 * 3600)
        self.clock.advance(state.TM_DEADLINE_GAP - 1)
        self.ready(os.EX_TEMPFAIL)
        self.clock.advance(1)
        self.only_due(TIME_MACHINE)
        self.tick()
        progress = self.progress()
        self.assertEqual(progress['last_reason'], state.Reason.EXHAUSTED)
        self.assertEqual(progress['sources'][TIME_MACHINE]['tm_deadlines'], 2)
        self.assertFalse(self.cfg.drain.exists())
        self.on_command = None
        # Success on a *different* source clears the global backoff, not the TM cap.
        self.clock.advance(state.WEEK)
        self.tick()
        progress = self.progress()
        self.assertEqual(progress['last_reason'], state.Reason.OK)
        self.assertEqual(progress['sources'][TIME_MACHINE]['tm_deadlines'], 2)
        self.assertNotIn(TIME_MACHINE, state.due_sources(progress, self.clock.time() + state.WEEK))
        with self.idle():
            schedule.reset_tm_deadlines(self.cfg)
        progress['sources'][TIME_MACHINE]['tm_deadlines'] = 0
        self.assertEqual(self.progress(), progress)

    def test_progressing_deadline_keeps_count_and_gives_mac_a_two_hour_gap(self):
        self.only_due(TIME_MACHINE)
        progress = self.progress()
        progress['sources'][TIME_MACHINE]['tm_deadlines'] = 1
        state.save_progress(self.cfg, self.opt, progress)

        def expire_after_transfer(_commands, name, args):
            if name == 'restic' and 'snapshots' in args:
                self.clock.advance(schedule.TM_DEADLINE)

        self.on_command = expire_after_transfer
        self.tick()
        now = self.clock.time()
        progress = self.progress()
        self.assertEqual(progress['last_reason'], state.Reason.DEADLINE)
        self.assertEqual(progress['sources'][TIME_MACHINE]['tm_deadlines'], 1)
        self.assertEqual(progress['next_at'], now + state.BACKOFF[0])
        self.assertEqual(progress['sources'][TIME_MACHINE]['retry_at'], now + 2 * 3600)
        self.assertEqual(state.due_sources(progress, now + 2 * 3600 - 1), [])
        self.assertEqual(state.due_sources(progress, now + 2 * 3600), [TIME_MACHINE])

    def test_network_stop_after_capture_releases_the_week_and_retries_after_one_minute(self):
        self.only_due(TIME_MACHINE)
        progress = self.progress()
        progress['failures'] = 2
        state.save_progress(self.cfg, self.opt, progress)

        def drop_peer(_commands, name, args):
            if name == 'restic' and 'backup' in args:
                self.assertTrue(self.cfg.drain.is_file())
                self.assertEqual(self.progress()['sources'][TIME_MACHINE]['retry_at'],
                                 self.clock.time() + state.WEEK)
                self.probes.peer['Online'] = False

        self.on_command = drop_peer
        self.tick()
        progress = self.progress()
        self.assertEqual((progress['last_reason'], progress['failures']), (state.Reason.NETWORK, 2))
        self.assertEqual(progress['next_at'], self.clock.time() + state.NETWORK_RETRY)
        self.assertEqual(progress['sources'][TIME_MACHINE]['retry_at'], 0)
        self.on_command = None
        self.probes.peer['Online'] = True
        self.clock.advance(state.NETWORK_RETRY - 1)
        self.ready(os.EX_TEMPFAIL)
        self.clock.advance(1)
        self.ready()
        self.tick()
        self.assertEqual(self.progress()['last_reason'], state.Reason.OK)

    def test_ignition_after_capture_releases_the_week_without_bumping_failures_or_network_stickiness(self):
        self.only_due(TIME_MACHINE)
        now = self.clock.time()
        progress = self.progress()
        state.begin(progress, 'borg', now)
        state.finish(progress, 'borg', now, state.Reason.NETWORK, prior_failures=3)
        state.save_progress(self.cfg, self.opt, progress)
        state.save_network(self.cfg, progress, 'borg', None, None)
        self.assertIsNotNone(state.load_network(self.cfg))
        self.clock.advance(state.NETWORK_RETRY)

        def turn_on_ignition(_commands, name, args):
            if name == 'restic' and 'backup' in args:
                self.assertTrue(self.cfg.drain.is_file())
                self.assertEqual(self.progress()['sources'][TIME_MACHINE]['retry_at'],
                                 self.clock.time() + state.WEEK)
                self.cfg.ignition.touch()

        self.on_command = turn_on_ignition
        self.tick()
        progress = self.progress()
        self.assertEqual((progress['last_reason'], progress['failures']), (state.Reason.IGNITION, 3))
        self.assertEqual(progress['next_at'], self.clock.time() + state.NETWORK_RETRY)
        self.assertEqual(progress['sources'][TIME_MACHINE]['retry_at'], 0)
        self.assertIsNone(state.load_network(self.cfg))
        self.assertFalse(self.cfg.drain.exists())
        self.on_command = None
        self.clock.advance(state.NETWORK_RETRY)
        self.ready(os.EX_TEMPFAIL)
        self.cfg.ignition.unlink()
        self.ready()

    def test_failed_transfer_after_capture_releases_the_week_but_keeps_backoff(self):
        self.only_due(TIME_MACHINE)
        self.f.state['backup_failure'] = True
        self.f.save()
        self.tick()
        progress = self.progress()
        self.assertEqual(progress['last_reason'], state.Reason.FAILED)
        self.assertEqual(progress['sources'][TIME_MACHINE]['retry_at'], 0)
        self.assertEqual(progress['next_at'], self.clock.time() + state.BACKOFF[0])
        self.assertEqual(state.due_sources(progress, progress['next_at'] - 1), [])
        self.assertEqual(state.due_sources(progress, progress['next_at']), [TIME_MACHINE])

    def test_failed_deferred_disk_release_does_not_mask_tm_deadlines(self):
        label = self.cfg.sources()[TIME_MACHINE].label
        mount = str(self.cfg.mount_root / label)

        def expire(_commands, name, args):
            if name == 'restic' and 'backup' in args:
                self.clock.advance(schedule.TM_DEADLINE)

        self.on_command = expire
        for count, reason in enumerate((state.Reason.DEADLINE, state.Reason.EXHAUSTED), 1):
            with self.subTest(deadline=count):
                self.only_due(TIME_MACHINE)
                self.f.reload()
                # Start each attempt unmounted so it owns the deferred release.
                self.f.state['mounts'].pop(mount, None)
                self.f.state['release_failure'] = label
                self.f.save()
                self.tick()
                self.assertEqual(self.f.calls().count(['mounts', 'release', label]), count)
                status = self.status()
                self.assertEqual(status['result'], 'interrupted')
                self.assertTrue(status['cleanup_errors'][0].startswith(f'{label}:'))
                progress = self.progress()
                self.assertEqual(progress['last_reason'], reason)
                self.assertEqual(progress['sources'][TIME_MACHINE]['tm_deadlines'], count)
                self.clock.advance(progress['sources'][TIME_MACHINE]['retry_at'] - self.clock.time())

        self.assertNotIn(TIME_MACHINE, state.due_sources(self.progress(), self.clock.time()))

    def test_successful_tm_receipt_clears_one_deadline_but_keeps_the_week(self):
        self.only_due(TIME_MACHINE)
        progress = self.progress()
        progress['sources'][TIME_MACHINE].update(tm_deadlines=1, attempt=self.clock.time() - state.WEEK,
                                                retry_at=self.clock.time())
        state.save_progress(self.cfg, self.opt, progress)
        self.tick()
        tm = self.progress()['sources'][TIME_MACHINE]
        self.assertEqual((tm['tm_deadlines'], tm['last_ok'], tm['retry_at']),
                         (0, self.clock.time(), self.clock.time() + state.WEEK))
        self.assertFalse(self.cfg.drain.exists())
        self.assertEqual(self.named('samba'), [('close', 'mbp2tbkup')])

    def test_no_progress_interrupts_a_live_child_and_releases_resources_without_a_receipt(self):
        self.only_due(TIME_MACHINE)
        marker = self.f.root / 'backup-started'
        self.f.state['hold_until'] = str(self.f.root / 'never-released')
        self.f.save()
        def clock():
            return schedule.NO_PROGRESS if marker.exists() else 0
        with patch.object(self.clock, 'monotonic', clock):
            self.tick()
        self.assertTrue(marker.exists())
        self.assertFalse(self.cfg.drain.exists())
        progress = self.progress()
        self.assertEqual(progress['last_reason'], state.Reason.STALLED)
        self.assertEqual(progress['sources'][TIME_MACHINE]['retry_at'], 0)
        self.assertEqual(progress['next_at'], self.clock.time() + state.BACKOFF[0])
        self.assertEqual(state.due_sources(progress, progress['next_at'] - 1), [])
        self.assertEqual(state.due_sources(progress, progress['next_at']), [TIME_MACHINE])
        self.assertEqual(progress['sources'][TIME_MACHINE]['tm_deadlines'], 0)
        self.assertIsNone(progress['sources'][TIME_MACHINE]['receipt'])
        self.assertFalse((self.f.root / 'receipt.json').exists())
        self.assertFalse(self.named('notify'))

    def test_deadline_also_covers_pre_and_post_transfer_work(self):
        for command in ('cat', 'dump'):
            with self.subTest(command=command):
                def expire(commands, name, args):
                    if name == 'restic' and command in args:
                        self.clock.advance(schedule.NO_PROGRESS)
                self.on_command = expire
                self.tick()
                self.assertEqual(self.progress()['last_reason'], state.Reason.STALLED)
                self.assertTrue(all(row['last_ok'] is None for row in self.progress()['sources'].values()))
                self.clock.advance(max(state.BACKOFF))
        self.assertFalse(self.named('notify'))

    def test_pause_ignition_and_term_win_over_a_deadline_and_latch(self):
        def inject(commands, name, args):
            if name == 'restic' and 'backup' in args:
                if cause == state.Reason.PAUSE:
                    self.pause()
                elif cause == state.Reason.IGNITION:
                    self.cfg.ignition.touch()
                else:
                    commands.cancelled = 'SIGTERM'
                self.clock.advance(schedule.NO_PROGRESS)
        self.on_command = inject
        for cause in (state.Reason.SIGNAL, state.Reason.IGNITION, state.Reason.PAUSE):
            with self.subTest(reason=cause):
                self.tick()
                self.assertEqual(self.progress()['last_reason'], cause)
                self.cfg.ignition.unlink(missing_ok=True)
                self.clock.advance(max(state.BACKOFF))
        self.assertFalse(self.named('notify'))

    def test_only_increasing_bytes_or_files_extend_idle_time_and_late_progress_cannot_revive_it(self):
        commands = Commands(self.cfg, self.f.locks())
        commands.schedule_guard = schedule.Attempt('exfat512', self.opt, self.progress())
        from offsite_remote import RemoteRepository
        backup = Backup(RemoteRepository(self.cfg, commands, self.f.label), ['exfat512'])
        backup.sampler = None

        def feed(text):
            backup.progress(text, parse_line(text))
        self.clock.advance(3500)
        feed('{"message_type":"status","bytes_done":2}')
        self.clock.advance(3500)
        feed('{"message_type":"status","files_done":1}')
        self.clock.advance(3500)
        for text in ('log noise', '{"message_type":"status"}',
                     '{"message_type":"status","bytes_done":1,"files_done":1}',
                     '{"message_type":"status","bytes_done":2,"files_done":1}'):
            feed(text)
        self.clock.advance(100)
        with self.assertRaises(Interrupted):
            feed('{"message_type":"status","files_done":3}')
        self.assertIn('no-progress', commands.stop_cause())

    def test_invalid_restic_progress_is_a_failure_not_a_heartbeat(self):
        self.f.state['progress_events'] = [{'message_type': 'status', 'files_done': True}]
        self.f.save()
        self.tick()
        self.assertEqual(self.progress()['last_reason'], state.Reason.FAILED)
        self.assertFalse(self.named('notify'))
