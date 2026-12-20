"""Protects sampled unlimited-only admission, not packet enforcement or real hardware.

A malformed row, usable standby or policy override must not let a repository
command run or continue, even if other probes would say it was safe.
"""
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from copy import deepcopy
from functools import partial
from io import StringIO
import json
import os
import subprocess
import time
from typing import Callable, Optional
import unittest
from unittest.mock import patch

import icloud_uplink
import offsite_remote
import offsite_unlimited as strict
from offsite_config import REMOTE_CONSUMER
from offsite_remote import PEER_PING_ARGS, RemoteRepository
from offsite_repository import CommandFailed, CommandTimedOut, Commands, Interrupted, durable_json, records
from offsite_schedule_state import SCHEDULE
from offsite_unlimited import ANTENNA_FLAG, EVIDENCE_DETAIL_PREFIX, ROUTER_FLAG, parse_evidence_detail
from pi.tests.backup.offsite_remote_fixtures import RetryClock, SECRET, SmbFixture
from shared.metered.admission import cloud_permits
from shared.metered.config import first_run_config
from shared.metered.records import HostPolicy

PIN = 'private-test-pin'
SENSITIVE = 'private-probe-data'
ROUTER = '''__OFFSITE_ROUTER__
balanced
unreachable
mwan3.default_rule_v4=rule
__POLICIES__
Current ipv4 policies:
balanced:
 clientwan (100%)
wan_only:
 unreachable

Current ipv6 policies:
balanced:
 unreachable
__INTERFACES__
Interface status:
 interface wan is offline 00h:00m:00s, uptime 94h:02m:31s and tracking is active
 interface clientwan is online and tracking is active (online 07h:37m:37s, uptime 11h:02m:34s)
 interface lifiwan is offline and tracking is paused
__DEVICES__
network.interface.lan
network.interface.clientwan
network.interface.wan
network.interface.lifiwan
network.interface.starwan
network.interface.loopback
__STATES__
wan {"up":true}
lifiwan {"up":false}
starwan {"up":false}
clientwan {"up":true,"l3_device":"sta0"}
RADIO sta0 {"ssid":"private-test-pin","mode":"Client","bssid":"02:00:00:00:00:01"}
DEVICE sta0 {"present":true,"carrier":true}
'''
ONLINE_TRACKER = 'clientwan is online and tracking is active (online 07h:37m:37s, uptime 11h:02m:34s)'
DISCONNECTING = ROUTER.replace(ONLINE_TRACKER, 'clientwan is disconnecting and tracking is active')
OFFLINE = ROUTER.replace(ONLINE_TRACKER, 'clientwan is offline and tracking is active (1)')
CONNECTING = ROUTER.replace(ONLINE_TRACKER, 'clientwan is connecting and tracking is active (3)')
LINK_DOWN = ROUTER.split('RADIO ')[0].replace('"up":true,"l3_device":"sta0"', '"up":false')
ZERO_BSSID = ROUTER.replace('02:00:00:00:00:01', '00:00:00:00:00:00')
ACTIVE_MEMBER = ' clientwan (100%)\n'
POLICY_DIAGNOSTIC = 'offsite: router policy check failed: '
ANTENNA = '''ath0 IEEE 802.11ng ESSID:"other-network"
 Mode:Managed Frequency:2.424 GHz Access Point: Not-Associated
 Bit Rate:0 kb/s
'''

METERED = 'private-metered-network'
WAN_SSID = 'other-network'
WAN_TRACKED = 'wan is online and tracking is active (online 07h:37m:37s, uptime 11h:02m:34s)'
STATUS_CALL = ('metered', ('status', '--json'))
ADMIT_CALL = ('metered', ('admit', REMOTE_CONSUMER))
STRICT_ROUTER_CALL = ('uplink', (ROUTER_FLAG,))
STRICT_POLICY_CALLS = [STRICT_ROUTER_CALL, STATUS_CALL]
STRICT_LINK_CALLS = [*STRICT_POLICY_CALLS, ('uplink', (ANTENNA_FLAG,))]


def selected_wan(report=ROUTER, *, rows=' wan (100%)\n'):
    return report.replace(ACTIVE_MEMBER, rows).replace(
        next(line.strip() for line in ROUTER.splitlines() if line.startswith(' interface wan is offline')),
        'interface ' + WAN_TRACKED)


def with_lifiwan(report, ssid, *, tracker='online'):
    state = ONLINE_TRACKER.replace('clientwan', 'lifiwan') if tracker == 'online' else (
        'lifiwan is offline and tracking is active')
    radio = ROUTER[ROUTER.index('RADIO '):].replace('sta0', 'sta1').replace(PIN, ssid)
    report = (report.replace('lifiwan is offline and tracking is paused', state)
              .replace('lifiwan {"up":false}', 'lifiwan {"up":true,"l3_device":"sta1"}'))
    return report.replace('RADIO sta0', radio + 'RADIO sta0', 1) if 'RADIO sta0' in report else report + radio


def mixed_metered_rows():
    for rows in (' clientwan (40%)\n lifiwan (60%)\n', ' lifiwan (60%)\n clientwan (40%)\n'):
        yield with_lifiwan(OFFLINE.replace(ACTIVE_MEMBER, rows), METERED)



