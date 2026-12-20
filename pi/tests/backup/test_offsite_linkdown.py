"""Which clientwan link-down shapes may pause a verified transfer, and which stay hard refusals.

The router's iwinfo reports the station's own address as its BSSID, so a
disassociated station shows only a missing SSID; with netifd's carrier off that
is link-down evidence, and with carrier on or unreadable the station is
reassociating with no identity yet. After a lost DHCP lease mwan3track reports
the tracker disabled; only an interface netifd also reports down makes that
link-down evidence. Every shape here is a refusal: none can admit a transfer,
it can only keep one paused.
"""
from dataclasses import replace
import time
import unittest
from unittest.mock import patch

import offsite_remote
from offsite_remote import PausedRetryOnly, RemoteRepository, uplink_command_refusal
from offsite_repository import CommandTimedOut, Interrupted
from offsite_unlimited import ANTENNA_END, ANTENNA_MEMBER_FLAG, EVIDENCE_DETAIL_PREFIX, ROUTER_FLAG
from pi.tests.backup import test_offsite_unlimited as base
from pi.tests.backup.offsite_remote_fixtures import RetryClock
from shared.metered.admission import cloud_permits
from shared.metered.config import first_run_config
from shared.metered.records import HostPolicy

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
OTHER_SSID = ROUTER.replace(PIN, base.SENSITIVE)
METERED_SSID = ROUTER.replace(PIN, base.METERED)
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

    def test_up_non_member_without_identity_still_refuses(self):
        report = base.with_lifiwan(NO_SSID_UP.replace(ACTIVE_MEMBER, ' lifiwan (100%)\n'), 'other-ssid')
        self.probe(report, 'clientwan-offline', expected_detail=detail('up', 'online', 'no-ssid-carrier-up'))
        self.probe(NO_SSID_UP.replace(ONLINE_TRACKER, DISABLED), 'policy-rejected', 'trackers',
                   expected_detail=detail('up', 'disabled', 'no-ssid-carrier-up'))
        self.probe(NO_SSID_UP.replace('starwan {"up":false}', 'starwan {"up":true}'),
                   'metered-uplink', 'starwan-up')

    def test_existing_zero_bssid_and_link_down_shapes_name_their_evidence(self):
        self.probe(base.ZERO_BSSID, 'clientwan-offline', expected_detail=detail('up', 'online', 'zero-bssid'))
        self.probe(LINK_DOWN, 'clientwan-offline', expected_detail=detail('down', 'online', 'link-down'))

    def test_disabled_tracker_with_link_down_is_offline_with_no_route_or_clientwan_only(self):
        for member in DEGRADED_MEMBERS:
            for mask in ('', ' (31)', ' (16)'):
                with self.subTest(member=member, mask=mask):
                    report = DISABLED_DOWN.replace(ACTIVE_MEMBER, member).replace(' (31)', mask)
                    self.probe(report, 'clientwan-offline', expected_detail=detail('down', 'disabled', 'link-down'))

    def test_disabled_member_and_invalid_policy_still_refuse(self):
        self.probe(DISABLED_DOWN.replace(ACTIVE_MEMBER, ' clientwan (50%)\n lifiwan (50%)\n'),
                   'uplink-offline')
        for members in (' unreachable\n lifiwan (100%)\n', ' clientwan (100%)\n starwan (0%)\n'):
            self.probe(DISABLED_DOWN.replace(ACTIVE_MEMBER, members), 'policy-rejected', 'ipv4-policy',
                       expected_detail=detail('down', 'disabled', 'link-down'))
        self.probe(DISABLED_DOWN.replace('wan is offline', 'wan is disabled'), 'policy-rejected',
                   'wan-not-tracked-offline')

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
                self.assertEqual(self.commands.calls[-1][0], 'route')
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
        self.assertEqual(self.commands.calls, base.STRICT_LINK_CALLS * 17)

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
                self.assertEqual(self.commands.calls, base.STRICT_LINK_CALLS)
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

    def test_verified_transfer_pauses_through_no_identity_and_resumes_on_another_unmetered_ssid(self):
        # One report per collector run: the refusal that starts the pause, two
        # paused passes still without an SSID, then a different unmetered SSID.
        reports = iter([NO_SSID_UP.replace(ONLINE_TRACKER, TRACKERS['disconnecting']), NO_SSID_UP,
                        NO_SSID_UP.replace(ONLINE_TRACKER, TRACKERS['connecting']), OTHER_SSID])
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
        self.assertEqual(self.commands.calls[-1][0], 'route')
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
        self.assertEqual(self.commands.calls, base.STRICT_LINK_CALLS * 17)
        self.assertIn('admission retry gave up attempts=16', self.diagnostics_text)

    def test_metered_ssid_gives_up_on_the_first_paused_pass(self):
        self.start(NO_SSID_UP)
        self.commands.policy['config']['metered_ssids'] = [base.METERED]
        clock = self.fake_clock(after_pause=lambda _: setattr(self.commands.probes, 'router', METERED_SSID))
        with self.assertRaisesRegex(Interrupted, r'\[after-identity-verification:uplink:metered-uplink\]$'):
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(self.commands.calls, [*base.STRICT_LINK_CALLS, *base.STRICT_POLICY_CALLS])
        self.assertIn('admission retry gave up attempts=1', self.diagnostics_text)
        self.assertNotIn(base.METERED, self.diagnostics_text)

    def test_metered_ssid_stops_a_verified_transfer_without_pausing(self):
        self.start(METERED_SSID)
        self.commands.policy['config']['metered_ssids'] = [base.METERED]
        clock = self.fake_clock()
        with self.assertRaisesRegex(Interrupted, r'\[after-identity-verification:uplink:metered-uplink\]$'):
            self.repo.network_guard()
        self.assertEqual(clock.events, [])
        self.assertEqual(self.commands.calls, base.STRICT_POLICY_CALLS)

    def test_mixed_metered_and_offline_stops_at_first_paused_pass_in_both_member_orders(self):
        for report in base.mixed_metered_rows():
            with self.subTest(report=report):
                self.commands.probes.router = ROUTER
                self.start(NO_SSID_UP)
                self.commands.policy['config']['metered_ssids'] = [base.METERED]
                self.commands.admit = {'allowed': False, 'reason': 'selected uplink is not online'}
                clock = self.fake_clock(after_pause=lambda _, mixed=report: setattr(self.commands.probes, 'router', mixed))
                with self.assertRaisesRegex(Interrupted, r'uplink:metered-uplink\]$'):
                    self.repo.network_guard()
                self.assertEqual(clock.events, ['paused'])
                self.assertEqual(self.commands.calls, [*base.STRICT_LINK_CALLS, *base.STRICT_POLICY_CALLS])
                self.assertIn('admission retry gave up attempts=1', self.diagnostics_text)
                self.assertIn('offsite: lifiwan evidence: link=up tracker=online radio=associated', self.diagnostics_text)
                self.assertNotIn(base.METERED, self.diagnostics_text)
                self.commands.admit = {'allowed': True, 'reason': 'unmetered'}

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
                    self.assertEqual(self.commands.calls, base.STRICT_LINK_CALLS)
                    self.assertFalse(self.commands.restic)



