"""Scheduled remote admission preserves its windows across probe and clock delays."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from offsite_unlimited import ANTENNA_FLAG, ROUTER_FLAG
from pi.tests.backup.offsite_unlimited_fixtures import SENTINEL, ScheduledRemoteRetrySetup


class RemoteMeteringTimingTests(ScheduledRemoteRetrySetup, unittest.TestCase):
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
        self.assertEqual(timeout_rows, [35, 6, 12] + [35, 15, 15] + [35, 15, 15, 15, 10, 10, 15])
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