class Probes:
    """Inject completed ip/ssh results below both CLI phases, not a canned verdict."""
    def __init__(self):
        self.router, self.antenna = ROUTER, ANTENNA
        self.member_antenna = (ANTENNA.replace('Not-Associated', '02:00:00:00:00:02')
                               + f'{strict.ANTENNA_TARGET}\n{WAN_SSID}\n{strict.ANTENNA_END}\n')
        self.calls = []
        self.failed: Optional[str] = None
        self.fail_code = 1
        self.router_timeout = False
        self.ipv6 = '[]'
        self.ipv4 = json.dumps([dict(dev='eth0', gateway=first_run_config().home_network.gateway,
                                     prefsrc='192.168.1.42')])

    def command(self, args, timeout):
        if args[0] == '/usr/bin/ip':
            name = 'ipv6' if '-6' in args else 'ipv4'
        else:
            name = {'/sbin/iwconfig ath0': 'antenna', strict.ANTENNA_MEMBER_QUERY: 'member_antenna'}.get(
                args[-1], 'router')
        self.calls.append((name, timeout, args))
        if name == 'router' and self.router_timeout:
            raise subprocess.TimeoutExpired(args, timeout, output=SENSITIVE)
        return subprocess.CompletedProcess(args, self.fail_code if name == self.failed else 0,
                                           getattr(self, name), SENSITIVE)

    def collect(self, flag=ROUTER_FLAG) -> dict:
        with patch('icloud_uplink.os.geteuid', return_value=0):
            return icloud_uplink.collect_offsite(flag, self.command)


    def cli(self, flag=ROUTER_FLAG):
        stdout, stderr = StringIO(), StringIO()
        collect = partial(icloud_uplink.collect_offsite, command=self.command)
        with (patch('icloud_uplink.collect_offsite', collect),
              patch('icloud_uplink.os.geteuid', return_value=0), redirect_stdout(stdout), redirect_stderr(stderr)):
            rc = icloud_uplink.main([flag])
        return rc, stdout.getvalue(), stderr.getvalue()


