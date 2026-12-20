"""Which clientwan link-down shapes may pause a verified transfer, and which stay hard refusals.

The router's iwinfo reports the station's own address as its BSSID, so a
disassociated station shows only a missing SSID; with netifd's carrier off that
is link-down evidence, and with carrier on or unreadable the station is
reassociating with no identity yet. After a lost DHCP lease mwan3track reports
the tracker disabled; only an interface netifd also reports down makes that
link-down evidence. Every shape here is a refusal: none can admit a transfer,
it can only keep one paused.
"""
import unittest
from unittest.mock import patch

import offsite_remote
from offsite_remote import PausedRetryOnly, RemoteRepository, uplink_command_refusal
from offsite_repository import Interrupted
from offsite_unlimited import EVIDENCE_DETAIL_PREFIX, ROUTER_FLAG
from pi.tests.backup import test_offsite_unlimited as base
from pi.tests.backup.offsite_remote_fixtures import RetryClock

ROUTER, LINK_DOWN, ACTIVE_MEMBER, PIN = base.ROUTER, base.LINK_DOWN, base.ACTIVE_MEMBER, base.PIN
ONLINE_TRACKER = base.ONLINE_TRACKER
SSID_FIELD = f'"ssid":"{PIN}",'
CARRIER_UP = '"carrier":true'
# Disassociated: no SSID, BSSID still the station's own (nonzero) address, carrier off.
NO_SSID_DOWN = ROUTER.replace(SSID_FIELD, '').replace(CARRIER_UP, '"carrier":false')
DEVICE_ROW = 'DEVICE sta0 {"present":true,"carrier":false}'
# Reassociating: still no SSID, but netifd's carrier on or its record unusable.
NO_SSID_UP = NO_SSID_DOWN.replace('"carrier":false', CARRIER_UP)
NO_IDENTITY = {
    'no-ssid-carrier-up': (NO_SSID_UP,),
    'no-ssid-carrier-unknown': (NO_SSID_DOWN.replace(DEVICE_ROW, 'DEVICE sta0 null'),
                                NO_SSID_DOWN.replace('"present":true', '"present":false'),
                                NO_SSID_DOWN.replace('"carrier":false', '"carrier":0'),
                                NO_SSID_DOWN.replace('"carrier":false', '"carrier":"false"')),
}
# Present but not the pinned SSID: a real network that is not the approved one.
OTHER_SSID = ROUTER.replace(f'"ssid":"{PIN}"', '"ssid":"denlink"')
DISABLED = 'clientwan is disabled and tracking is paused (31)'
DISABLED_DOWN = LINK_DOWN.replace(ONLINE_TRACKER, DISABLED)
TRACKERS = {
    'online': ONLINE_TRACKER,
    'offline': 'clientwan is offline and tracking is active (1)',
    'connecting': 'clientwan is connecting and tracking is active (3)',
    'disconnecting': 'clientwan is disconnecting and tracking is active',
}
DEGRADED_MEMBERS = (ACTIVE_MEMBER, '', ' unreachable\n', ' clientwan (67.5%)\n')


def detail(link, tracker, radio):
    return f'link={link} tracker={tracker} radio={radio}'


