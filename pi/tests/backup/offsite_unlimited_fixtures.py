"""Strict offsite probe doubles and scheduled retry setup shared by backup tests."""
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from io import StringIO
import json
import os
import subprocess
import time
from typing import Callable, Optional
from unittest.mock import patch

import icloud_uplink
import offsite_remote
import offsite_unlimited as strict
from offsite_config import REMOTE_CONSUMER
from offsite_remote import RemoteRepository
from offsite_repository import CommandFailed, CommandTimedOut, Commands, durable_json, records
from offsite_schedule_state import SCHEDULE
from offsite_unlimited import ANTENNA_FLAG, ROUTER_FLAG
from pi.tests.backup.offsite_remote_fixtures import RetryClock, SmbFixture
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
        self.timed_out = None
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
        if name == self.timed_out:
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

class StrictGuardSetup:
    def setUp(self):
        self.f = SmbFixture()
        self.addCleanup(self.f.close)
        result = self.f.prepare_replayed()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.enterContext(patch.dict(os.environ, self.f.env))
        self.commands = GuardCommands(self.f)
        self.repo = RemoteRepository(self.f.cfg, self.commands, self.f.label)
        self.setup_epoch = int(time.time())
        # The fixture opt-in predates the transfer and a small VM clock correction.
        self.schedule = dict(schema=1, label=self.f.label, enabled=True, enabled_at=self.setup_epoch - 60,
                             repo_id=records(self.f.cfg)['repos'][self.f.label]['repo_id'], ssid=PIN)
        self.opt_in = self.f.cfg.state / SCHEDULE
        durable_json(self.opt_in, self.schedule)
        self.repo.require_unlimited(self.schedule)

class StrictTrackerRetrySetup(StrictGuardSetup, RetryClock):
    def start_transition(self, report=DISCONNECTING):
        self.repo.verify()
        self.commands.calls.clear()
        self.commands.probes.router = report
        self.lines = []
        self.enterContext(patch.object(offsite_remote, '_write_diagnostics', self.capture_diagnostics))

SENTINEL = 'private-probe-data-DO-NOT-LOG'

class ScheduledRemoteRetrySetup(RetryClock):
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