class CollectorTests(unittest.TestCase):
    def test_real_metering_accepts_the_normalized_evidence_and_only_ssh_is_delegated(self):
        probes = Probes()
        value = probes.collect()
        self.assertEqual(cloud_permits(value, first_run_config(), HostPolicy(), None, time.time(),
                                       REMOTE_CONSUMER), (True, 'unmetered'))
        self.assertEqual(probes.collect(ANTENNA_FLAG), {'unassociated': True})
        self.assertEqual([(name, timeout) for name, timeout, _ in probes.calls],
                         [('ipv4', 5), ('ipv6', 5), ('router', 10), ('antenna', 8)])
        for name, _, args in probes.calls:
            if name in ('router', 'antenna'):
                self.assertEqual(args[:7], ['/usr/sbin/runuser', '-u', 'pi', '--', '/usr/bin/ssh', '-S', 'none'])
            else:
                self.assertEqual(args[0], '/usr/bin/ip')

    def test_disabled_standby_requires_ubus_down_and_a_recognized_status_mask(self):
        probes = Probes()
        wan_offline = 'wan is offline 00h:00m:00s, uptime 94h:02m:31s and tracking is active'
        probes.router = ROUTER.replace('lifiwan is offline and tracking is paused',
                                       'lifiwan is disabled and tracking is paused (31)')
        probes.router = probes.router.replace(wan_offline, 'wan is offline and tracking is active (1)')
        self.assertTrue(probes.collect()['offsite']['wan_up'])
        probes.router = probes.router.replace('wan is offline and tracking is active (1)',
                                               'wan is disabled and tracking is paused (31)')
        with self.assertRaises(ValueError):
            probes.collect()
        probes.router = probes.router.replace('wan {"up":true}', 'wan {"up":false}')
        self.assertFalse(probes.collect()['offsite']['wan_up'])
        for mask in ('0', '32', 'bad'):
            with self.subTest(mask=mask), self.assertRaises(ValueError):
                with patch.object(probes, 'router', probes.router.replace('(31)', f'({mask})')):
                    probes.collect()

    def assert_probe_reason(self, probes, reason, check=None, *, paused_only=False, detail=None):
        rc, output, stderr = probes.cli(ROUTER_FLAG)
        if not rc:
            evidence, stderr = json.loads(output), ''
            names = strict.check_evidence(evidence)
            try:
                strict.check_links(evidence, names, frozenset(), {'unassociated': True})
            except strict.ProbeRefused as exc:
                self.assertEqual(exc.reason.value, reason)
                self.assertEqual(exc.check.value if exc.check else None, check)
                self.assertEqual(exc.paused_retry_only, paused_only)
                if detail is not None:
                    self.assertEqual(exc.detail, EVIDENCE_DETAIL_PREFIX + detail)
                return
            self.fail('expected a strict link refusal')
        lines = stderr.splitlines()
        if check:
            self.assertEqual(lines.pop(0), f'{POLICY_DIAGNOSTIC}{check}')
        # A parsed clientwan state adds one closed-vocabulary detail line.
        self.assertLessEqual(len(lines), 1)
        if detail is not None:
            self.assertEqual(lines, [EVIDENCE_DETAIL_PREFIX + detail])
        for line in lines:
            self.assertEqual(parse_evidence_detail(line), line)
        self.assertEqual(rc, 1)
        self.assertNotIn(SENSITIVE, output)
        self.assertNotIn(PIN, output)
        payload = json.loads(output)
        self.assertIsInstance(payload.pop('checked_at'), float)
        expected = {'error': 'uplink inspection failed', 'reason': reason}
        if paused_only:
            expected['paused_retry_only'] = True
        self.assertEqual(payload, expected)

    def test_degraded_balanced_membership_requires_explicit_transition_or_link_down(self):
        for report, reason in (
            (DISCONNECTING, 'clientwan-disconnecting'), (CONNECTING, 'clientwan-disconnecting'),
            (OFFLINE, 'clientwan-offline'), (LINK_DOWN, 'clientwan-offline'),
            (ZERO_BSSID, 'clientwan-offline'),
        ):
            for member in (ACTIVE_MEMBER, '', ' unreachable\n', ' clientwan (67.5%)\n'):
                with self.subTest(reason=reason, report=report, member=member):
                    probes = Probes()
                    probes.router = report.replace(ACTIVE_MEMBER, member)
                    legacy = member == ACTIVE_MEMBER or report == CONNECTING and member == ' unreachable\n'
                    self.assert_probe_reason(probes, reason, paused_only=report in (CONNECTING, DISCONNECTING)
                                             and not legacy)
        for member in ('', ' unreachable\n', ' clientwan (67.5%)\n'):
            with self.subTest(online_member=member):
                probes = Probes()
                probes.router = ROUTER.replace(ACTIVE_MEMBER, member)
                self.assert_probe_reason(probes, 'policy-rejected', 'ipv4-policy')

    def test_hard_policy_rejections_and_safe_diagnostics_win_over_offline(self):
        for old, new, check in (
            ('lifiwan {"up":false}', 'lifiwan {"up":true}', 'radio-identity'),
            ('wan is offline', 'wan is disabled', 'wan-not-tracked-offline'),
            ('balanced\n', 'default\n', 'default-rule'),
            ('unreachable\n', 'blackhole\n', 'last-resort'),
            ('mwan3.default_rule_v4=rule', 'mwan3.other=rule', 'rule-set'),
            (ACTIVE_MEMBER, ACTIVE_MEMBER + ' wan (0%)\n', 'ipv4-policy'),
            (ACTIVE_MEMBER, ' unreachable\n wan (100%)\n', 'ipv4-policy'),
            (ACTIVE_MEMBER, ' default\n', 'ipv4-policy'),
            (ACTIVE_MEMBER, ' blackhole\n', 'ipv4-policy'),
            (ACTIVE_MEMBER, ' clientwan (100.01%)\n', 'ipv4-policy'),
            (ACTIVE_MEMBER, ' clientwan (01%)\n', 'ipv4-policy'),
            (ACTIVE_MEMBER, ACTIVE_MEMBER * 2, 'ipv4-policy'),
            ('balanced:\n' + ACTIVE_MEMBER, '', 'ipv4-policy'),
            (ACTIVE_MEMBER, ACTIVE_MEMBER + 'balanced:\n unreachable\n', 'ipv4-policy'),
            (ACTIVE_MEMBER, f' {SENSITIVE}\n', 'ipv4-policy'),
            ('Current ipv6 policies:\nbalanced:\n unreachable',
             'Current ipv6 policies:\nbalanced:\n wan (100%)', 'ipv6-policy'),
            ('__STATES__', '__STATES__\n__STATES__', 'sections'),
            ('Current ipv4 policies:', '', 'sections'),
            ('lifiwan is offline', 'lifiwan is online', 'trackers'),
            ('network.interface.lan', 'network.interface.extra', 'devices'),
            ('starwan {"up":false}', 'starwan {"up":true,"up":false}', 'interface-status'),
            ('RADIO sta0', 'RADIO other', 'radio-identity'),
            ('"mode":"Client"', '"mode":"AP"', 'radio-identity'),
            ('02:00:00:00:00:01', 'ff:ff:ff:ff:ff:ff', 'radio-identity'),
            ('02:00:00:00:00:01', '�', 'router-output'),
        ):
            for report in (OFFLINE, DISCONNECTING):
                with self.subTest(report=report, check=check, old=old, new=new):
                    probes = Probes()
                    probes.router = report.replace(old, new, 1)
                    self.assert_probe_reason(probes, 'policy-rejected', check)

    def test_missing_or_bad_radio_cannot_be_masked_by_tracker_or_zero_bssid(self):
        for report in (OFFLINE.split('DEVICE ')[0] + 'RADIO sta0 {}\n', ZERO_BSSID.replace(f'"{PIN}"', '[]'),
                       LINK_DOWN + ROUTER[ROUTER.index('RADIO '):]):
            with self.subTest(report=report):
                probes = Probes()
                probes.router = report
                self.assert_probe_reason(probes, 'policy-rejected', 'radio-identity')

    def test_nonzero_probe_even_with_a_plausible_report_is_never_evidence(self):
        probes = Probes()
        for failed in ('ipv4', 'ipv6'):
            probes.failed = failed
            self.assert_probe_reason(probes, 'local-route-failed')
        probes.failed = 'router'
        self.assert_probe_reason(probes, 'remote-query-failed')
        probes.fail_code = 255
        self.assert_probe_reason(probes, 'router-ssh-failed')
        probes.router_timeout = True
        self.assert_probe_reason(probes, 'router-ssh-timeout')
        probes.failed = 'antenna'
        with self.assertRaises(subprocess.CalledProcessError):
            probes.collect(ANTENNA_FLAG)

    def test_unknown_skipped_or_duplicate_rows_and_inconsistent_routes_refuse(self):
        probes = Probes()
        for old, new in (
            ('mwan3.default_rule_v4=rule', 'mwan3.custom=rule\nmwan3.default_rule_v4=rule'),
            ('unreachable', 'default'), ('balanced\n', 'other\n'),
            ('clientwan (100%)', 'clientwan (100%)\n wan (0%)'),
            ('clientwan (100%)', 'clientwan (100%)\n alternate (100%)'),
            ('clientwan (100%)', 'clientwan (100%)\n malformed'),
            ('clientwan (100%)', 'clientwan (99.999%)'), ('clientwan (100%)', 'clientwan (100.01%)'),
            ('clientwan (100%)', 'clientwan (100%)\nbalanced:\n clientwan (100%)'),
            ('Current ipv6 policies:', ''), ('Current ipv6 policies:', 'other:\n nonsense\nCurrent ipv6 policies:'),
            ('lifiwan is offline', 'lifiwan is unknown'), ('wan is offline', 'wan is online'),
            ('clientwan is online', 'clientwan is connecting'),
            ('interface lifiwan is offline and tracking is paused', ''),
            ('Interface status:', 'Interface status:\n interface other is offline and tracking is paused'),
            ('Interface status:', 'Interface status:\n interface wan is offline and tracking is paused'),
            ('network.interface.lan', 'network.interface.extra\nnetwork.interface.lan'),
            ('network.interface.lan', 'network.interface.wan'), ('network.interface.starwan', ''),
            ('lifiwan {"up":false}', 'lifiwan {"up":true}'), ('starwan {"up":false}', 'starwan {}'),
            ('starwan {"up":false}', 'starwan {"up":true,"up":false}'),
            ('wan {"up":true}', 'wan {"up":0}'), ('clientwan {"up":true', 'clientwan {"up":"true"'),
            ('RADIO sta0', 'RADIO sta1'), ('"Client"', '"AP"'),
            (PIN, '�'), ('"ssid":', '"ssid":"hidden","ssid":'),
        ):
            probes.router = ROUTER.replace(old, new, 1)
            with self.subTest(old=old, new=new), self.assertRaises(ValueError):
                probes.collect()

    def test_only_explicit_unassociated_driver_field_is_positive_evidence(self):
        probes = Probes()
        probes.antenna = ANTENNA.replace('Not-Associated', '00:00:00:00:00:00')
        self.assertTrue(probes.collect(ANTENNA_FLAG)['unassociated'])
        for invalid in ('', 'ath0 ESSID:"Access Point: Not-Associated"',
                        ANTENNA.replace('Not-Associated', ''), ANTENNA.replace('Not-Associated', 'unknown'),
                        ANTENNA + ' Access Point: 02:00:00:00:00:01\n'):
            probes.antenna = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                probes.collect(ANTENNA_FLAG)