class LinkDownShapeTests(unittest.TestCase):
    assert_probe_reason = base.CollectorTests.assert_probe_reason

    def probe(self, report, reason, check=None, *, expected_detail=None):
        probes = base.Probes()
        probes.router = report
        self.assert_probe_reason(probes, reason, check, detail=expected_detail)

    def test_missing_ssid_with_carrier_off_is_offline_in_every_tracker_state(self):
        for tracker, line in TRACKERS.items():
            for member in DEGRADED_MEMBERS:
                with self.subTest(tracker=tracker, member=member):
                    report = NO_SSID_DOWN.replace(ONLINE_TRACKER, line).replace(ACTIVE_MEMBER, member)
                    self.probe(report, 'clientwan-offline',
                               expected_detail=detail('up', tracker, 'no-ssid-carrier-down'))

    def test_missing_ssid_with_carrier_on_or_unknown_is_offline_in_every_tracker_state(self):
        for radio, reports in NO_IDENTITY.items():
            for report in reports:
                for tracker, line in TRACKERS.items():
                    for member in DEGRADED_MEMBERS:
                        with self.subTest(radio=radio, report=report, tracker=tracker, member=member):
                            self.probe(report.replace(ONLINE_TRACKER, line).replace(ACTIVE_MEMBER, member),
                                       'clientwan-offline', expected_detail=detail('up', tracker, radio))

    def test_missing_ssid_with_carrier_on_never_lets_another_uplink_carry_traffic(self):
        for old, new, check in (
            (ACTIVE_MEMBER, ' wan (100%)\n', 'ipv4-policy'),
            (ACTIVE_MEMBER, ' clientwan (50%)\n wan (50%)\n', 'ipv4-policy'),
            (ACTIVE_MEMBER, ' unreachable\n lifiwan (100%)\n', 'ipv4-policy'),
        ):
            with self.subTest(new=new):
                self.probe(NO_SSID_UP.replace(old, new), 'policy-rejected', check,
                           expected_detail=detail('up', 'online', 'no-ssid-carrier-up'))
        self.probe(NO_SSID_UP.replace(ONLINE_TRACKER, DISABLED), 'policy-rejected', 'trackers',
                   expected_detail=detail('up', 'disabled', 'no-ssid-carrier-up'))
        for old, new, check in (('lifiwan {"up":false}', 'lifiwan {"up":true}', 'lifiwan-up'),
                                ('starwan {"up":false}', 'starwan {"up":true}', 'starwan-up')):
            with self.subTest(new=new):
                self.probe(NO_SSID_UP.replace(old, new, 1), 'policy-rejected', check)

    def test_existing_zero_bssid_and_link_down_shapes_name_their_evidence(self):
        self.probe(base.ZERO_BSSID, 'clientwan-offline', expected_detail=detail('up', 'online', 'zero-bssid'))
        self.probe(LINK_DOWN, 'clientwan-offline', expected_detail=detail('down', 'online', 'link-down'))

    def test_disabled_tracker_with_link_down_is_offline_with_no_route_or_clientwan_only(self):
        for member in DEGRADED_MEMBERS:
            for mask in ('', ' (31)', ' (16)'):
                with self.subTest(member=member, mask=mask):
                    report = DISABLED_DOWN.replace(ACTIVE_MEMBER, member).replace(' (31)', mask)
                    self.probe(report, 'clientwan-offline', expected_detail=detail('down', 'disabled', 'link-down'))

    def test_disabled_tracker_never_lets_another_uplink_carry_traffic(self):
        for old, new, check in (
            (ACTIVE_MEMBER, ' wan (100%)\n', 'ipv4-policy'),
            (ACTIVE_MEMBER, ' clientwan (50%)\n wan (50%)\n', 'ipv4-policy'),
            (ACTIVE_MEMBER, ' unreachable\n lifiwan (100%)\n', 'ipv4-policy'),
            (ACTIVE_MEMBER, ' clientwan (100%)\n starwan (0%)\n', 'ipv4-policy'),
        ):
            with self.subTest(new=new):
                self.probe(DISABLED_DOWN.replace(old, new), 'policy-rejected', check,
                           expected_detail=detail('down', 'disabled', 'link-down'))
        for old, new, check in (('lifiwan {"up":false}', 'lifiwan {"up":true}', 'lifiwan-up'),
                                ('starwan {"up":false}', 'starwan {"up":true}', 'starwan-up'),
                                ('wan is offline', 'wan is disabled', 'wan-not-tracked-offline')):
            with self.subTest(new=new):
                self.probe(DISABLED_DOWN.replace(old, new, 1), 'policy-rejected', check)

    def test_disabled_tracker_needs_link_down_and_paused_tracking(self):
        self.probe(ROUTER.replace(ONLINE_TRACKER, DISABLED), 'policy-rejected', 'trackers',
                   expected_detail=detail('up', 'disabled', 'associated'))
        self.probe(NO_SSID_DOWN.replace(ONLINE_TRACKER, DISABLED), 'policy-rejected', 'trackers',
                   expected_detail=detail('up', 'disabled', 'no-ssid-carrier-down'))
        for line in ('clientwan is disabled and tracking is active (31)',
                     'clientwan is disabled 00h:00m:01s, uptime 00h:00m:02s and tracking is paused',
                     'clientwan is disabled and tracking is paused (32)'):
            with self.subTest(line=line):
                self.probe(LINK_DOWN.replace(ONLINE_TRACKER, line), 'policy-rejected', 'trackers')

    def test_ambiguous_or_malformed_station_rows_stay_hard_refusals_naming_the_field(self):
        device_row = DEVICE_ROW
        for report, radio in (
            (NO_SSID_DOWN.replace('"mode":"Client"', '"mode":"Master"'), 'bad-mode'),
            (NO_SSID_UP.replace('"mode":"Client"', '"mode":"Master"'), 'bad-mode'),
            (NO_SSID_DOWN.replace('"mode":"Client",', ''), 'bad-mode'),
            (NO_SSID_DOWN.replace('02:00:00:00:00:01', 'ff:ff:ff:ff:ff:ff'), 'bad-bssid'),
            (NO_SSID_DOWN.replace(',"bssid":"02:00:00:00:00:01"', ''), 'bad-bssid'),
            (NO_SSID_DOWN.replace('{"mode"', '{"ssid":"","mode"'), 'bad-ssid'),
            (NO_SSID_DOWN.replace('{"mode"', '{"ssid":null,"mode"'), 'bad-ssid'),
            (NO_SSID_UP.replace('{"mode"', '{"ssid":"","mode"'), 'bad-ssid'),
            (NO_SSID_UP.replace('02:00:00:00:00:01', 'ff:ff:ff:ff:ff:ff'), 'bad-bssid'),
            (NO_SSID_DOWN.replace('RADIO sta0 {', 'RADIO sta0 ['), 'bad-json'),
            (NO_SSID_DOWN.replace('{"mode"', '{"mode":"Client","mode"'), 'bad-json'),
            (NO_SSID_DOWN.replace(device_row, 'DEVICE sta0 {"carrier":false,"carrier":false}'), 'bad-json'),
            (NO_SSID_DOWN.replace(device_row, 'DEVICE sta1 {"present":true,"carrier":false}'), 'bad-device'),
            (NO_SSID_DOWN.replace(device_row, 'RADIO sta0 {"present":true,"carrier":false}'), 'bad-device'),
            (ROUTER.replace('"mode":"Client"', '"mode":"Master"'), 'bad-mode'),
            (ROUTER.replace(PIN, 'x' * 33), 'bad-ssid'),
        ):
            for tracker in ('online', 'disconnecting'):
                with self.subTest(radio=radio, tracker=tracker, report=report):
                    self.probe(report.replace(ONLINE_TRACKER, TRACKERS[tracker]), 'policy-rejected',
                               'radio-identity', expected_detail=detail('up', tracker, radio))
        # A missing or extra station row is caught with the interface rows, before any radio field.
        for report in (NO_SSID_DOWN.replace(device_row + '\n', ''), NO_SSID_DOWN + device_row + '\n'):
            with self.subTest(report=report):
                self.probe(report, 'policy-rejected', 'interface-status')
        self.probe(LINK_DOWN + device_row + '\n', 'policy-rejected', 'interface-status')
        self.probe(LINK_DOWN + ROUTER[ROUTER.index('RADIO '):], 'policy-rejected', 'radio-identity',
                   expected_detail=detail('down', 'online', 'bad-rows'))

    def test_carrier_is_not_consulted_while_the_station_reports_an_ssid(self):
        probes = base.Probes()
        for row in ('{"present":true,"carrier":false}', 'null', '{}'):
            with self.subTest(row=row):
                probes.router = ROUTER.replace('{"present":true,"carrier":true}', row)
                self.assertEqual(probes.collect()['wireless_uplinks']['clientwan']['ssid_verified'], PIN)


