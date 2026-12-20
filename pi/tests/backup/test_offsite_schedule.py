"""A frozen attempt cannot use stale readiness, bypass a hold or count an incomplete upload.

Real command doubles, control, locks and receipt readback; no claim about a real NAS or uplink.
"""
import ast
from copy import deepcopy
from dataclasses import replace
import inspect
import json
import os
import sys
import textwrap
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import backup_locks as locks
import backup_priority
import cloud_backup_requests
from offsite_config import BORG_REPOSITORY_LOCK, Result
from offsite_control import save_control
import offsite_remote as remote
from offsite_repository import Commands, durable_json
import offsite_schedule as schedule
import offsite_schedule_state as state
from offsite_unlimited import ProbeReason, ROUTER_FLAG
from pi.tests.backup.offsite_schedule_fixtures import ScheduledCase
from pi.tests.backup.offsite_unlimited_fixtures import ACTIVE_MEMBER, ANTENNA, CONNECTING, DISCONNECTING, METERED, OFFLINE, PIN, ROUTER, mixed_metered_rows


def literal_tokens(function):
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    strings = {node.value.strip(':]') for node in ast.walk(tree) if isinstance(node, ast.Constant)
               and isinstance(node.value, str)}
    return {value for value in strings if value.count(':') == 1
            and all(part.isalpha() for part in value.replace('-', '').split(':'))}


class RefusalInventoryTests(unittest.TestCase):
    def test_all_guard_tokens_have_an_explicit_scheduler_classification(self):
        guard = remote.RemoteRepository._admission_refusal
        stages = set(remote.ADMISSION_TIMEOUTS)
        fixed = literal_tokens(guard) | literal_tokens(remote.metered_refusal) | literal_tokens(remote.route_refusal)
        fixed |= literal_tokens(remote.RemoteRepository.network_guard) | literal_tokens(
            remote.RemoteRepository._bounded_admission_refusal)
        collected = {(raw.split(':')[0], raw.split(':')[1]) for raw in fixed}
        # Also inventory the guard's two stage/failure assignments and the per-stage exception vocabulary.
        tree = ast.parse('\n'.join(textwrap.dedent(inspect.getsource(function))
                                   for function in (guard, remote.RemoteRepository._strict_uplink)))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            pair = next((target for target in node.targets if isinstance(target, ast.Tuple)
                         and [name.id for name in target.elts if isinstance(name, ast.Name)] == ['stage', 'failure']), None)
            if pair and isinstance(node.value, ast.Tuple):
                stage, reason = ast.literal_eval(node.value)
                if reason is not None:
                    collected.add((stage, reason))
        collected.add(('registration', 'reread-failed'))
        collected |= {(stage, token) for stage in stages for token in
                      (*remote.COMMAND_ERRORS.values(), 'invalid-response')
                      if (stage, token) != ('tailscale-ping', 'exit')}
        collected |= {('uplink', item.value) for item in ProbeReason if item not in remote.ANTENNA_COMMAND_ERRORS}
        collected |= {('metered', token) for token in (*remote.METERED_DENIAL_REASONS.values(), 'denied')}
        collected |= {('tailscale-status', token) for token in literal_words(remote.tailscale_status_reason)}

        network = {
            'uplink': 'timeout stale-evidence clientwan-disconnecting clientwan-offline policy-rejected '
                      'local-route-failed router-ssh-timeout router-ssh-failed metered-uplink uplink-offline',
            'metered': 'timeout stale-evidence incomplete-default-policy uplink-offline identity-unknown '
                       'policy-hold incomplete-evidence router-unreachable',
            'metered-status': 'timeout changed',
            'tailscale-status': 'timeout backend-not-running peer-missing peer-offline self-offline self-and-peer-offline',
            'tailscale-ping': 'timeout',
            'route': 'timeout wrong-device',
            'antenna': 'timeout',
        }
        faults = {stage: 'os-error other-command-error invalid-response' for stage in network}
        for stage in set(network) - {'tailscale-ping'}:
            faults[stage] += ' exit'
        faults.update(uplink=faults['uplink'] + ' remote-query-failed',
                      metered=faults['metered'] + ' denied incomplete-evidence-or-invalid-policy',
                      **{'tailscale-status': faults['tailscale-status'] + ' peer-duplicate'},
                      transport='reread-failed changed timeout', registration='reread-failed changed',
                      password='check-failed', schedule='reread-failed changed', advisory='timeout')
        attempted = schedule.Attempt('borg', {}, {'failures': 0, 'sources': {'borg': {'attempt': None}}})
        classifications = {}
        for reasons, outcome in ((network, state.Reason.NETWORK), (faults, state.Reason.FAILED)):
            for stage, tokens in reasons.items():
                for token in tokens.split():
                    self.assertNotIn((stage, token), classifications)
                    classifications[stage, token] = outcome
                    with self.subTest(stage=stage, token=token), patch('builtins.print'):
                        cause = f'{remote.ADMISSION_REFUSAL} [after-identity-verification:{stage}:{token}]'
                        backup = SimpleNamespace(state={'result': Result.INTERRUPTED, 'cause': cause})
                        self.assertEqual(attempted.outcome(backup, 1), outcome)
        self.assertEqual(collected, set(classifications))