class GuardCommands(Commands):
    """The normal stop and repository guards run; no probe can leave this fixture."""
    def __init__(self, fixture):
        super().__init__(fixture.cfg, fixture.locks())
        self.probes = Probes()
        self.calls = []
        self.restic = []
        self.label = fixture.label
        self.during: Optional[Callable] = None
        self.after_probe: Optional[Callable] = None
        self.address = fixture.transport['address']
        self.policy = {'config': first_run_config().as_dict(), 'policy': HostPolicy().as_dict()}
        self.admit = {'allowed': True, 'reason': 'unmetered'}
        self.metering_inputs = []
        self.peer = {'Online': True, 'TailscaleIPs': [self.address]}
        self.self_online = True
        self.ping_answers = False
        self.route = [{'dev': 'tailscale0', 'dst': self.address}]
        self.fail_status = False

    def run(self, name, *args, **kwargs):
        self.calls.append((name, args))
        if name == 'uplink':
            rc, output, stderr = self.probes.cli(*args)
            if rc:
                raise CommandFailed(SENSITIVE, stderr + output)
            if self.after_probe:
                evidence = json.loads(output)
                self.after_probe(evidence)
                return json.dumps(evidence)
            return output
        if name == 'metered' and args == ('admit', REMOTE_CONSUMER):
            self.metering_inputs.append(json.loads(kwargs['input_text']))
            return json.dumps(self.admit)
        if name == 'metered' and args == ('status', '--json'):
            if self.fail_status:
                raise CommandFailed(SENSITIVE, SENSITIVE)
            return json.dumps(self.policy)
        if name == 'tailscale' and args[:1] == ('ping',):
            if self.ping_answers == 'timeout':
                raise CommandTimedOut(SENSITIVE)
            if not self.ping_answers:
                raise CommandFailed(SENSITIVE, SENSITIVE)
            return 'pong'
        if name == 'tailscale':
            return json.dumps({'BackendState': 'Running', 'Self': {'Online': self.self_online},
                               'Peer': {'nas': self.peer}})
        if name == 'route':
            return json.dumps(self.route)
        if name == 'restic':
            self.restic.append(args)
            if self.during:
                self.during()
                kwargs['guard']()
            return json.dumps({'id': records(self.cfg)['repos'][self.label]['repo_id']})
        raise AssertionError(name)