class RelayTests(unittest.TestCase):
    def relay(self, raw):
        diagnostics = []
        return uplink_command_refusal(raw, diagnostics), diagnostics

    def test_only_a_closed_vocabulary_detail_is_relayed(self):
        offline = '{"error":"uplink inspection failed","reason":"clientwan-offline"}'
        line = EVIDENCE_DETAIL_PREFIX + detail('down', 'disabled', 'link-down')
        self.assertEqual(self.relay(f'{line}\n{offline}'), (PausedRetryOnly('uplink:clientwan-offline'), [line]))
        for bad in (detail('down', 'disabled', PIN), detail('down', 'unknown', 'link-down'),
                    detail('sideways', 'offline', 'link-down'), detail('down', 'offline', 'link-down') + ' x',
                    detail('down', 'offline', 'link-down').replace(' ', '  ')):
            with self.subTest(bad=bad):
                self.assertEqual(self.relay(f'{EVIDENCE_DETAIL_PREFIX}{bad}\n{offline}'), ('uplink:exit', []))
        rejected = '{"error":"uplink inspection failed","reason":"policy-rejected"}'
        policy = f'{base.POLICY_DIAGNOSTIC}radio-identity'
        line = EVIDENCE_DETAIL_PREFIX + detail('up', 'online', 'bad-ssid')
        self.assertEqual(self.relay(f'{policy}\n{line}\n{rejected}'), ('uplink:policy-rejected', [policy, line]))
        line = EVIDENCE_DETAIL_PREFIX + detail('up', 'online', 'no-ssid-carrier-up')
        self.assertEqual(self.relay(f'{line}\n{offline}'), (PausedRetryOnly('uplink:clientwan-offline'), [line]))
        # The detail never precedes the policy line, and a hard check never pauses.
        self.assertEqual(self.relay(f'{line}\n{policy}\n{rejected}'), ('uplink:exit', []))
        self.assertEqual(self.relay(f'{policy}\n{line}\n{offline}'), ('uplink:exit', []))


