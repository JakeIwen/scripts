"""Fail-closed remote setup/admission through the offsite CLI, with disposable files."""
from contextlib import nullcontext
from dataclasses import replace
import json
import os
import select
import signal
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import offsite_smb
import offsite_unlimited
from offsite_remote import RemoteRepository, tailscale_status_reason
from offsite_repository import CommandTimedOut, Commands, Interrupted, durable_json, records
from offsite_schedule_state import SCHEDULE
from offsite_unlimited import ANTENNA_FLAG, ROUTER_FLAG
from pi.tests.backup.offsite_remote_fixtures import RemoteFixture, RetryClock, SECRET, SmbFixture
from pi.tests.backup.test_offsite_unlimited import GuardCommands, PIN
from pi.tests.metered.test_admission import evidence
from shared.metered.admission import cloud_permits
from shared.metered.config import first_run_config
from shared.metered.records import HostPolicy

ADDRESS = '100.64.0.10'
SENTINEL = 'private-probe-data-DO-NOT-LOG'
REFUSAL = ('Remote offsite admission denied or unknown; '
           'retry explicitly after checking uplink and Tailscale')


def status(*, backend='Running', local: object = True, peer: object = True, count=1):
    return {'BackendState': backend, 'Self': {'Online': local}, 'Peer': {
        str(i): {'Online': peer, 'TailscaleIPs': [ADDRESS]} for i in range(count)
    }}


class TailscaleStatusTests(unittest.TestCase):
    def test_status_classification_preserves_the_admission_predicate(self):
        cases = (
            (status(), None),
            (status(backend=SENTINEL), 'backend-not-running'),
            (status(local=False), 'self-offline'),
            (status(peer=False), 'peer-offline'),
            (status(local=False, peer=False), 'self-and-peer-offline'),
            (status(count=0), 'peer-missing'),
            ({**status(), 'Peer': None}, 'peer-missing'),
            (status(count=2), 'peer-duplicate'),
            ({**status(), 'Peer': {'other': {'TailscaleIPs': [SENTINEL]}}}, 'peer-missing'),
            (status(local=1), 'invalid-response'),
            (status(peer=SENTINEL), 'invalid-response'),
            ({**status(), 'Self': None}, 'invalid-response'),
            ({**status(), 'Peer': []}, 'invalid-response'),
            ({**status(), 'Peer': {'bad': None}}, 'invalid-response'),
            ({**status(), 'Peer': {'bad': {'TailscaleIPs': None}}}, 'invalid-response'),
            ({**status(), 'Peer': {'legacy': {'Online': True, 'TailscaleIPs': ADDRESS}}}, None),
            ({}, 'invalid-response'),
            ([], 'invalid-response'),
            (None, 'invalid-response'),
        )
        for index, (value, reason) in enumerate(cases):
            with self.subTest(index=index):
                self.assertEqual(tailscale_status_reason(value, ADDRESS), reason)