@contextmanager
def ping_timeouts(commands):
    """Record the subprocess timeout each tunnel ping gets."""
    timeouts, original = [], commands.run

    def run(name, *args, **kwargs):
        if name == 'tailscale' and args[:1] == ('ping',):
            timeouts.append(kwargs['timeout'])
        return original(name, *args, **kwargs)

    with patch.object(commands, 'run', side_effect=run):
        yield timeouts


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.f = SmbFixture()
        self.addCleanup(self.f.close)
        result = self.f.prepare_replayed()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.enterContext(patch.dict(os.environ, self.f.env))
        self.commands = GuardCommands(self.f)
        self.repo = RemoteRepository(self.f.cfg, self.commands, self.f.label)
        self.schedule = dict(schema=1, label=self.f.label, enabled=True, enabled_at=int(time.time()),
                             repo_id=records(self.f.cfg)['repos'][self.f.label]['repo_id'], ssid=PIN)
        self.opt_in = self.f.cfg.state / SCHEDULE
        durable_json(self.opt_in, self.schedule)
        self.repo.require_unlimited(self.schedule)

    def assert_refused(self):
        with self.assertRaises(Interrupted) as caught:
            self.repo.verify()
        self.assertFalse(self.commands.restic)
        for private in (PIN, SENSITIVE, self.commands.address, self.f.transport['password']):
            self.assertNotIn(private, str(caught.exception))

    def test_advisory_contacts_no_repository_and_every_guard_probes_afresh(self):
        self.repo.network_guard()
        self.assertFalse(self.commands.restic)
        self.repo.verify()
        self.assertTrue(self.repo.verified)
        self.assertEqual(len(self.commands.restic), 1)
        self.assertEqual([name for name, _, _ in self.commands.probes.calls],
                         ['ipv4', 'ipv6', 'router', 'antenna'] * 3)
        self.assertEqual(self.commands.calls.count(('metered', ('admit', REMOTE_CONSUMER))), 3)
        self.assertEqual(self.commands.calls.count(STATUS_CALL), 6)
        self.commands.probes.router = ROUTER.replace('wan {"up":true}', 'wan {"up":false}')
        self.repo.network_guard()
        self.assertEqual(self.commands.probes.calls[-1][0], 'router')

    def test_peer_listed_offline_is_admitted_only_when_a_tunnel_ping_answers(self):
        ping = ('tailscale', (*PEER_PING_ARGS, self.commands.address))
        self.commands.peer['Online'] = False
        with self.assertRaisesRegex(Interrupted, r'\[before-identity-verification:tailscale-status:peer-offline\]'):
            self.repo.network_guard()
        self.assertEqual(self.commands.calls[-1], ping)
        self.commands.ping_answers = True
        self.commands.calls.clear()
        with ping_timeouts(self.commands) as timeouts:
            self.repo.network_guard()
        self.assertIn(('tailscale', ('ping', '-c', '3', '--until-direct=false', '--tsmp', '--timeout', '2s',
                                     self.commands.address)), self.commands.calls)
        # Three 2 s tries plus CLI startup must fit inside the stage's own deadline.
        self.assertEqual(timeouts, [10])
        self.assertEqual(self.commands.calls[-1][0], 'route')
        # This host's own flag is its control session too: a pong admits, a failed ping
        # keeps the status reason, and with both flags online nothing is pinged.
        self.commands.self_online = False
        for peer_online, reason in ((False, 'self-and-peer-offline'), (True, 'self-offline')):
            with self.subTest(peer_online=peer_online):
                self.commands.peer['Online'] = peer_online
                self.commands.ping_answers = True
                self.commands.calls.clear()
                self.repo.network_guard()
                self.assertIn(ping, self.commands.calls)
                self.commands.ping_answers = False
                with self.assertRaisesRegex(Interrupted, f'tailscale-status:{reason}'):
                    self.repo.network_guard()
        self.commands.self_online = True
        self.commands.calls.clear()
        self.repo.network_guard()
        self.assertNotIn(ping, self.commands.calls)

    def test_a_ping_that_times_out_is_its_own_retryable_reason(self):
        self.commands.peer['Online'] = False
        self.commands.ping_answers = 'timeout'
        with self.assertRaisesRegex(Interrupted, r'\[before-identity-verification:tailscale-ping:timeout\]'):
            self.repo.network_guard()
        self.assertTrue(offsite_remote._retryable_admission('tailscale-ping:timeout', allow_paused_only=False))

    def test_invalid_policy_stops_before_antenna_and_shared_disagreement_stops_before_child(self):
        c = self.commands
        pristine = deepcopy(c.policy)
        for section, field, value in (
            ('config', 'schema', True), ('policy', 'schema', 2),
            ('config', 'metered_ssids', [SENSITIVE, 1]), ('config', 'metered_ssids', None),
            ('policy', 'mode', {'value': 'unmetered'}), ('policy', 'mode', {'value': 'metered'}),
            ('policy', 'mode', 'auto'), ('policy', 'exempt', [REMOTE_CONSUMER]),
            ('policy', 'approvals', {REMOTE_CONSUMER: {}}), ('policy', 'approvals', []),
            ('policy', 'exempt', {}), ('config', 'home_network', {'gateway': '192.168.1.1'}),
        ):
            with self.subTest(section=section, field=field, value=value):
                c.policy = deepcopy(pristine)
                c.policy[section][field] = value
                self.assert_refused()
        c.policy = pristine
        c.fail_status = True
        self.assert_refused()
        c.fail_status = False
        self.assertNotIn('antenna', [name for name, _, _ in c.probes.calls])
        for verdict in ({'allowed': False, 'reason': SENSITIVE}, {'allowed': True, 'reason': 'temporary approval'},
                        {'allowed': True}, {'allowed': 1, 'reason': 'unmetered'}):
            c.admit = verdict
            self.assert_refused()

    def test_unlisted_ssid_admits_but_incomplete_collector_and_ambiguous_peer_refuse(self):
        c = self.commands
        c.probes.router = ROUTER.replace(PIN, SENSITIVE)
        self.repo.network_guard()
        c.probes.router = ROUTER
        for corrupt in (lambda e: e.pop('offsite'), lambda e: e.update(checked_at=time.time() - 31),
                        lambda e: e.update(checked_at=time.time() + 31), lambda e: e.update(ipv6_defaults=[{}]),
                        lambda e: e['wireless_uplinks'].update(unknown={}),
                        lambda e: e['router']['route_members'].append({'name': 'wan', 'percent': 1})):
            c.after_probe = corrupt
            self.assert_refused()
        c.after_probe = None
        for bad in (c.address, [c.address, c.address], [c.address, 1], []):
            c.peer['TailscaleIPs'] = bad
            self.assert_refused()
        c.peer['TailscaleIPs'] = [c.address]
        c.route[0]['dst'] = '100.64.0.99'
        self.assert_refused()

    def test_staleness_is_checked_after_antenna_even_if_wall_clock_is_corrected(self):
        clock = [1.0]
        def slow_antenna(result):
            if 'unassociated' in result:
                clock[0] += 31
        self.commands.after_probe = slow_antenna
        with patch('offsite_unlimited.time.monotonic', side_effect=lambda: clock[0]):
            self.assert_refused()
        self.assertEqual(self.commands.probes.calls[-1][0], 'antenna')

    def test_standby_missing_or_associated_and_mid_command_changes_refuse(self):
        c = self.commands
        c.probes.failed = 'antenna'
        self.assert_refused()
        c.probes.failed = None
        c.probes.antenna = ANTENNA.replace('Not-Associated', '02:00:00:00:00:02')
        self.assert_refused()
        c.probes.antenna = ANTENNA
        self.repo.verify()
        c.policy['config']['metered_ssids'] = [METERED]
        c.during = lambda: setattr(c.probes, 'router', ROUTER.replace(PIN, METERED))
        with self.assertRaisesRegex(Interrupted, 'after-identity-verification'):
            self.repo.restic('backup')
        self.assertEqual(len(c.restic), 2)

    def test_registration_or_opt_in_change_refuses_even_when_probe_started_eligible(self):
        for changes in ({'ssid': SENSITIVE}, {'repo_id': 'e' * 64}, {'enabled': False}):
            durable_json(self.opt_in, {**self.schedule, **changes})
            self.assert_refused()
        self.opt_in.unlink()
        self.assert_refused()
        self.assertFalse(self.commands.calls)
        durable_json(self.opt_in, self.schedule)
        def disable(result):
            if 'unassociated' in result:
                durable_json(self.opt_in, {**self.schedule, 'enabled': False})
        self.commands.after_probe = disable
        self.assert_refused()
        self.assertEqual(self.commands.probes.calls[-1][0], 'antenna')

    def test_matching_schedule_and_registration_are_both_required_on_smb(self):
        wrong = {**self.schedule, 'repo_id': 'c' * 64}
        durable_json(self.opt_in, wrong)
        self.repo = RemoteRepository(self.f.cfg, self.commands, self.f.label)
        self.repo.require_unlimited(wrong)
        self.assert_refused()
        durable_json(self.opt_in, self.schedule)
        self.f.write_transport({'schema': 1, 'address': self.commands.address, 'port': 8088,
                                'transport_password': SECRET})
        self.repo = RemoteRepository(self.f.cfg, self.commands, self.f.label)
        self.repo.require_unlimited(self.schedule)
        self.assert_refused()
        self.assertFalse(self.commands.calls)