class LinkDownRetryTests(RetryClock, unittest.TestCase):
    setUp = base.GuardTests.setUp

    def start(self, report):
        self.repo.verify()
        self.commands.calls.clear()
        self.commands.probes.router = report
        self.lines = []
        self.enterContext(patch.object(offsite_remote, '_write_diagnostics', self.capture_diagnostics))

    def test_verified_transfer_pauses_through_each_link_down_shape_and_resumes_on_a_full_pass(self):
        for name, report, evidence in (
            ('no-ssid', NO_SSID_DOWN.replace(ONLINE_TRACKER, TRACKERS['disconnecting']),
             detail('up', 'disconnecting', 'no-ssid-carrier-down')),
            ('disabled', DISABLED_DOWN.replace(ACTIVE_MEMBER, ' unreachable\n'),
             detail('down', 'disabled', 'link-down')),
        ):
            with self.subTest(name=name):
                self.start(report)
                clock = self.fake_clock(after_pause=lambda _: setattr(self.commands.probes, 'router', ROUTER))
                self.repo.network_guard()
                self.assertEqual(clock.events, ['paused', 'resumed'])
                self.assertEqual(self.commands.calls[-1], ('uplink', (base.ANTENNA_FLAG,)))
                self.assertEqual(self.lines[0], EVIDENCE_DETAIL_PREFIX + evidence)
                self.assertIn('[after-identity-verification:uplink:clientwan-offline]', self.diagnostics_text)
                self.assertNotIn(PIN, self.diagnostics_text)

    def test_a_long_outage_still_stops_when_the_window_ends(self):
        self.start(DISABLED_DOWN)
        clock = self.fake_clock()
        with self.assertRaisesRegex(Interrupted, r'\[after-identity-verification:uplink:clientwan-offline\]'):
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(sum(clock.sleeps), 225)
        self.assertEqual(self.commands.calls, [('uplink', (ROUTER_FLAG,))] * 17)

    def test_link_down_at_start_stops_without_pausing(self):
        for report in (DISABLED_DOWN, NO_SSID_DOWN):
            with self.subTest(report=report):
                self.commands.probes.router = report
                self.commands.calls.clear()
                self.repo = RemoteRepository(self.f.cfg, self.commands, self.f.label)
                self.repo.require_unlimited(self.schedule)
                clock = self.fake_clock()
                with self.assertRaisesRegex(Interrupted, r'\[before-identity-verification:uplink:clientwan-offline\]'):
                    self.repo.network_guard()
                self.assertEqual(clock.events, [])
                self.assertEqual(self.commands.calls, [('uplink', (ROUTER_FLAG,))])
                self.assertFalse(self.commands.restic)

    def test_a_hard_station_refusal_logs_its_field_and_never_pauses(self):
        self.start(NO_SSID_UP.replace('{"mode"', '{"ssid":"","mode"'))
        clock = self.fake_clock()
        with self.assertRaisesRegex(Interrupted, r'uplink:policy-rejected\]$'):
            self.repo.network_guard()
        self.assertEqual(clock.events, [])
        self.assertEqual(self.lines, [f'{base.POLICY_DIAGNOSTIC}radio-identity',
                                      EVIDENCE_DETAIL_PREFIX + detail('up', 'online', 'bad-ssid')])


