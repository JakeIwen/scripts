"""A frozen attempt cannot use stale readiness, bypass a hold or count an incomplete upload.

Real command doubles, control, locks and receipt readback; no claim about a real NAS or uplink.
"""
from dataclasses import replace
import os
import sys
import time
from unittest.mock import patch

import backup_locks as locks
import backup_priority
import cloud_backup_requests
from offsite_config import BORG_REPOSITORY_LOCK
from offsite_control import save_control
from offsite_repository import Commands, durable_json
import offsite_schedule as schedule
import offsite_schedule_state as state
from offsite_unlimited import ROUTER_FLAG
from pi.tests.backup.offsite_schedule_fixtures import ScheduledCase
from pi.tests.backup.test_offsite_unlimited import ACTIVE_MEMBER, CONNECTING, DISCONNECTING, OFFLINE, ROUTER


class ScheduleAdmissionTests(ScheduledCase):
    def test_live_readiness_is_read_only_and_network_is_rechecked_before_any_nas_call(self):
        before = self.control_path.read_bytes()
        self.ready()
        self.assertEqual(self.named('uplink')[0], (ROUTER_FLAG,))
        self.assertFalse(self.named('restic'))
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.control_path.read_bytes(), before)
        self.probes.peer['Online'] = False
        self.assertIn('before-identity-verification:tailscale-status:peer-offline', self.ready(os.EX_TEMPFAIL))
        self.assertIn('network-refused', self.tick())
        self.assertFalse(self.named('restic'))
        self.assertFalse(self.named('notify'))
        self.assertEqual(self.status()['result'], 'interrupted')
        self.assertEqual(self.progress()['next_at'], self.clock.time() + state.BACKOFF[0])
        self.assertIsNone(self.progress()['sources']['exfat512']['last_ok'])

    def test_classified_offline_refusal_keeps_network_backoff(self):
        self.probes.probes.router = OFFLINE
        detail = '[before-identity-verification:uplink:clientwan-offline]'
        self.assertIn(detail, self.ready(os.EX_TEMPFAIL))
        self.assertEqual(self.named('uplink'), [(ROUTER_FLAG,)])
        result = self.tick()
        self.assertIn(detail, result)
        self.assertIn('network-refused', result)
        self.assertFalse(self.named('restic'))
        self.assertEqual(self.progress()['next_at'], self.clock.time() + state.BACKOFF[0])

    def test_readiness_only_retries_legacy_transition_shapes(self):
        def recover_on_second_sample(_commands, name, args):
            if (name, args) == ('uplink', (ROUTER_FLAG,)) and len(self.named('uplink')) == 2:
                self.probes.probes.router = ROUTER

        self.on_command = recover_on_second_sample
        for initial, members in ((DISCONNECTING, ('', ' unreachable\n', ' clientwan (67.5%)\n')),
                                 (CONNECTING, ('', ' clientwan (67.5%)\n'))):
            for member in members:
                with self.subTest(initial=initial, member=member):
                    self.calls.clear()
                    self.probes.probes.router = initial.replace(ACTIVE_MEMBER, member)
                    result = self.ready(os.EX_TEMPFAIL)
                    self.assertIn('scheduled skip', result)
                    self.assertIn('before-identity-verification:uplink:clientwan-disconnecting', result)
                    self.assertEqual(self.named('uplink'), [(ROUTER_FLAG,)])
                    self.assertFalse(self.named('restic'))
        for initial in (DISCONNECTING, CONNECTING, CONNECTING.replace(ACTIVE_MEMBER, ' unreachable\n')):
            with self.subTest(control=initial):
                self.calls.clear()
                self.probes.probes.router = initial
                self.ready()
                self.assertEqual(self.named('uplink')[:2], [(ROUTER_FLAG,)] * 2)
                self.assertFalse(self.named('restic'))

    def test_advisory_supervisor_clock_jump_does_not_start_a_second_pass(self):
        self.cfg.commands['stall'] = sys.executable

        def jump(commands, name, args):
            if name == 'uplink':
                self.clock.advance(schedule.ADVISORY_BUDGET + 1)
                Commands.execute(commands, 'stall', '-c', 'raise SystemExit(99)', accept=(0,))

        self.on_command = jump
        with patch('offsite_repository.time', self.clock):
            self.assertIn('uplink:timeout', self.ready(os.EX_TEMPFAIL))
        self.assertEqual(self.named('uplink'), [(ROUTER_FLAG,)])
        self.assertFalse(self.ledger.exists())

    def test_advisory_caps_a_second_pass_helper_to_the_remaining_shared_budget(self):
        self.cfg.commands['stall'] = sys.executable
        budget = 8

        def stall(commands, name, args):
            if name != 'uplink':
                return
            timeout = 0.15 if len(self.named('uplink')) == 1 else 120
            Commands.execute(commands, 'stall', '-c', 'import time; time.sleep(120)', accept=(0,),
                             input_text='e' * (256 * 1024), timeout=timeout)

        self.on_command = stall
        started = time.monotonic()
        with patch.object(schedule, 'ADVISORY_BUDGET', budget):
            self.assertIn('uplink:timeout', self.ready(os.EX_TEMPFAIL))
        self.assertLess(time.monotonic() - started, budget + 6)
        self.assertEqual(self.named('uplink'), [(ROUTER_FLAG,), (ROUTER_FLAG,)])
        self.assertFalse(self.ledger.exists())

    def test_admission_distinguishes_ineligibility_from_invalid_state(self):
        self.cli('schedule-ready', expected=os.EX_TEMPFAIL)  # job-offsite held
        self.cfg.ignition.touch()
        self.ready(os.EX_TEMPFAIL)
        self.tick()
        self.cfg.ignition.unlink()
        self.synchronized.unlink()
        self.ready(os.EX_TEMPFAIL)
        self.tick()
        self.synchronized.touch()
        with patch.object(self, 'cfg', replace(self.cfg, owner=self.cfg.owner + 1)):
            self.ready(1)
        self.pause()
        self.ready(os.EX_TEMPFAIL)
        self.tick()
        self.assertTrue(self.control()['paused'])
        self.control_path.unlink()
        self.ready(1)
        self.tick(1)
        self.assertFalse(self.ledger.exists())
        self.assertFalse(self.calls)

    def test_slot_and_priority_are_checked_live_and_under_frozen_admission(self):
        with locks.held(locks.LockClass.CLOUD, locks.CLOUD_SLOT):
            self.ready(os.EX_TEMPFAIL)
            self.tick()
        for mode, job in self.jobs.items():
            with self.subTest(job=mode):
                cloud_backup_requests.request(job.directory)
                self.ready(os.EX_TEMPFAIL)
                self.tick()
                (job.directory / 'backup-now.json').unlink()
                durable_json(self.priority / 'priority.json', {'version': 1, 'mode': mode,
                             'generation': None, 'requested_at': self.clock.time(), 'previous_success_at': 0})
                self.ready(os.EX_TEMPFAIL)
                self.tick()
                (self.priority / 'priority.json').unlink()
        self.assertFalse(self.ledger.exists())
        self.assertFalse(self.calls)

    def test_borg_overnight_and_two_hours_before_yields_without_waiting(self):
        self.window.update({'disk.start': 23, 'disk.end': 3})
        self.only_due('borg')
        before = self.ledger.read_bytes()
        for hour in (21, 22, 23, 0, 1, 2):
            self.clock.hour = hour
            self.ready(os.EX_TEMPFAIL)
            self.tick()
        self.clock.hour = 3
        with locks.held(locks.LockClass.DATA, BORG_REPOSITORY_LOCK):
            self.ready(os.EX_TEMPFAIL)
            self.tick()
        self.assertEqual(self.ledger.read_bytes(), before)
        self.ready()
        self.clock.hour = 20
        self.ready()

    def test_borg_yields_if_the_local_window_approaches_during_a_transfer(self):
        self.only_due('borg')
        def enter_window(commands, name, args):
            if name == 'restic' and 'backup' in args:
                self.clock.hour = self.window['disk.start'] - 2
        self.on_command = enter_window
        self.tick()
        self.assertEqual(self.progress()['last_reason'], state.Reason.WINDOW)
        self.assertIsNone(self.progress()['sources']['borg']['receipt'])
        with locks.held(locks.LockClass.DATA, BORG_REPOSITORY_LOCK):
            self.assertEqual(self.status()['result'], 'interrupted')

    def test_blocked_candidates_yield_to_a_later_due_source_without_reserving_tm(self):
        self.cfg.drain.write_text('foreign gate')
        self.clock.hour = 3
        with locks.held(locks.LockClass.DISK, 'EXFAT512'):
            self.ready()
            self.tick()
        self.assertEqual(self.control()['sources'], ['movingparts'])
        self.assertEqual(self.cfg.drain.read_text(), 'foreign gate')
        self.assertEqual(self.progress()['sources']['time-machine']['retry_at'], 0)
        self.assertFalse(self.named('samba'))

    def queue_borg_retry(self):
        progress = self.progress()
        now = self.clock.time()
        state.begin(progress, 'borg', now)
        state.finish(progress, 'borg', now, state.Reason.NETWORK)
        state.save_progress(self.cfg, self.opt, progress)
        self.clock.advance(state.BACKOFF[0])
        self.assertEqual(state.due_sources(self.progress(), self.clock.time())[0], 'borg')

    def assert_borg_retry_falls_through_to_one_exfat_attempt(self):
        self.ready()
        self.tick()
        self.assertEqual(self.control()['sources'], ['exfat512'])
        self.assertEqual(self.progress()['sources']['exfat512']['last_ok'], self.clock.time())
        self.assertLess(self.progress()['sources']['borg']['attempt'], self.clock.time())
        self.assertEqual(sum('backup' in args and '--stdin' not in args for args in self.named('restic')), 1)

    def test_borg_retry_in_local_window_falls_through_in_the_same_tick(self):
        self.queue_borg_retry()
        self.clock.hour = self.window['disk.start']
        self.assert_borg_retry_falls_through_to_one_exfat_attempt()

    def test_borg_retry_with_busy_repository_falls_through_in_the_same_tick(self):
        self.queue_borg_retry()
        with locks.held(locks.LockClass.DATA, BORG_REPOSITORY_LOCK):
            self.assert_borg_retry_falls_through_to_one_exfat_attempt()

    def test_pending_request_mid_transfer_yields_and_releases_cloud_slot(self):
        def change(commands, name, args):
            if name == 'restic' and 'backup' in args:
                cloud_backup_requests.request(self.jobs[backup_priority.PriorityMode.PI].directory)
        self.on_command = change
        self.assertIn('cloud-priority', self.tick())
        self.assertIsNone(self.progress()['sources']['exfat512']['last_ok'])
        self.assertFalse(self.named('notify'))
        with locks.held(locks.LockClass.CLOUD, locks.CLOUD_SLOT):
            self.assertEqual(self.status()['result'], 'interrupted')

    def test_pause_after_receipt_write_prevents_promotion_and_survives_more_ticks(self):
        def change(commands, name, args):
            if name == 'restic' and 'dump' in args:
                self.pause()
        self.on_command = change
        self.assertIn('paused', self.tick())
        self.assertIsNone(self.progress()['sources']['exfat512']['receipt'])
        self.assertTrue((self.f.root / 'receipt.json').exists())
        self.assertTrue(self.control()['paused'])
        self.clock.advance(state.WEEK)
        before = self.control_path.read_bytes(), self.ledger.read_bytes()
        self.tick()
        self.assertEqual(before, (self.control_path.read_bytes(), self.ledger.read_bytes()))
        self.assertFalse(self.named('notify'))

    def test_admission_race_does_not_overwrite_a_new_hold_or_its_plan(self):
        original = schedule.admit_backup
        def pause_then_admit(*args, **kwargs):
            self.pause()
            return original(*args, **kwargs)
        with patch.object(schedule, 'admit_backup', pause_then_admit):
            self.tick()
        self.assertTrue(self.control()['paused'])
        self.assertEqual(self.control()['sources'], list(self.cfg.sources()))
        self.assertFalse(self.ledger.exists())
        self.assertFalse(self.calls)

    def test_readback_failure_retries_the_same_source_and_verified_success_resets_backoff(self):
        self.probes.after_probe = lambda row: self.probes.peer.update(Online=False) if (
            (self.f.root / 'receipt.json').exists()) else None
        self.tick()
        self.assertEqual(self.progress()['last_reason'], state.Reason.NETWORK)
        self.assertFalse(self.named('notify'))
        self.assertIsNone(self.progress()['sources']['exfat512']['last_ok'])
        self.clock.advance(state.BACKOFF[0])
        self.probes.after_probe = None
        self.probes.peer['Online'] = True
        self.tick()
        self.assertEqual(self.status()['result'], 'ok')
        self.assertEqual(self.control()['sources'], ['exfat512'])
        progress = self.progress()
        self.assertEqual(progress['sources']['exfat512']['receipt'], 'd' * 64)
        self.assertEqual(progress['sources']['exfat512']['last_ok'], self.clock.time())
        self.assertEqual((progress['failures'], progress['next_at']), (0, self.clock.time() + state.TICK))
        self.assertEqual(len(self.named('notify')), 1)
        self.assertEqual(self.named('notify')[0][2], 'default')
        self.assertTrue(any('dump' in args for args in self.named('restic')))
        self.assertTrue(all(args for args in self.named('uplink')))

    def test_failed_provisional_or_completion_write_is_not_a_handled_tick(self):
        with patch.object(state, 'durable_json', side_effect=OSError('broken')):
            self.tick(1)
        self.assertFalse(self.named('restic'))
        writes = []
        def fail_final(path, value):
            writes.append(path)
            if len(writes) > 1:
                raise OSError('no space left')
            durable_json(path, value)
        with patch.object(state, 'durable_json', fail_final):
            self.tick(1)
        self.assertEqual(self.progress()['last_reason'], state.Reason.STARTED)
        self.assertIsNone(self.progress()['sources']['exfat512']['last_ok'])
        self.assertFalse(self.named('notify'))
        self.ready(os.EX_TEMPFAIL)

    def test_manual_resume_and_backup_cannot_use_normal_admission_while_enabled(self):
        self.probes.policy['policy']['mode']['value'] = 'force-unmetered'
        common = ('--remote', '--label', self.f.label)
        self.cli('backup', *common, '--only', 'exfat512', expected=143)
        held = self.pause()
        self.cli('resume-run', *common, '--revision', held['revision'], expected=143)
        self.assertEqual(self.control(), held)
        self.assertFalse(self.named('restic'))
        self.assertFalse(self.ledger.exists())
        save_control(self.cfg, held, paused=False)
        with self.idle():
            schedule.disable(self.cfg)
        self.cli('backup', *common, '--only', 'exfat512')
        self.assertEqual(self.status()['result'], 'ok')
        self.assertFalse(self.ledger.exists())

    def test_malformed_or_mismatched_pin_fails_closed_even_for_manual_upload(self):
        for row in ({**self.opt, 'enabled': 0}, {**self.opt, 'repo_id': 'f' * 64}, None):
            durable_json(self.cfg.state / state.SCHEDULE, row)
            self.cli('backup', '--remote', '--label', self.f.label, '--only', 'borg', expected=1)
            self.ready(1)
            self.tick(1)
        self.assertFalse(self.calls)