class AlternateUplinkTests(unittest.TestCase):
    setUp = base.GuardTests.setUp

    def admit(self, report):
        self.commands.probes.router = report
        self.repo.network_guard()
        evidence = self.commands.metering_inputs[-1]
        config = replace(first_run_config(), metered_ssids=[base.METERED])
        self.assertEqual(cloud_permits(evidence, config, HostPolicy(), None, time.time(), base.REMOTE_CONSUMER),
                         (True, 'unmetered'))
        return evidence

    def refuse(self, report, reason='uplink:metered-uplink'):
        self.commands.probes.router = report
        self.commands.metering_inputs.clear()
        with (patch.object(offsite_remote, '_write_diagnostics') as diagnostics,
              self.assertRaisesRegex(Interrupted, rf'{reason}\]$')):
            self.repo.network_guard()
        self.assertFalse(self.commands.metering_inputs)
        for private in (PIN, base.METERED, base.WAN_SSID, '02:00:00:00:00:02'):
            self.assertNotIn(private, repr(diagnostics.call_args))
        return diagnostics.call_args.args[0] if diagnostics.called else []

    def test_wan_only_and_then_mixed_unmetered_admit_with_one_antenna_read_per_guard(self):
        probes = self.commands.probes
        self.commands.policy['config']['metered_ssids'] = [base.METERED]
        for report, members in ((base.selected_wan(LINK_DOWN), [{'name': 'wan', 'percent': 100}]),
                                (base.selected_wan(rows=' clientwan (50.1%)\n wan (49.9%)\n'),
                                 [{'name': 'clientwan', 'percent': 50.1}, {'name': 'wan', 'percent': 49.9}])):
            with self.subTest(members=members):
                probes.calls.clear()
                self.commands.calls.clear()
                evidence = self.admit(report)
                self.assertEqual(evidence['router']['route_members'], members)
                self.assertEqual(evidence['ubnt'], {'reachable': True, 'connected': True,
                                                    'ssid_configured': base.WAN_SSID,
                                                    'ssid_verified': base.WAN_SSID})
                self.assertEqual([name for name, _, _ in probes.calls], ['ipv4', 'ipv6', 'router', 'member_antenna'])
                self.assertLess(self.commands.calls.index(('uplink', (ANTENNA_MEMBER_FLAG,))),
                                self.commands.calls.index(base.ADMIT_CALL))

    def test_antenna_metered_denial_beats_other_members_missing_identity(self):
        c = self.commands
        c.policy['config']['metered_ssids'] = [base.METERED]
        c.probes.member_antenna = c.probes.member_antenna.replace(base.WAN_SSID, base.METERED)
        wan_only = base.selected_wan(LINK_DOWN)
        mixed = base.selected_wan(NO_SSID_UP, rows=' wan (20%)\n clientwan (80%)\n')
        for report in (wan_only, mixed):
            diagnostics = self.refuse(report)
            self.assertIn('offsite: wan evidence: link=up tracker=online radio=associated', diagnostics)

    def test_antenna_malformed_or_disagreeing_fields_never_admit(self):
        c = self.commands
        report = base.selected_wan(LINK_DOWN)
        original = c.probes.member_antenna
        ap = 'Access Point: 02:00:00:00:00:02'
        cases = (('missing ESSID', original.replace(f'ESSID:"{base.WAN_SSID}"', '')),
                 ('duplicate ESSID', original.replace('IEEE 802.11ng', 'ESSID:"duplicate"')),
                 ('target missing', original.replace(f'\n{base.WAN_SSID}\n', '\n')),
                 ('duplicate target', original.replace(ANTENNA_END, f'{base.WAN_SSID}\n{ANTENNA_END}')),
                 ('target mismatch', original.replace(base.WAN_SSID, 'other-ssid', 1)),
                 ('AP missing', original.replace(ap, '')),
                 ('AP duplicate', original.replace(ap, f'{ap}\n {ap}')),
                 ('AP truncated', original.replace(ap, 'Access Point: 02:00:00')),
                 ('AP in SSID only', original.replace(ap, '').replace(base.WAN_SSID, ap)),
                 ('AP in SSID and driver', original.replace(base.WAN_SSID, ap)),
                 ('AP in a second interface stanza', original.replace(' Mode:', 'ath1\n Mode:')),
                 ('broadcast AP', original.replace('02:00:00:00:00:02', 'ff:ff:ff:ff:ff:ff')),
                 ('truncated output', original.removesuffix(f'{ANTENNA_END}\n')))
        for name, output in cases:
            with self.subTest(name=name):
                c.probes.member_antenna = output
                self.refuse(report, 'antenna:exit')
        c.probes.member_antenna = original
        c.probes.failed = 'member_antenna'
        self.refuse(report, 'antenna:exit')

    def test_lifiwan_verified_admits_and_missing_identity_refuses(self):
        report = base.with_lifiwan(LINK_DOWN.replace(ACTIVE_MEMBER, ' lifiwan (100%)\n'), base.SENSITIVE)
        self.admit(report)
        self.refuse(report.replace(f'"ssid":"{base.SENSITIVE}",', ''), 'uplink:uplink-offline')

    def test_metered_up_non_members_refuse_even_when_the_selected_uplink_is_unmetered(self):
        self.commands.policy['config']['metered_ssids'] = [base.METERED]
        lifi_only = base.with_lifiwan(ROUTER.replace(ACTIVE_MEMBER, ' lifiwan (100%)\n'), base.SENSITIVE)
        client_only = base.with_lifiwan(ROUTER, base.SENSITIVE, tracker='offline')
        for report in (lifi_only, client_only):
            self.admit(report)
        self.refuse(lifi_only.replace(PIN, base.METERED))
        self.refuse(client_only.replace(base.SENSITIVE, base.METERED))
        self.commands.probes.antenna = (base.ANTENNA.replace('Not-Associated', '02:00:00:00:00:02')
                                       .replace(base.WAN_SSID, base.METERED))
        self.refuse(ROUTER)

    def test_known_metered_station_or_starwan_beats_secondary_probe_timeout(self):
        self.commands.policy['config']['metered_ssids'] = [base.METERED]
        original = self.commands.run
        for probe, report in ((('uplink', (base.ANTENNA_FLAG,)), METERED_SSID),
                              (base.STATUS_CALL, ROUTER.replace('starwan {"up":false}', 'starwan {"up":true}'))):
            def timeout(name, *args, **kwargs):
                if (name, args) == probe:
                    raise CommandTimedOut(base.SENSITIVE)
                return original(name, *args, **kwargs)

            with self.subTest(probe=probe), patch.object(self.commands, 'run', timeout):
                self.refuse(report)

    def test_starwan_is_terminal_when_up_or_selected_without_an_ssid(self):
        for report, check in ((ROUTER.replace('starwan {"up":false}', 'starwan {"up":true}'), 'starwan-up'),
                              (ROUTER.replace(ACTIVE_MEMBER, ' starwan (100%)\n'), 'starwan-member')):
            self.assertIn(f'{base.POLICY_DIAGNOSTIC}{check}', self.refuse(report))

if __name__ == '__main__':
    unittest.main()