class NoIdentityRetryTests(RetryClock, unittest.TestCase):
    """A station reporting no SSID with carrier on is reassociating: wait while paused, never admit."""
    setUp = base.GuardTests.setUp
    start = LinkDownRetryTests.start

    def test_verified_transfer_pauses_through_no_identity_and_resumes_on_the_pinned_ssid(self):
        # One report per collector run: the refusal that starts the pause, two
        # paused passes still without an SSID, then the pinned SSID back.
        reports = iter([NO_SSID_UP.replace(ONLINE_TRACKER, TRACKERS['disconnecting']), NO_SSID_UP,
                        NO_SSID_UP.replace(ONLINE_TRACKER, TRACKERS['connecting']), ROUTER])
        self.start(None)
        run = self.commands.run

        def collector_run(name, *args, **kwargs):
            if (name, args) == ('uplink', (ROUTER_FLAG,)):
                self.commands.probes.router = next(reports)
            return run(name, *args, **kwargs)

        self.enterContext(patch.object(self.commands, 'run', collector_run))
        clock = self.fake_clock()
        self.repo.network_guard()
        self.assertEqual(clock.events, ['paused', 'resumed'])
        self.assertEqual(next(reports, 'done'), 'done')
        self.assertEqual(self.commands.calls.count(('uplink', (ROUTER_FLAG,))), 4)
        self.assertEqual(self.commands.calls[-1], ('uplink', (base.ANTENNA_FLAG,)))
        self.assertEqual(self.lines[:2], [
            EVIDENCE_DETAIL_PREFIX + detail('up', 'disconnecting', 'no-ssid-carrier-up'),
            'offsite: admission retry starting [after-identity-verification:uplink:clientwan-offline]'
            + self.lines[1].partition(']')[2]])
        self.assertIn(EVIDENCE_DETAIL_PREFIX + detail('up', 'connecting', 'no-ssid-carrier-up'), self.lines)
        self.assertIn('attempt=3 ', self.diagnostics_text)
        self.assertIn('admission check retried after [after-identity-verification:uplink:clientwan-offline]'
                      ' (attempt 3)', self.diagnostics_text)
        self.assertNotIn('policy-rejected', self.diagnostics_text)
        self.assertNotIn(PIN, self.diagnostics_text)

    def test_no_identity_past_the_window_gives_up_without_resuming(self):
        self.start(NO_SSID_UP)
        clock = self.fake_clock()
        with self.assertRaisesRegex(Interrupted, r'\[after-identity-verification:uplink:clientwan-offline\]$'):
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(sum(clock.sleeps), 225)
        self.assertEqual(self.commands.calls, [('uplink', (ROUTER_FLAG,))] * 17)
        self.assertIn('admission retry gave up attempts=16', self.diagnostics_text)

    def test_an_ssid_that_is_not_the_pin_gives_up_on_the_first_paused_pass(self):
        self.start(NO_SSID_UP)
        clock = self.fake_clock(after_pause=lambda _: setattr(self.commands.probes, 'router', OTHER_SSID))
        with self.assertRaisesRegex(Interrupted, r'\[after-identity-verification:uplink:invalid-response\]$'):
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(self.commands.calls, [('uplink', (ROUTER_FLAG,))] * 2)
        self.assertIn('admission retry gave up attempts=1', self.diagnostics_text)
        self.assertNotIn('denlink', self.diagnostics_text)

    def test_an_ssid_that_is_not_the_pin_stops_a_verified_transfer_without_pausing(self):
        self.start(OTHER_SSID)
        clock = self.fake_clock()
        with self.assertRaisesRegex(Interrupted, r'\[after-identity-verification:uplink:invalid-response\]$'):
            self.repo.network_guard()
        self.assertEqual(clock.events, [])
        self.assertEqual(self.commands.calls, [('uplink', (ROUTER_FLAG,))])

    def test_no_identity_before_verification_refuses_without_retrying(self):
        for reports in NO_IDENTITY.values():
            for report in reports:
                with self.subTest(report=report):
                    self.commands.probes.router = report
                    self.commands.calls.clear()
                    self.repo = RemoteRepository(self.f.cfg, self.commands, self.f.label)
                    self.repo.require_unlimited(self.schedule)
                    clock = self.fake_clock()
                    with self.assertRaisesRegex(Interrupted,
                                                r'\[before-identity-verification:uplink:clientwan-offline\]$'):
                        self.repo.network_guard()
                    self.assertEqual(clock.events, [])
                    self.assertEqual(self.commands.calls, [('uplink', (ROUTER_FLAG,))])
                    self.assertFalse(self.commands.restic)


if __name__ == '__main__':
    unittest.main()