class AdmissionRetryTests(RetryClock, unittest.TestCase):
    def setUp(self):
        self.fixture = fixture = SmbFixture()
        self.addCleanup(fixture.close)
        result = fixture.prepare_replayed()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.enterContext(patch.dict(os.environ, fixture.env))
        self.commands = GuardCommands(fixture)
        self.repo = RemoteRepository(fixture.cfg, self.commands, fixture.label)
        self.setup_epoch = int(time.time())
        # This opt-in predates the transfer; a small backwards clock correction
        # during VM startup should not turn the synthetic record into a future one.
        schedule = dict(schema=1, label=fixture.label, enabled=True, enabled_at=self.setup_epoch - 60,
                        repo_id=records(fixture.cfg)['repos'][fixture.label]['repo_id'], ssid=PIN)
        durable_json(fixture.cfg.state / SCHEDULE, schedule)
        self.repo.require_unlimited(schedule)
        self.capture = self.enterContext(patch('offsite_remote._write_diagnostics', side_effect=self.capture_diagnostics))
        self.lines = []

    def test_existing_schedule_survives_small_wall_clock_correction_during_verify(self):
        run = self.commands.run
        corrected = SimpleNamespace(time=lambda: self.setup_epoch - 1)

        def adjust_clock(name, *args, **kwargs):
            if name == 'restic':
                self.enterContext(patch('offsite_schedule_state.time', corrected))
            return run(name, *args, **kwargs)

        with patch.object(self.commands, 'run', side_effect=adjust_clock):
            self.repo.verify()
        self.assertTrue(self.repo.verified)

    def time_out(self, *steps, stop=False):
        failures = list(steps)
        run = self.commands.run

        def run_with_timeouts(name, *args, **kwargs):
            if failures and failures[0] == (name, *args):
                failures.pop(0)
                if stop:
                    self.commands.cfg.ignition.touch()
                raise CommandTimedOut(SENTINEL)
            return run(name, *args, **kwargs)

        return patch.object(self.commands, 'run', side_effect=run_with_timeouts)

    def test_success_diagnostic_cannot_delay_resume_until_after_term(self):
        self.assert_resume_precedes_diagnostics(lambda _clock: setattr(self.commands, 'cancelled', 'SIGTERM'))
        self.assertEqual(self.commands.cancelled, 'SIGTERM')

    def test_success_diagnostic_cannot_age_uplink_evidence_before_resume(self):
        def stall(clock):
            clock.now += 31
        self.assert_resume_precedes_diagnostics(stall)

    def assert_resume_precedes_diagnostics(self, on_success):
        clock = self.fake_clock()

        def write(lines):
            self.assertIn('paused', clock.events, 'diagnostics preceded the pause attempt')
            if any('result=ok' in line for line in lines):
                on_success(clock)
                self.assertEqual(clock.events, ['paused', 'resumed'])
            self.capture_diagnostics(lines)

        self.capture.side_effect = write
        with self.time_out(('metered', 'status', '--json')):
            self.repo.network_guard()
        self.assertIn('result=ok', self.diagnostics_text)

    def test_failed_diagnostic_sink_preserves_refusal_token(self):
        self.fake_clock(paused=False)
        failure = BrokenPipeError(SENTINEL)
        self.capture.side_effect = lambda lines: self.write_with_failed_sink(lines, failure)
        with self.time_out(('metered', 'status', '--json')), self.assertRaises(Interrupted) as caught:
            self.repo.network_guard()
        self.assertEqual(str(caught.exception), f'{REFUSAL} [before-identity-verification:metered-status:timeout]')

    def test_idle_retry_keeps_the_original_timeouts_and_does_not_settle(self):
        clock = self.fake_clock(paused=None)
        self.repo.verify()
        self.commands.calls.clear()
        with self.time_out(('metered', 'status', '--json')) as run:
            self.repo.network_guard()
        status_reads = [call for call in run.call_args_list if call.args == ('metered', 'status', '--json')]
        self.assertEqual([call.kwargs['timeout'] for call in status_reads], [6, 6, 6])
        admit_reads = [call for call in run.call_args_list if call.args[:2] == ('metered', 'admit')]
        self.assertEqual([call.kwargs['timeout'] for call in admit_reads], [6])
        self.assertTrue(all(call.kwargs['probe_priority'] for call in run.call_args_list))
        self.assertEqual(self.commands.calls.count(('uplink', (ROUTER_FLAG,))), 2)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(self.lines, [
            'offsite: admission retry starting [after-identity-verification:metered-status:timeout] '
            'elapsed=0.000s stages uplink=0.000s metered-status=0.000s',
            'offsite: payload pause idle',
            'offsite: admission retry attempt=1 settle=0.000s paused=0.000s result=ok stages '
            'uplink=0.000s metered-status=0.000s antenna=0.000s metered=0.000s tailscale-status=0.000s route=0.000s',
            'offsite: admission check retried after [after-identity-verification:metered-status:timeout] (attempt 1)',
        ])

    def test_second_paused_retry_succeeds_and_resumes_with_patient_timeouts(self):
        clock = self.fake_clock()
        antenna = ('uplink', ANTENNA_FLAG)
        with self.time_out(antenna, antenna) as run:
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused', 'resumed'])
        self.assertEqual(sum(clock.sleeps), 15)
        timeout_rows = [call.kwargs['timeout'] for call in run.call_args_list]
        self.assertEqual(timeout_rows, [35, 6, 12] + [35, 15, 15] + [35, 15, 15, 15, 15, 10, 10])
        lines = self.lines
        self.assertEqual(lines[1], 'offsite: payload pause confirmed elapsed=0.000s')
        self.assertIn('attempt=1 settle=5.000s paused=5.000s result=before-identity-verification:antenna:timeout',
                      lines[2])
        self.assertIn('attempt=2 settle=10.000s paused=15.000s result=ok', lines[3])
        self.assertEqual(lines[4],
                         'offsite: admission check retried after [before-identity-verification:antenna:timeout]'
                         ' (attempt 2)')
        self.assertIsNone(self.commands.deadline)

    def test_third_paused_retry_succeeds_after_three_transient_failures(self):
        clock = self.fake_clock()
        route = ('route', '-j', '-4', 'route', 'get', self.commands.address)
        with self.time_out(('metered', 'status', '--json'), ('tailscale', 'status', '--json'), route):
            self.repo.network_guard()
        self.assertEqual(self.commands.calls.count(('uplink', (ROUTER_FLAG,))), 4)
        self.assertEqual(clock.events, ['paused', 'resumed'])
        lines = self.lines
        self.assertIn('attempt=1 settle=5.000s paused=5.000s '
                      'result=before-identity-verification:tailscale-status:timeout', lines[2])
        self.assertIn('attempt=2 settle=10.000s paused=15.000s '
                      'result=before-identity-verification:route:timeout', lines[3])
        self.assertIn('attempt=3 settle=15.000s paused=30.000s result=ok', lines[4])
        self.assertNotIn(SENTINEL, self.diagnostics_text)
        self.assertNotIn(self.fixture.transport['password'], self.diagnostics_text)
        self.assertIsNone(self.commands.deadline)

    def test_non_retryable_paused_refusal_stops_at_once(self):
        def deny(_clock):
            self.commands.admit = {'allowed': False, 'reason': 'held on a metered or unknown network'}

        clock = self.fake_clock(after_pause=deny)
        with self.time_out(('metered', 'status', '--json')), self.assertRaises(Interrupted) as caught:
            self.repo.network_guard()
        self.assertEqual(str(caught.exception), f'{REFUSAL} [before-identity-verification:metered:policy-hold]')
        self.assertEqual(self.commands.calls.count(('uplink', (ROUTER_FLAG,))), 2)
        self.assertEqual(sum(clock.sleeps), 5)
        self.assertEqual(clock.events, ['paused'])

    def test_stop_mid_settle_propagates_and_leaves_payload_paused(self):
        clock = self.fake_clock(after_sleep=self.commands.cfg.ignition.touch)
        with self.time_out(('metered', 'status', '--json')), self.assertRaises(Interrupted) as caught:
            self.repo.network_guard()
        self.assertEqual(str(caught.exception), 'Ignition is on; rerun when parked to resume')
        self.assertEqual(self.commands.calls.count(('uplink', (ROUTER_FLAG,))), 1)
        self.assertEqual(clock.sleeps, [1])
        self.assertEqual(clock.events, ['paused'])

    def test_paused_ceiling_caps_probe_and_prevents_second_attempt(self):
        clock = self.fake_clock()
        run = self.commands.run

        def slow_probe(name, *args, timeout, **kwargs):
            if name == 'route':
                # Delayed scheduling consumed nearly all of the paused window; the command
                # must receive no more than the remainder and the settled retry must not start.
                clock.now += 230
                self.assertEqual(self.commands.bounded_timeout(timeout), 5)
                clock.now += 5
                raise CommandTimedOut(SENTINEL)
            return run(name, *args, timeout=timeout, **kwargs)

        with (patch.object(self.commands, 'run', side_effect=slow_probe),
              self.time_out(('metered', 'status', '--json')), self.assertRaises(Interrupted) as caught):
            self.repo.network_guard()
        self.assertEqual(str(caught.exception), f'{REFUSAL} [before-identity-verification:route:timeout]')
        self.assertEqual(self.commands.calls.count(('uplink', (ROUTER_FLAG,))), 2)
        self.assertEqual(sum(clock.sleeps), 5)
        self.assertEqual(clock.events, ['paused'])

    def test_bounded_metadata_command_finishes_after_a_long_confirmed_pause(self):
        clock = self.fake_clock(paused=None)
        deadline = self.commands.deadline = clock.now + 120
        run = Commands.run.__get__(self.commands)
        self.commands.cfg.commands['restic'] = sys.executable
        payload = Mock()
        payload.pause.return_value = offsite_smb.PauseOutcome(offsite_smb.PauseResult.CONFIRMED)
        marker = self.fixture.root / 'metadata-read'
        program = ('import pathlib, sys, time\n'
                   'print("metadata", flush=True)\n'
                   'until = time.monotonic() + 5\n'
                   'while not pathlib.Path(sys.argv[1]).exists() and time.monotonic() < until:\n'
                   '    time.sleep(0.01)\n'
                   'sys.exit(not pathlib.Path(sys.argv[1]).exists())\n')

        def guard():
            clock.now += 6.1  # A slow unpaused probe is still charged to the command.
            with self.commands.pause_payload() as paused:
                self.assertTrue(paused)
                clock.now += 58.1
            self.assertEqual(self.commands.deadline, deadline)

        with patch('offsite_smb.PayloadPause', return_value=payload):
            output = run('restic', '-c', program, marker, timeout=60, guard=guard, line=lambda *_: marker.touch())
        self.assertEqual(output, 'metadata\n')
        payload.resume.assert_called_once_with()
        self.assertEqual(self.commands.deadline, deadline)

    def test_ordinary_paused_retry_rejects_expired_monotonic_evidence(self):
        self.assert_ordinary_paused_retry_expired('now')

    def test_ordinary_paused_retry_rejects_expired_wall_clock_evidence(self):
        self.assert_ordinary_paused_retry_expired('wall_offset')

    def assert_ordinary_paused_retry_expired(self, clock_field):
        clock = self.fake_clock()
        repo = RemoteRepository(self.fixture.cfg, self.commands, self.fixture.label)
        run = self.commands.run

        def slow_route(name, *args, **kwargs):
            if name == 'route':
                setattr(clock, clock_field, getattr(clock, clock_field) + 34)
            return run(name, *args, **kwargs)

        with (patch.object(self.commands, 'run', side_effect=slow_route),
              self.time_out(('tailscale', 'status', '--json')), self.assertRaises(Interrupted) as caught):
            repo.network_guard()
        self.assertEqual(str(caught.exception), f'{REFUSAL} [before-identity-verification:uplink:stale-evidence]')
        # A stale response never resumes; monotonic probe time also consumes the pause budget.
        self.assertEqual(self.commands.calls.count(('uplink', ())), 6 if clock_field == 'now' else 17)
        self.assertEqual(clock.events, ['paused'])
        self.assertNotIn('admission check retried', self.diagnostics_text)

    def test_ordinary_paused_retry_recovers_lost_uplink_identity_with_fresh_evidence(self):
        repo = RemoteRepository(self.fixture.cfg, self.commands, self.fixture.label)
        repo.verify()
        self.commands.calls.clear()
        self.commands.admit = {'allowed': False, 'reason': 'selected uplink identity is unknown'}
        clock = self.fake_clock(after_pause=lambda _: setattr(self.commands, 'admit',
                                                              {'allowed': True, 'reason': 'unmetered'}))
        repo.network_guard()
        self.assertEqual(self.commands.calls.count(('uplink', ())), 2)
        self.assertEqual(clock.events, ['paused', 'resumed'])
        self.assertIn(' (attempt 1)\n', self.diagnostics_text)

    def test_pass_arriving_at_paused_ceiling_does_not_resume(self):
        clock = self.fake_clock()
        started = clock.now
        repo = RemoteRepository(self.fixture.cfg, self.commands, self.fixture.label)
        check = offsite_unlimited.check_fresh

        def late_result(evidence, started_at):
            check(evidence, started_at)
            clock.now = started + 240

        with (patch('offsite_unlimited.check_fresh', side_effect=late_result),
              self.time_out(('tailscale', 'status', '--json')), self.assertRaises(Interrupted) as caught):
            repo.network_guard()
        self.assertEqual(str(caught.exception), f'{REFUSAL} [before-identity-verification:tailscale-status:timeout]')
        self.assertEqual(clock.events, ['paused'])
        self.assertNotIn('admission check retried', self.diagnostics_text)

    def test_exhausted_advisory_budget_prevents_retries(self):
        clock = self.fake_clock(after_pause=lambda clock: setattr(clock, 'now', clock.now + 60))
        deadline = self.commands.deadline = clock.now + 60
        with self.time_out(('metered', 'status', '--json')), self.assertRaises(Interrupted) as caught:
            self.repo.network_guard()
        self.assertEqual(str(caught.exception), f'{REFUSAL} [before-identity-verification:metered-status:timeout]')
        self.assertEqual(self.commands.calls.count(('uplink', (ROUTER_FLAG,))), 1)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(self.commands.deadline, deadline)

    def test_pause_failure_does_not_retry(self):
        clock = self.fake_clock(paused=False)
        with self.time_out(('metered', 'status', '--json')), self.assertRaises(Interrupted) as caught:
            self.repo.network_guard()
        self.assertEqual(str(caught.exception), f'{REFUSAL} [before-identity-verification:metered-status:timeout]')
        self.assertEqual(self.commands.calls.count(('uplink', (ROUTER_FLAG,))), 1)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(clock.events, ['pause-failed'])
        self.assertEqual(self.lines[1:], [
            'offsite: payload pause not-proved reason=threads-running elapsed=0.000s unstopped D=2 R=1',
            'offsite: admission retry gave up attempts=0 paused=0.000s [before-identity-verification:metered-status:timeout]',
        ])

    def test_stale_metered_denial_is_not_a_retryable_uplink_refusal(self):
        self.commands.admit = {'allowed': False, 'reason': 'stale uplink evidence'}
        with self.assertRaises(Interrupted) as caught:
            self.repo.network_guard()
        self.assertEqual(str(caught.exception), f'{REFUSAL} [before-identity-verification:metered:stale-evidence]')
        self.assertEqual(self.commands.calls.count(('uplink', (ROUTER_FLAG,))), 1)
        self.assertEqual(self.diagnostics_text, '')

    def test_stop_between_attempts_wins(self):
        with self.time_out(('metered', 'status', '--json'), stop=True), self.assertRaises(Interrupted) as caught:
            self.repo.network_guard()
        self.assertEqual(str(caught.exception), 'Ignition is on; rerun when parked to resume')
        self.assertEqual(self.commands.calls.count(('uplink', (ROUTER_FLAG,))), 1)
        self.assertEqual(self.diagnostics_text, '')

    def test_expired_uplink_evidence_restarts_the_freshness_window(self):
        clock = self.fake_clock()
        slow_antennas = 2

        def slow_antenna(result):
            nonlocal slow_antennas
            if 'unassociated' in result and slow_antennas:
                slow_antennas -= 1
                clock.now += 31

        self.commands.after_probe = slow_antenna
        self.repo.network_guard()
        self.assertEqual(self.commands.calls.count(('uplink', (ROUTER_FLAG,))), 3)
        self.assertEqual(clock.events, ['paused', 'resumed'])
        lines = self.lines
        self.assertIn('elapsed=31.000s stages uplink=0.000s', lines[0])
        self.assertTrue(lines[0].endswith('antenna=31.000s'))
        self.assertEqual(lines[-1],
                         'offsite: admission check retried after [before-identity-verification:uplink:stale-evidence]'
                         ' (attempt 2)')

    def assert_payload_retry(self, outcome, *, cgroup='0::/system.slice/vanpi-offsite-auto.service', fallback=False):
        root = self.start_real_payload()
        if outcome == 'unmanaged':
            (root / 'same-session').touch()
        if outcome in ('deny', 'partial'):
            (root / 'ignore-term').touch()
        counters = [root / f'bytes-{level}' for level in range(3)]
        handles = []
        run = self.commands.run
        real_run = Commands.run.__get__(self.commands)
        phase = 'prelaunch'
        sizes = None

        def counts():
            return [path.stat().st_size for path in counters]

        def run_payload(name, *args, **kwargs):
            nonlocal phase, sizes
            if name == 'restic':
                phase = 'first'
                try:
                    return real_run(name, *args, **kwargs)
                finally:
                    phase = 'postexit'
            first_probe = ('admit',) if outcome == 'deny' else ('status',)
            if phase == 'first' and name == 'metered' and args[:1] == first_probe:
                self.wait_for_payload(lambda: all(path.is_file() and path.stat().st_size for path in counters))
                for level in range(3):
                    fd = os.pidfd_open(int((root / f'pid-{level}').read_text()))
                    self.addCleanup(os.close, fd)
                    handles.append(fd)
                phase = 'retry'
                if outcome == 'deny':
                    self.commands.admit = {'allowed': False, 'reason': 'selected uplink identity is unknown'}
                    return run(name, *args, **kwargs)
                return real_run('stall', '-c', 'import time; time.sleep(120)', timeout=0.15)
            if phase == 'retry' and name == 'uplink' and args == (ROUTER_FLAG,):
                self.assertNotEqual(outcome, 'unmanaged', 'unmanaged payload must interrupt rather than retry')
                sizes = counts()
                time.sleep(0.15)
                self.assertEqual(counts(), sizes)
                if outcome == 'pass':
                    phase = 'second-retry'
                    raise CommandTimedOut(SENTINEL)
                if outcome == 'deny':
                    (root / 'payload-input').write_bytes(b'queued')
                    self.commands.admit = {'allowed': False, 'reason': 'held on a metered or unknown network'}
                if outcome == 'stop':
                    self.commands.cfg.ignition.touch()
                    self.commands.allowed()
                if outcome == 'exception':
                    raise KeyboardInterrupt
                phase = 'finishing-retry'
            elif phase == 'second-retry' and name == 'uplink' and args == (ROUTER_FLAG,):
                self.assertEqual(counts(), sizes)
                phase = 'finishing-retry'
            elif phase == 'finishing-retry' and name == 'uplink' and args == (ROUTER_FLAG,):
                self.wait_for_payload(lambda: all(now > before for now, before in zip(counts(), sizes)))
                (root / 'finish-payload').touch()
                phase = 'resumed'
            return run(name, *args, **kwargs)

        def failed_discovery(*_):
            nonlocal sizes
            sizes = self.queue_paused_payload_work(root, counters)
            raise TimeoutError

        discovery = patch('offsite_smb._task_children', return_value=None) if fallback else nullcontext()
        if outcome == 'partial':
            discovery = patch('offsite_smb._payload_members', side_effect=failed_discovery)
        with (patch.object(self.commands, 'run', side_effect=run_payload),
              patch('offsite_remote.PAUSED_RETRY_DELAYS', (0, 0)),
              patch('offsite_repository.GUARD_SECONDS', 0.05),
              patch('offsite_smb._service_cgroup', return_value=cgroup), discovery,
              patch('offsite_repository._write_diagnostics') as teardown_diagnostics):
            if outcome == 'pass':
                self.repo.restic('backup')
                self.assertTrue((root / 'finish-payload').is_file())
            elif outcome == 'exception':
                with self.assertRaises(KeyboardInterrupt):
                    self.repo.restic('backup')
            else:
                cause = {'deny': 'metered:policy-hold', 'stop': 'Ignition is on',
                         'unmanaged': 'metered-status:timeout', 'partial': 'metered-status:timeout'}[outcome]
                with self.assertRaisesRegex(Interrupted, cause):
                    self.repo.restic('backup')
        for level, fd in enumerate(handles):
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            self.assertTrue(poller.poll(1000), 'payload member did not exit')
            self.assertEqual((root / f'term-{level}').is_file(), outcome == 'unmanaged')
        if outcome in ('deny', 'partial', 'stop', 'exception'):
            self.assertEqual(counts(), sizes, 'the rejected payload processed more bytes after the pause')
            teardown_diagnostics.assert_called_once_with(['offsite: restic:paused-payload-killed-lock-may-remain'])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'payload quiescence uses Linux /proc and pidfds')
    def test_active_payload_tree_stops_during_retry_and_resumes_only_on_pass(self):
        self.assert_payload_retry('pass')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'payload quiescence uses Linux /proc and pidfds')
    def test_denied_retry_never_continues_a_term_ignoring_payload(self):
        self.assert_payload_retry('deny')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'payload quiescence uses Linux /proc and pidfds')
    def test_discovery_timeout_never_continues_a_term_ignoring_payload(self):
        self.assert_payload_retry('partial')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'payload quiescence uses Linux /proc and pidfds')
    def test_stop_during_retry_terminates_every_stopped_payload_member(self):
        self.assert_payload_retry('stop')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'payload quiescence uses Linux /proc and pidfds')
    def test_keyboard_interrupt_during_retry_terminates_every_stopped_payload_member(self):
        self.assert_payload_retry('exception')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'payload quiescence uses Linux /proc and pidfds')
    def test_ppid_fallback_scans_only_after_the_owned_restic_is_stopped(self):
        scan = offsite_smb._payload_members

        def verify_stopped(root, rclone, deadline):
            state = (offsite_smb.PROC / str(root) / 'stat').read_bytes().rsplit(b')', 1)[1].split()[0]
            self.assertEqual(state, b'T')
            return scan(root, rclone, deadline)

        with patch('offsite_smb._payload_members', side_effect=verify_stopped) as discovery:
            self.assert_payload_retry('pass', cgroup='0::/system.slice/vanpi-offsite.service', fallback=True)
        self.assertTrue(discovery.called)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'payload quiescence uses Linux /proc and pidfds')
    def test_matching_unit_name_in_a_user_slice_does_not_allow_a_retry(self):
        self.assert_payload_retry('unmanaged', cgroup='0::/user.slice/user-1000.slice/vanpi-offsite.service')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'uses a Linux supervisor, payloads and pidfds')
    def test_sigkill_at_unmanaged_retry_boundary_leaves_no_stopped_payload(self):
        root = self.start_real_payload()
        counters = [root / f'bytes-{level}' for level in range(3)]
        self.enterContext(patch.dict(os.environ, {'INVOCATION_ID': 'd' * 32}))
        read_fd, write_fd = os.pipe()
        supervisor = os.fork()
        if supervisor == 0:
            os.close(read_fd)
            try:
                self.run_unmanaged_supervisor(write_fd, counters)
            finally:
                os._exit(2)
        os.close(write_fd)
        payloads = []
        try:
            poller = select.poll()
            poller.register(read_fd, select.POLLIN)
            self.assertTrue(poller.poll(15_000), 'no retry/teardown notification from supervisor')
            decision = os.read(read_fd, 1)
            for level in range(3):
                payloads.append(os.pidfd_open(int((root / f'pid-{level}').read_text())))
            os.kill(supervisor, signal.SIGKILL)
            self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(supervisor, 0)[1]), -signal.SIGKILL)
            supervisor = None
            self.assertEqual(decision, b'I', 'supervisor retried instead of interrupting')
            sizes = [path.stat().st_size for path in counters]
            self.wait_for_payload(lambda: all(path.stat().st_size > n for path, n in zip(counters, sizes)))
        finally:
            os.close(read_fd)
            if supervisor is not None:
                os.kill(supervisor, signal.SIGKILL)
                os.waitpid(supervisor, 0)
            for fd in payloads:
                offsite_smb.signal_quietly(signal.pidfd_send_signal, fd, signal.SIGTERM)
                offsite_smb.signal_quietly(signal.pidfd_send_signal, fd, signal.SIGCONT)
            (root / 'finish-payload').touch()
            for fd in payloads:
                poller = select.poll()
                poller.register(fd, select.POLLIN)
                try:
                    if not poller.poll(3000):
                        offsite_smb.signal_quietly(signal.pidfd_send_signal, fd, signal.SIGKILL)
                        self.assertTrue(poller.poll(3000), 'fixture payload did not exit')
                finally:
                    os.close(fd)

    def run_unmanaged_supervisor(self, pipe, counters):
        fake_run, real_run = self.commands.run, Commands.run.__get__(self.commands)
        finish = self.commands._finish_child
        active = timed_out = False

        def checkpoint(decision):
            os.write(pipe, decision)
            signal.pause()

        def run_payload(name, *args, **kwargs):
            nonlocal active, timed_out
            if name == 'restic':
                active = True
                return real_run(name, *args, **kwargs)
            if active and timed_out and name == 'uplink':
                checkpoint(b'R')
            if active and name == 'metered' and args == ('status', '--json'):
                self.wait_for_payload(lambda: all(path.is_file() and path.stat().st_size for path in counters))
                timed_out = True
                raise CommandTimedOut(SENTINEL)
            return fake_run(name, *args, **kwargs)

        def at_teardown(child, payload, rclone):
            if active and timed_out:
                checkpoint(b'I')
            finish(child, payload, rclone)

        with (patch('offsite_smb._service_cgroup', return_value='0::/'),
              patch.object(self.commands, 'run', side_effect=run_payload),
              patch.object(self.commands, '_finish_child', side_effect=at_teardown)):
            self.repo.restic('backup')


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.f = RemoteFixture()
        self.addCleanup(self.f.close)
        result = self.f.prepare_replayed()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.f.sources()

    def check(self):
        return self.f.run('check', '--remote', '--label', self.f.label)

    def test_check_uses_dedicated_admission_and_controlled_auth_without_mounting_target(self):
        before = len(self.f.calls())
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.f.calls()[before:]
        self.assertFalse(any(row[0] == 'mounts' for row in calls))
        restic = [row for row in calls if row[0] == 'restic']
        self.assertTrue(all('rest:http://100.64.0.10:8088/' in row for row in restic))
        self.assertNotIn(SECRET, str(restic) + result.stdout + result.stderr)
        evidence = json.loads((self.f.cfg.state / 'remote-check.json').read_text())
        self.assertEqual(evidence['result'], 'ok')
        self.assertGreater(evidence['duration_seconds'], 0)

    def assert_check_refused(self, reason):
        before = len(self.f.calls())
        result = self.check()
        self.assertEqual(result.returncode, 143, result.stderr)
        cause = f'{REFUSAL} [before-identity-verification:{reason}]'
        self.assertIn(cause, result.stderr)
        self.assertFalse(any(row[0] == 'restic' for row in self.f.calls()[before:]))
        raw = (self.f.cfg.state / 'remote-check.json').read_text()
        evidence = json.loads(raw)
        self.assertEqual((evidence['result'], evidence['cause']), ('failed', cause))
        for secret in (SENTINEL, SECRET, ADDRESS):
            self.assertNotIn(secret, result.stdout + result.stderr + raw)
        return evidence

    def test_admission_failure_reasons_are_recorded_without_probe_data(self):
        cases = (
            ('uplink.exit', SENTINEL, 'uplink:exit'),
            ('probe-non-json', '', 'metered:exit'),
            ('metered.exit', SENTINEL, 'metered:exit'),
            ('metered.response', json.dumps({'allowed': False, 'reason': SENTINEL}), 'metered:denied'),
            ('metered.response', json.dumps({'allowed': 1, 'reason': SENTINEL}), 'metered:invalid-response'),
            ('metered.response', SENTINEL, 'metered:invalid-response'),
            ('tailscale.response', SENTINEL, 'tailscale-status:invalid-response'),
            ('tailscale.response', json.dumps({**status(), 'Peer': None}), 'tailscale-status:peer-missing'),
            ('tailscale.response', json.dumps(status(backend=SENTINEL)), 'tailscale-status:backend-not-running'),
            ('offline', '', 'tailscale-status:self-and-peer-offline'),
            ('route.response', json.dumps([{'dev': SENTINEL}]), 'route:wrong-device'),
            ('route.response', json.dumps([SENTINEL]), 'route:invalid-response'),
        )
        for name, output, reason in cases:
            with self.subTest(name=name, reason=reason):
                flag = self.f.root / name
                flag.write_text(output)
                try:
                    self.assert_check_refused(reason)
                finally:
                    flag.unlink()

    def test_metered_denial_discloses_only_exact_known_reasons(self):
        cases = (
            ('stale uplink evidence', 'stale-evidence'),
            ('incomplete default-policy evidence', 'incomplete-default-policy'),
            ('selected uplink is not online', 'uplink-offline'),
            ('selected uplink identity is unknown', 'identity-unknown'),
            ('held on a metered or unknown network', 'policy-hold'),
            ('incomplete uplink evidence', 'incomplete-evidence'),
            ('incomplete uplink evidence or invalid metering policy', 'incomplete-evidence-or-invalid-policy'),
            ('router is unreachable', 'router-unreachable'),
            (f'router is unreachable; {SENTINEL}', 'denied'),
            (f'selected uplink is not online: {SENTINEL}', 'denied'),
            ({'private': SENTINEL}, 'denied'),
        )
        response = self.f.root / 'metered.response'
        for reason, token in cases:
            with self.subTest(token=token):
                response.write_text(json.dumps({'allowed': False, 'reason': reason}))
                self.assert_check_refused(f'metered:{token}')

    def test_real_metering_reasons_distinguish_evidence_loss_from_policy_hold(self):
        raw = evidence()
        paid = 'fixture-paid-uplink'
        raw['ubnt'].update(ssid_verified=paid, ssid_configured=paid)
        offline = {**raw, 'ubnt': {**raw['ubnt'], 'connected': False}}
        unreachable = {**raw, 'router': {**raw['router'], 'reachable': False}}
        unsupported = {**unreachable, 'ipv6_defaults': [{}]}
        config = replace(first_run_config(), metered_ssids=[paid])
        cases = ((offline, 'uplink-offline'), (unreachable, 'router-unreachable'),
                 (raw, 'policy-hold'), (unsupported, 'denied'))
        for sample, token in cases:
            with self.subTest(token=token):
                allowed, reason = cloud_permits(sample, config, HostPolicy(), None, 100, 'pi.offsite_backup')
                self.assertIs(allowed, False)
                (self.f.root / 'metered.response').write_text(json.dumps({'allowed': allowed, 'reason': reason}))
                self.assert_check_refused(f'metered:{token}')

    def test_missing_metered_executable_is_an_os_error(self):
        self.f.cfg.commands['metered'] = str(self.f.root / SENTINEL)
        self.f.write_config()
        self.assert_check_refused('metered:os-error')

    def test_check_duration_stays_positive_when_the_wall_clock_steps_back(self):
        (self.f.root / 'step-clock-on-denial').touch()
        (self.f.root / 'denied').touch()
        record = self.assert_check_refused('metered:denied')
        self.assertLess(record['finished'], record['started'])
        self.assertGreater(record['duration_seconds'], 0)

    def test_after_verification_refusal_reaches_history_and_notification(self):
        self.assert_after_verification_refusal_recorded()

    def test_after_verification_refusal_reaches_history_and_notification_despite_clock_step(self):
        (self.f.root / 'step-clock-on-denial').touch()
        state, latest = self.assert_after_verification_refusal_recorded()
        self.assertLess(latest['finished'], state['started'])
        self.assertLess(state['finished'], state['started'])

    def assert_after_verification_refusal_recorded(self):
        (self.f.root / 'metered.after-verify').write_text(json.dumps({'allowed': False, 'reason': SENTINEL}))
        before = len(self.f.calls())
        result = self.f.run('backup', '--remote', '--label', self.f.label, '--only', 'borg')
        self.assertEqual(result.returncode, 143, result.stdout + result.stderr)
        cause = f'{REFUSAL} [after-identity-verification:metered:denied]'
        calls = self.f.calls()[before:]
        self.assertEqual([row[-2:] for row in calls if row[0] == 'restic'], [['cat', 'config']])
        notify, = [row for row in calls if row[0] == 'notify']
        saved = (self.f.cfg.state / 'status.json').read_text()
        state = json.loads(saved)
        self.assertEqual(state['cause'], cause)
        self.assertNotIn('history_error', state, state.get('history_error'))
        history = (self.f.cfg.state / 'history.json').read_text()
        latest = json.loads(history)[self.f.label]['borg']['latest']
        self.assertEqual(latest['cause'], cause)
        self.assertGreater(latest['duration_seconds'], 0)
        self.assertGreaterEqual(state['duration_seconds'], latest['duration_seconds'])
        self.assertIn(cause, notify[2])
        self.assertNotIn(SENTINEL, result.stdout + result.stderr + saved + history + str(notify))
        return state, latest

    def test_remote_config_must_be_private_literal_tailscale_and_separate_secret(self):
        self.f.remote_config.chmod(0o644)
        self.assertNotEqual(self.check().returncode, 0)
        self.f.remote_config.chmod(0o600)
        record = json.loads(self.f.remote_config.read_text())
        for key, value in [('address', '192.168.1.2'), ('address', 'nas.example.com'),
                           ('port', True), ('transport_password', 'short')]:
            self.f.remote_config.write_text(json.dumps({**record, key: value}))
            self.assertNotEqual(self.check().returncode, 0)
        self.f.remote_config.unlink()
        self.assertNotEqual(self.check().returncode, 0)

    def test_invalid_remote_backup_is_recorded_and_notified_without_any_repository_write(self):
        self.f.remote_config.unlink()
        before = len(self.f.calls())
        result = self.f.run('backup', '--remote', '--label', self.f.label, '--only', 'borg')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)['result'], 'failed')
        calls = self.f.calls()[before:]
        self.assertEqual(sum(row[0] == 'notify' for row in calls), 1)
        self.assertFalse(any(row[0] == 'restic' for row in calls))

    def test_missing_remote_config_does_not_affect_local_v1(self):
        self.f.remote_config.unlink()
        result = self.f.run('backup', '--label', self.f.label, '--only', 'borg')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_unknown_registered_identity_refuses_without_network_or_initialization(self):
        self.f.cfg.state.joinpath('repos.json').write_text('{"schema":1,"repos":{}}')
        before = len(self.f.calls())
        self.assertNotEqual(self.check().returncode, 0)
        self.assertEqual(self.f.calls()[before:], [])

    def test_guarded_rereads_distinguish_unreadable_records_from_changes(self):
        repo = RemoteRepository(self.f.cfg, Commands(self.f.cfg, self.f.locks()), self.f.label)
        with patch.dict(os.environ, self.f.env):
            repo.network_guard()
            transport = self.f.remote_config
            registry = self.f.cfg.state / 'repos.json'
            changes = (
                (transport, None, 'transport:reread-failed'),
                (transport, json.dumps({**repo.transport, 'port': 8089}), 'transport:changed'),
                (registry, SENTINEL, 'registration:reread-failed'),
                (registry, '{"schema":1,"repos":{}}', 'registration:changed'),
                (self.f.cfg.password, None, 'password:check-failed'),
            )
            for path, replacement, reason in changes:
                with self.subTest(reason=reason):
                    original = path.read_bytes()
                    if replacement is None:
                        path.unlink()
                    else:
                        path.write_text(replacement)
                    try:
                        with self.assertRaises(Interrupted) as caught:
                            repo.network_guard()
                        self.assertEqual(str(caught.exception), f'{REFUSAL} [before-identity-verification:{reason}]')
                    finally:
                        path.write_bytes(original)
                        path.chmod(0o600)

    def test_decrypted_config_identity_mismatch_stops_before_backup(self):
        self.f.state['repo_id'] = 'f' * 64
        self.f.save()
        result = self.f.run('backup', '--remote', '--label', self.f.label, '--only', 'borg')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Unknown repository ID', result.stdout)
        self.assertFalse(any(row[0] == 'restic' and 'backup' in row for row in self.f.calls()))


if __name__ == '__main__':
    unittest.main()
