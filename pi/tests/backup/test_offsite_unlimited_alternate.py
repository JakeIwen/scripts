"""Metered standby and Starlink denials take precedence over later probe failures."""
import subprocess
import unittest
from unittest.mock import patch

from offsite_repository import Interrupted
from pi.tests.backup.offsite_unlimited_fixtures import (
    DISCONNECTING, METERED, OFFLINE, ROUTER, SENSITIVE, STATUS_CALL,
    STRICT_LINK_CALLS, STRICT_POLICY_CALLS, STRICT_ROUTER_CALL, StrictTrackerRetrySetup, with_lifiwan,
)


class AlternateUplinkRetryTests(StrictTrackerRetrySetup, unittest.TestCase):
    def assert_early_metered_denial(self, report, at_antenna, *, router_only=False):
        self.start_transition(report)
        c = self.commands
        c.policy['config']['metered_ssids'] = [METERED]
        clock = self.fake_clock(after_pause=lambda _: setattr(c.probes, 'router', report))
        original = c.probes.command
        expected = [STRICT_ROUTER_CALL] if router_only else STRICT_POLICY_CALLS

        def probe(args, timeout):
            if c.probes.router == report and args[-1] == '/sbin/iwconfig ath0':
                at_antenna(clock, args, timeout)
            return original(args, timeout)

        with patch.object(c.probes, 'command', side_effect=probe):
            with self.assertRaisesRegex(Interrupted, r'uplink:metered-uplink\]$'):
                self.repo.network_guard()
            self.assertEqual(clock.events, [])
            self.assertEqual(c.calls, expected)
            c.calls.clear()
            c.probes.router = DISCONNECTING
            with self.assertRaisesRegex(Interrupted, r'uplink:metered-uplink\]$'):
                self.repo.network_guard()
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(c.calls, [*STRICT_LINK_CALLS, *expected])
        self.assertEqual(sum(clock.sleeps), 5)
        self.assertIn('admission retry gave up attempts=1', self.diagnostics_text)
        self.assertNotIn(METERED, self.diagnostics_text)

    def test_known_starwan_beats_inner_antenna_ssh_timeout(self):
        def ssh_timeout(_clock, args, timeout):
            raise subprocess.TimeoutExpired(args, timeout, output=SENSITIVE)

        report = OFFLINE.replace('starwan {"up":false}', 'starwan {"up":true}')
        self.assert_early_metered_denial(report, ssh_timeout, router_only=True)

    def test_known_metered_standby_beats_antenna_freshness_expiry(self):
        def stall(clock, _args, _timeout):
            clock.now += 31

        report = with_lifiwan(OFFLINE, METERED, tracker='offline')
        self.assert_early_metered_denial(report, stall)

    def test_monotonic_jump_during_last_route_probe_cannot_admit(self):
        self.start_transition(ROUTER)
        clock = self.fake_clock(paused=False)
        original = self.commands.run

        def slow_route(name, *args, **kwargs):
            result = original(name, *args, **kwargs)
            if name == 'route':
                clock.now += 31
            return result

        with (patch.object(self.commands, 'run', side_effect=slow_route),
              self.assertRaisesRegex(Interrupted, r'uplink:stale-evidence\]$')):
            self.repo.network_guard()
        self.assertEqual(self.commands.calls[-1], STATUS_CALL)
        self.assertEqual(clock.events, ['pause-failed'])
        self.assertEqual(clock.sleeps, [])