def literal_words(function):
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    return {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)
            and isinstance(node.value, str) and '-' in node.value and node.value.replace('-', '').isalpha()}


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
        self.assertEqual(self.progress()['next_at'], self.clock.time() + state.NETWORK_RETRY)
        self.assertIsNone(self.progress()['sources'][locks.TIME_MACHINE]['last_ok'])

    def test_classified_offline_refusal_uses_network_floor(self):
        self.probes.probes.router = OFFLINE
        detail = '[before-identity-verification:uplink:clientwan-offline]'
        self.assertIn(detail, self.ready(os.EX_TEMPFAIL))
        self.assertEqual(self.named('uplink').count((ROUTER_FLAG,)), 1)
        result = self.tick()
        self.assertIn(detail, result)
        self.assertIn('network-refused', result)
        self.assertFalse(self.named('restic'))
        self.assertEqual(self.progress()['next_at'], self.clock.time() + state.NETWORK_RETRY)

    def test_real_refusal_scenarios_classify_before_attempt_bookkeeping(self):
        probes = self.probes
        for stage, token, network, router, antenna, online, policy_override in (
            ('uplink', 'clientwan-disconnecting', True, DISCONNECTING, ANTENNA, True, False),
            ('uplink', 'clientwan-offline', True, OFFLINE, ANTENNA, True, False),
            ('uplink', 'metered-uplink', True, ROUTER.replace('starwan {"up":false}', 'starwan {"up":true}'),
             ANTENNA, True, False),
            ('uplink', 'policy-rejected', True, 'malformed router report', ANTENNA, True, False),
            ('metered-status', 'invalid-response', False, ROUTER, ANTENNA, True, True),
            ('antenna', 'exit', False, ROUTER, ANTENNA.replace('Not-Associated', '02:11:22:33:44:55'), True, False),
            ('tailscale-status', 'peer-offline', True, ROUTER, ANTENNA, False, False),
        ):
            with self.subTest(stage=stage, token=token, router=router[:24]):
                self.calls.clear()
                self.ledger.unlink(missing_ok=True)
                probes.probes.router, probes.probes.antenna = router, antenna
                probes.peer['Online'] = online
                good_policy = deepcopy(probes.policy)
                if policy_override:
                    probes.policy['policy']['exempt'].append(remote.REMOTE_CONSUMER)
                try:
                    with patch.object(remote, '_write_diagnostics') as diagnostics:
                        log = self.tick()
                finally:
                    probes.policy = good_policy
                self.assertIn(f'scheduled admission refused [before-identity-verification:{stage}:{token}]', log)
                if 'starwan {"up":true}' in router:
                    diagnostics.assert_called_once_with(['offsite: router policy check failed: starwan-up'])
                self.assertFalse(self.named('restic'))
                progress = self.progress()
                reason, delay = (state.Reason.NETWORK, state.NETWORK_RETRY) if network else (
                    state.Reason.FAILED, state.BACKOFF[0])
                self.assertEqual((progress['last_reason'], progress['failures'], progress['next_at']),
                                 (reason, 0 if network else 1, self.clock.time() + delay))
                self.clock.advance(1)

    def test_metered_selection_wins_over_offline_in_either_order_with_one_minute_floor(self):
        self.probes.policy['config']['metered_ssids'] = [METERED]
        self.probes.admit = {'allowed': False, 'reason': 'selected uplink is not online'}
        for router in mixed_metered_rows():
            with self.subTest(router=router):
                self.calls.clear()
                self.ledger.unlink(missing_ok=True)
                self.probes.probes.router = router
                self.assertIn('before-identity-verification:uplink:metered-uplink', self.ready(os.EX_TEMPFAIL))
                self.assertIn('before-identity-verification:uplink:metered-uplink', self.tick())
                self.assertEqual(self.named('metered'), [('status', '--json')] * 2)
                self.assertFalse(self.named('restic'))
                self.assertEqual(state.NETWORK_RETRY, 60)
                progress = self.progress()
                self.assertEqual((progress['last_reason'], progress['failures'], progress['next_at']),
                                 (state.Reason.NETWORK, 0, self.clock.time() + 60))
                self.clock.advance(60)

    def test_inner_antenna_timeout_and_changed_metered_list_have_the_network_floor(self):
        for token, timed_out in (('antenna:timeout', 'antenna'), ('metered-status:changed', None)):
            with self.subTest(token=token):
                self.ledger.unlink(missing_ok=True)
                self.calls.clear()
                self.probes.probes.timed_out = timed_out
                self.probes.policy['config']['metered_ssids'] = []

                def edit_list(_commands, name, _args):
                    if name == 'route':
                        self.probes.policy['config']['metered_ssids'] = [METERED]

                self.on_command = edit_list
                self.assertIn(f'scheduled admission refused [before-identity-verification:{token}]', self.tick())
                self.assertFalse(self.named('restic'))
                progress = self.progress()
                self.assertEqual((progress['last_reason'], progress['failures'], progress['next_at']),
                                 (state.Reason.NETWORK, 0, self.clock.time() + 60))
                self.clock.advance(60)

    def test_valid_legacy_pin_is_rollback_metadata_not_an_admission_gate(self):
        path = self.cfg.state / state.SCHEDULE
        previous = path.read_bytes()
        self.probes.probes.router = ROUTER.replace(PIN, 'another-unmetered-ssid')
        self.probes.policy['config']['metered_ssids'] = [PIN]
        self.ready()
        self.assertEqual(state.load_schedule(self.cfg), self.opt)
        self.assertEqual(path.read_bytes(), previous)

    def test_repository_lock_conflict_records_a_fault_and_backs_off(self):
        self.only_due('time-machine')
        self.f.reload()
        self.f.state['repository_locked'] = True
        self.f.save()
        log = self.tick()
        self.assertIn('backup-failed', log)
        self.assertNotIn('private fixture lock owner', log)
        status = self.status()
        self.assertEqual(status['cause'], 'restic:repository-locked')
        self.assertEqual(status['sources']['time-machine']['cause'], status['cause'])
        history = json.loads((self.cfg.state / 'history.json').read_text())
        self.assertEqual(history[self.f.label]['time-machine']['latest']['cause'], status['cause'])
        progress = self.progress()
        self.assertEqual(progress['last_reason'], state.Reason.FAILED)
        self.assertEqual(progress['next_at'], self.clock.time() + state.BACKOFF[0])
        self.assertEqual(progress['sources']['time-machine']['retry_at'], 0)
        calls = list(self.named('restic'))
        self.assertEqual([args[-2:] for args in calls], [('cat', 'config')])
        self.assertNotIn('--no-lock', calls[0])
        self.assertFalse(self.named('samba'))
        self.clock.advance(state.NETWORK_RETRY)
        self.assertIn('in backoff', self.tick())
        self.assertEqual(self.named('restic'), calls)

    def test_managed_condition_shortens_only_network_waits_and_clears_on_pass(self):
        self.probes.peer['Online'] = False
        self.assertIn('about a minute', self.condition(os.EX_TEMPFAIL))
        self.assertEqual(json.loads(self.stamp.read_text()), self.clock.time() + state.NETWORK_RETRY)
        self.clock.advance(state.NETWORK_RETRY)
        self.probes.peer['Online'] = True
        self.ready()
        self.assertTrue(self.stamp.exists(), 'public readiness must not clear the stamp')
        self.probes.probes.antenna = ANTENNA.replace('Not-Associated', '02:11:22:33:44:55')
        self.assertIn('about 15 minutes', self.condition(os.EX_TEMPFAIL))
        self.assertEqual(json.loads(self.stamp.read_text()), self.clock.time() + state.TICK)
        self.probes.probes.antenna = ANTENNA
        self.condition()
        self.assertFalse(self.stamp.exists())
        self.assertFalse(self.ledger.exists())
        self.assertFalse(self.named('restic'))

    def test_managed_condition_rechecks_ignition_in_one_minute_without_admitting(self):
        self.cfg.ignition.touch()
        self.assertIn('scheduled skip (ignition); next full check: about a minute',
                      self.condition(os.EX_TEMPFAIL))
        self.assertEqual(json.loads(self.stamp.read_text()), self.clock.time() + state.NETWORK_RETRY)
        self.assertFalse(self.calls)
        self.assertFalse(self.ledger.exists())
        self.cfg.ignition.unlink()
        self.clock.advance(state.NETWORK_RETRY)
        self.condition()
        self.assertFalse(self.stamp.exists())
        self.assertFalse(self.named('restic'))

    def test_not_due_stamp_caps_to_floor_or_reverts_to_fifteen_minutes(self):
        self.only_due(None)
        progress = self.progress()
        progress['next_at'] = self.clock.time() + 119
        state.save_progress(self.cfg, self.opt, progress)
        self.condition(os.EX_TEMPFAIL)
        self.assertEqual(json.loads(self.stamp.read_text()), progress['next_at'])
        self.clock.advance(120)
        full_checks = 0
        for _ in range(30):
            # Model timer ticks using the same not-before threshold as the shell.
            if self.clock.time() >= json.loads(self.stamp.read_text()):
                self.condition(os.EX_TEMPFAIL)
                self.assertEqual(json.loads(self.stamp.read_text()), self.clock.time() + state.TICK)
                full_checks += 1
            self.clock.advance(60)
        self.assertEqual(full_checks, 2)
        self.assertFalse(self.calls)

    def test_stamp_failure_reports_fixed_token_without_changing_condition_result(self):
        with patch.object(schedule, 'NEXT_CHECK', self.f.root / 'absent' / 'next-check'):
            self.probes.peer['Online'] = False
            self.assertIn('offsite: next-check-write-failed', self.condition(os.EX_TEMPFAIL))
            self.probes.peer['Online'] = True
            self.condition()

    def test_readiness_only_retries_legacy_transition_shapes(self):
        def recover_on_second_sample(_commands, name, args):
            if (name, args) == ('uplink', (ROUTER_FLAG,)) and self.named('uplink').count((ROUTER_FLAG,)) == 2:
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
                    self.assertEqual(self.named('uplink').count((ROUTER_FLAG,)), 1)
                    self.assertFalse(self.named('restic'))
        for initial in (DISCONNECTING, CONNECTING, CONNECTING.replace(ACTIVE_MEMBER, ' unreachable\n')):
            with self.subTest(control=initial):
                self.calls.clear()
                self.probes.probes.router = initial
                self.ready()
                self.assertEqual(self.named('uplink').count((ROUTER_FLAG,)), 2)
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
        self.assertEqual(self.named('uplink').count((ROUTER_FLAG,)), 1)
        self.assertFalse(self.ledger.exists())

    def test_advisory_caps_a_second_pass_helper_to_the_remaining_shared_budget(self):
        self.cfg.commands['stall'] = sys.executable
        budget = 8

        def stall(commands, name, args):
            if name != 'uplink':
                return
            timeout = 0.15 if self.named('uplink').count((ROUTER_FLAG,)) == 1 else 120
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

    def test_reader_can_overlap_advisory_and_scheduled_attempt_but_not_operator(self):
        self.only_due('exfat512')
        schedule_path = self.cfg.state / state.SCHEDULE
        before = schedule_path.read_bytes()
        with (locks.held(locks.LockClass.JOB, locks.OFFSITE_READ),
              locks.held(locks.LockClass.CLOUD, locks.DOWNLOAD_SLOT)):
            self.ready()
            with self.idle(), self.assertRaises(locks.LockBusy):
                schedule.disable(self.cfg)
            self.assertEqual(schedule_path.read_bytes(), before)
            self.tick()
        self.assertEqual(self.status()['result'], 'ok')
        self.assertEqual(schedule_path.read_bytes(), before)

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
        progress['sources'][locks.TIME_MACHINE].update(last_ok=now, receipt='e' * 64)
        state.begin(progress, 'borg', now)
        state.finish(progress, 'borg', now, state.Reason.NETWORK, prior_failures=0)
        state.save_progress(self.cfg, self.opt, progress)
        state.save_network(self.cfg, progress, 'borg', None, None)
        self.clock.advance(state.NETWORK_RETRY)
        self.assertEqual(state.due_sources(self.progress(), self.clock.time(), state.load_network(self.cfg))[0], 'borg')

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
        self.assertIsNone(self.progress()['sources'][locks.TIME_MACHINE]['last_ok'])
        self.assertFalse(self.named('notify'))
        with locks.held(locks.LockClass.CLOUD, locks.CLOUD_SLOT):
            self.assertEqual(self.status()['result'], 'interrupted')

    def test_pause_after_receipt_write_prevents_promotion_and_survives_more_ticks(self):
        def change(commands, name, args):
            if name == 'restic' and 'dump' in args:
                self.pause()
        self.on_command = change
        self.assertIn('paused', self.tick())
        self.assertIsNone(self.progress()['sources'][locks.TIME_MACHINE]['receipt'])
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
        self.assertEqual(self.calls, [('smbstatus', ('--json',))])

    def test_interrupted_upload_backs_off_only_if_deferred_release_records_error(self):
        self.only_due('exfat512')
        def interrupt(_commands, name, args):
            if name == 'restic' and 'backup' in args:
                if stop == state.Reason.IGNITION:
                    self.cfg.ignition.touch()
                else:
                    self.probes.peer['Online'] = False

        self.on_command = interrupt
        for stop in (state.Reason.NETWORK, state.Reason.IGNITION):
            for fixture_flag, cleanup_field, prior in (
                ('drained_before_release', 'cleanup_notes', 3 if stop == state.Reason.IGNITION else 0),
                ('release_failure', 'cleanup_errors', 0),
            ):
                with self.subTest(stop=stop, release=fixture_flag):
                    self.calls.clear()
                    self.probes.peer['Online'] = True
                    self.cfg.ignition.unlink(missing_ok=True)
                    progress = self.progress()
                    progress['failures'] = prior
                    state.save_progress(self.cfg, self.opt, progress)
                    self.f.reload()
                    self.f.state['mounts'].pop(str(self.cfg.mount_root / 'EXFAT512'), None)
                    self.f.state.pop('drained_before_release', None)
                    self.f.state.pop('release_failure', None)
                    self.f.state[fixture_flag] = 'EXFAT512'
                    self.f.save()
                    before = len(self.f.calls())
                    log = self.tick()
                    if stop == state.Reason.NETWORK:
                        self.assertIn('scheduled admission refused [after-identity-verification:tailscale-status:peer-offline]',
                                      log)
                    self.assertIn(['mounts', 'release', 'EXFAT512'], self.f.calls()[before:])
                    status = self.status()
                    self.assertEqual(status['result'], 'interrupted')
                    if stop == state.Reason.IGNITION:
                        self.assertTrue(status['cause'].startswith('Ignition is on'))
                    self.assertTrue(status[cleanup_field][0].startswith('EXFAT512:'))
                    reason, failures, delay = stop, prior, state.NETWORK_RETRY
                    if cleanup_field == 'cleanup_errors':
                        reason, failures, delay = state.Reason.FAILED, 1, state.BACKOFF[0]
                    else:
                        self.assertNotIn('cleanup_errors', status)
                    if reason == state.Reason.NETWORK:
                        self.assertEqual(state.load_network(self.cfg)['count'], 1)
                    else:
                        self.assertIsNone(state.load_network(self.cfg))
                    progress = self.progress()
                    self.assertEqual((progress['last_reason'], progress['failures'], progress['next_at']),
                                     (reason, failures, self.clock.time() + delay))
                    self.clock.advance(delay)

    def test_readback_failure_retries_the_same_source_and_verified_success_resets_backoff(self):
        self.only_due('exfat512')
        self.probes.after_probe = lambda row: self.probes.peer.update(Online=False) if (
            (self.f.root / 'receipt.json').exists()) else None
        self.tick()
        self.assertEqual(self.progress()['last_reason'], state.Reason.NETWORK)
        self.assertFalse(self.named('notify'))
        self.assertIsNone(self.progress()['sources']['exfat512']['last_ok'])
        self.clock.advance(state.NETWORK_RETRY)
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
            if len(writes) > 2:
                raise OSError('no space left')
            durable_json(path, value)
        with patch.object(state, 'durable_json', fail_final):
            self.tick(1)
        progress = self.progress()
        self.assertEqual(progress['last_reason'], state.Reason.STARTED)
        tm = progress['sources'][locks.TIME_MACHINE]
        self.assertIsNone(tm['last_ok'])
        self.assertEqual(tm['retry_at'], self.clock.time() + state.WEEK)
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

    def test_malformed_schedule_or_mismatched_repository_fails_closed_even_for_manual_upload(self):
        for row in ({**self.opt, 'enabled': 0}, {**self.opt, 'ssid': ''}, {**self.opt, 'repo_id': 'f' * 64}, None):
            durable_json(self.cfg.state / state.SCHEDULE, row)
            self.cli('backup', '--remote', '--label', self.f.label, '--only', 'borg', expected=1)
            self.ready(1)
            self.tick(1)
        self.assertFalse(self.calls)