class TrackerRetryTests(RetryClock, unittest.TestCase):
    setUp = GuardTests.setUp

    def start_transition(self, report=DISCONNECTING):
        self.repo.verify()
        self.commands.calls.clear()
        self.commands.probes.router = report
        self.lines = []
        self.enterContext(patch.object(offsite_remote, '_write_diagnostics', self.capture_diagnostics))

    def test_paused_offline_transfer_resumes_only_after_every_fresh_check(self):
        self.start_transition(OFFLINE.replace(ACTIVE_MEMBER, ''))
        clock = self.fake_clock(after_pause=lambda _: setattr(self.commands.probes, 'router', ROUTER))
        original = self.commands.run

        def run(name, *args, **kwargs):
            if len(self.commands.calls) >= len(STRICT_LINK_CALLS):
                self.assertEqual(clock.events, ['paused'])
            return original(name, *args, **kwargs)

        with patch.object(self.commands, 'run', side_effect=run):
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused', 'resumed'])
        self.assertEqual(self.commands.calls, [
            *STRICT_LINK_CALLS, *STRICT_LINK_CALLS, ADMIT_CALL, STATUS_CALL, ('tailscale', ('status', '--json')),
            ('route', ('-j', '-4', 'route', 'get', self.commands.address)),
        ])
        self.assertIn('[after-identity-verification:uplink:clientwan-offline]', self.diagnostics_text)

    def test_new_transition_recovers_only_with_verified_identity_and_proven_pause(self):
        self.start_transition(DISCONNECTING.replace(ACTIVE_MEMBER, ' unreachable\n'))
        clock = self.fake_clock(after_pause=lambda _: setattr(self.commands.probes, 'router', ROUTER))
        self.repo.verified = False
        with self.assertRaisesRegex(Interrupted, r'before-identity-verification:uplink:clientwan-disconnecting'):
            self.repo.network_guard()
        self.assertEqual(clock.events, [])
        self.assertEqual(self.commands.calls, STRICT_LINK_CALLS)
        self.repo.verified = True
        self.repo.network_guard()
        self.assertEqual(clock.events, ['paused', 'resumed'])
        self.assertEqual(sum(clock.sleeps), 5)
        self.assertEqual(self.commands.calls[-1][0], 'route')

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

    def test_policy_reread_refuses_standby_listed_during_antenna_probe(self):
        self.start_transition()
        c = self.commands
        standby = with_lifiwan(ROUTER, METERED)

        def list_standby(result):
            if 'unassociated' in result:
                c.policy['config']['metered_ssids'] = [METERED]

        def recover(_clock):
            c.probes.router = standby
            c.after_probe = list_standby

        clock = self.fake_clock(after_pause=recover)
        with self.assertRaisesRegex(Interrupted, r'metered-status:changed\]$'):
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(c.calls, [*STRICT_LINK_CALLS, *STRICT_LINK_CALLS, ADMIT_CALL, STATUS_CALL])
        self.assertIn('admission retry gave up attempts=1', self.diagnostics_text)
        self.assertNotIn(METERED, self.diagnostics_text)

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
        self.assertEqual(self.commands.calls[-1][0], 'route')
        self.assertEqual(clock.events, ['pause-failed'])
        self.assertEqual(clock.sleeps, [])

    def test_online_tracker_cannot_resume_while_a_later_tunnel_check_refuses(self):
        self.start_transition()
        self.commands.peer['Online'] = False
        clock = self.fake_clock(after_pause=lambda _: setattr(self.commands.probes, 'router', ROUTER))
        with ping_timeouts(self.commands) as timeouts, self.assertRaisesRegex(Interrupted, 'tailscale-status:peer-offline'):
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(timeouts, [12] * 16)
        self.assertEqual(self.commands.calls[-2:], [('tailscale', ('status', '--json')),
                                                    ('tailscale', (*PEER_PING_ARGS, self.commands.address))])

    BLIPS = (
        ('metered:identity-unknown', 'selected uplink identity is unknown', True, True),
        ('metered:uplink-offline', 'selected uplink is not online', True, True),
        ('tailscale-status:peer-offline', None, True, False),
        ('tailscale-status:self-offline', None, False, True),
        ('tailscale-status:self-and-peer-offline', None, False, False),
    )

    def set_blip(self, verdict=None, local=True, peer=True):
        self.commands.admit = {'allowed': verdict is None, 'reason': verdict or 'unmetered'}
        self.commands.self_online = local
        self.commands.peer['Online'] = peer

    def test_verified_network_blips_resume_after_a_full_fresh_pass(self):
        self.start_transition(ROUTER)
        uplink = ('uplink', (ROUTER_FLAG,))

        def recover():
            # Let the initial check and first paused check fail before recovering.
            if self.commands.calls.count(uplink) == 2:
                self.set_blip()

        clock = self.fake_clock(after_sleep=recover)
        for reason, *blip in self.BLIPS:
            with self.subTest(reason=reason):
                self.commands.calls.clear()
                clock.events.clear()
                self.lines.clear()
                self.set_blip(*blip)
                self.repo.network_guard()
                self.assertEqual(clock.events, ['paused', 'resumed'])
                self.assertEqual(self.commands.calls.count(uplink), 3)
                self.assertEqual(self.commands.calls[-7:], [
                    *STRICT_LINK_CALLS, ADMIT_CALL, STATUS_CALL, ('tailscale', ('status', '--json')),
                    ('route', ('-j', '-4', 'route', 'get', self.commands.address)),
                ])
                self.assertIn(f'result=after-identity-verification:{reason}', self.diagnostics_text)
                self.assertIn('attempt=2 settle=10.000s paused=15.000s result=ok', self.diagnostics_text)
                self.assertNotIn(SENSITIVE, self.diagnostics_text)

    def test_network_blips_do_not_retry_before_verification_or_without_payload(self):
        clock = self.fake_clock()
        for phase in ('before-identity-verification', 'after-identity-verification'):
            if phase == 'after-identity-verification':
                self.set_blip()
                self.repo.verify()
            for reason, *blip in self.BLIPS:
                with self.subTest(phase=phase, reason=reason):
                    self.commands.calls.clear()
                    self.set_blip(*blip)
                    # Before verification even a pausable payload must not be stopped for a retry.
                    with patch.object(self.commands, '_payload', None) if self.repo.verified else nullcontext():
                        with self.assertRaisesRegex(Interrupted, rf'\[{phase}:{reason}\]'):
                            self.repo.network_guard()
                    self.assertEqual(self.commands.calls.count(('uplink', (ROUTER_FLAG,))), 1)
        self.assertEqual(clock.events, [])
        self.assertEqual(clock.sleeps, [])

    def test_persistent_network_blips_exhaust_the_window_without_resuming(self):
        self.start_transition(ROUTER)
        clock = self.fake_clock()
        for reason, *blip in self.BLIPS:
            with self.subTest(reason=reason):
                self.commands.calls.clear()
                clock.events.clear()
                clock.sleeps.clear()
                self.set_blip(*blip)
                with self.assertRaisesRegex(Interrupted, rf'\[after-identity-verification:{reason}\]'):
                    self.repo.network_guard()
                self.assertEqual(clock.events, ['paused'])
                self.assertEqual(sum(clock.sleeps), 225)
                self.assertEqual(self.commands.calls.count(('uplink', (ROUTER_FLAG,))), 17)

    def test_policy_hold_does_not_pause_a_verified_payload(self):
        self.start_transition(ROUTER)
        clock = self.fake_clock()
        self.set_blip('held on a metered or unknown network')
        with self.assertRaisesRegex(Interrupted, r'\[after-identity-verification:metered:policy-hold\]'):
            self.repo.network_guard()
        self.assertEqual(clock.events, [])
        self.assertEqual(self.commands.calls, [*STRICT_LINK_CALLS, ADMIT_CALL])

    def test_persistent_transition_exhausts_retries_without_resuming(self):
        self.start_transition()
        clock = self.fake_clock()
        with self.assertRaisesRegex(Interrupted, 'uplink:clientwan-disconnecting'):
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(self.commands.calls, STRICT_LINK_CALLS * 17)
        self.assertEqual(sum(clock.sleeps), 225)

    def test_elapsed_window_keeps_the_payload_paused(self):
        self.start_transition()
        clock = self.fake_clock(after_pause=lambda clock: setattr(clock, 'now', clock.now + 241))
        with self.assertRaisesRegex(Interrupted, 'uplink:clientwan-disconnecting'):
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(self.commands.calls, STRICT_LINK_CALLS)

    def test_transition_to_persistent_offline_uses_bounded_settles_without_resuming(self):
        self.start_transition()
        clock = self.fake_clock(after_pause=lambda _: setattr(self.commands.probes, 'router', OFFLINE))
        with self.assertRaisesRegex(Interrupted, 'uplink:clientwan-offline'):
            self.repo.network_guard()
        self.assertEqual(sum(clock.sleeps), 225)
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(self.commands.calls, STRICT_LINK_CALLS * 17)
        self.assertIn('gave up attempts=16', self.diagnostics_text)

    def test_timeout_then_paused_only_refusal_before_verification_still_stops(self):
        self.commands.probes.router = OFFLINE
        clock = self.fake_clock()
        original = self.commands.run

        def time_out_then_probe(name, *args, **kwargs):
            if not clock.events:
                raise CommandTimedOut(SENSITIVE)
            return original(name, *args, **kwargs)

        with (patch.object(self.commands, 'run', side_effect=time_out_then_probe),
              self.assertRaisesRegex(Interrupted, r'before-identity-verification:uplink:clientwan-offline')):
            self.repo.network_guard()
        self.assertEqual(sum(clock.sleeps), 5)
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(self.commands.calls, STRICT_LINK_CALLS)

    def test_idle_pause_only_refusals_do_not_retry(self):
        self.start_transition(OFFLINE)
        clock = self.fake_clock(paused=None)
        for report, reason in ((OFFLINE, 'clientwan-offline'),
                               (CONNECTING.replace(ACTIVE_MEMBER, ''), 'clientwan-disconnecting')):
            with self.subTest(reason=reason):
                self.commands.probes.router = report
                self.commands.calls.clear()
                with self.assertRaisesRegex(Interrupted, f'uplink:{reason}'):
                    self.repo.network_guard()
                self.assertEqual(self.commands.calls, STRICT_LINK_CALLS)
        self.assertEqual(clock.events, [])

    def test_hard_policy_refusal_is_logged_without_pausing(self):
        self.start_transition(OFFLINE.replace('starwan {"up":false}', 'starwan {"up":true}'))
        clock = self.fake_clock()
        with self.assertRaisesRegex(Interrupted, r'uplink:metered-uplink\]$'):
            self.repo.network_guard()
        self.assertEqual(clock.events, [])
        self.assertEqual(self.commands.calls, [STRICT_ROUTER_CALL])
        self.assertEqual(self.diagnostics_text, f'{POLICY_DIAGNOSTIC}starwan-up\n')

    def test_unrecognized_failure_does_not_pause_or_relay_command_output(self):
        self.start_transition()
        clock = self.fake_clock()
        for raw in ('not JSON', '{"error":"uplink inspection failed","reason":"private-probe-data"}',
                    f'{POLICY_DIAGNOSTIC}{SENSITIVE}\n'
                    '{"error":"uplink inspection failed","reason":"policy-rejected"}',
                    f'{POLICY_DIAGNOSTIC}starwan-up\n'
                    '{"error":"uplink inspection failed","reason":"clientwan-offline"}'):
            with patch.object(self.commands, 'run', side_effect=CommandFailed(SENSITIVE, raw)) as run:
                with self.assertRaisesRegex(Interrupted, r'uplink:exit\]$'):
                    self.repo.network_guard()
                run.assert_called_once()
        self.assertEqual(clock.events, [])
        self.assertFalse(self.commands.calls)
        self.assertEqual(self.diagnostics_text, '')
