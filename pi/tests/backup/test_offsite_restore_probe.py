"""Guard verified restore retries through router timeouts and reassociation."""
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from io import StringIO
import json
import os
import subprocess
import time
import unittest
from typing import Optional
from unittest.mock import patch

import icloud_uplink
import offsite_backup
from offsite_config import REMOTE_CONSUMER
import offsite_remote
import offsite_unlimited as strict
from offsite_repository import CommandFailed, CommandTimedOut, Interrupted, durable_json
from offsite_schedule_state import SCHEDULE
from pi.tests.backup.offsite_remote_fixtures import RetryClock, SmbFixture
from pi.tests.backup.offsite_unlimited_fixtures import (
    ADMIT_CALL, GuardCommands, PIN, Probes, SENSITIVE,
)
from shared.metered.admission import cloud_permits
from shared.metered.config import first_run_config
from shared.metered.records import Approval, ApprovalKind, HostPolicy

RESTORE_FLAG = '--offsite-restore'
RESTORE_CALL = ('uplink', (RESTORE_FLAG,))
ROUTER_TIMEOUT = 'router-ssh-timeout'
TUNNEL_CALL = ('tailscale', ('status', '--json'))
IDENTITY = 'metered:identity-unknown'
INCOMPLETE = 'metered:incomplete-default-policy'


class OrdinaryProbes(Probes):
    def __init__(self):
        super().__init__()
        self.router = (
            '__VAN_DASH_DEFAULT_POLICY__=balanced\nCurrent ipv4 policies:\nbalanced:\n'
            ' clientwan (100%)\nCurrent ipv6 policies:\nRULE default_rule_v4\nUP clientwan true\n'
            f'RADIO clientwan {{"ssid":"{PIN}","bssid":"02:00:00:00:00:01","mode":"Client"}}\n'
        )
        self.timeout_stage: Optional[str] = None
        self.drop_runuser = False

    def command(self, args, timeout):
        result = super().command(args, timeout)
        if self.calls[-1][0] == self.timeout_stage:
            raise subprocess.TimeoutExpired(args, timeout, output=SENSITIVE)
        return result

    def delegated(self, args, timeout):
        if args[-1] == icloud_uplink.connectivity_status.UBNT_STATUS_COMMAND:
            self.calls.append(('antenna', timeout, args))
            raise subprocess.TimeoutExpired(args, timeout, output=SENSITIVE)
        if self.drop_runuser:
            raise subprocess.TimeoutExpired(args[4:], timeout, output=SENSITIVE)
        return self.command(args, timeout)

    def ordinary_cli(self, *flags, uid=0):
        stdout, stderr = StringIO(), StringIO()
        with (patch('icloud_uplink.os.geteuid', return_value=uid),
              patch.dict(os.environ, {'CONNECTIVITY_UBNT_IDENTITY': '~/.ssh/fixture'}),
              patch('icloud_uplink.connectivity_status.run_command', side_effect=self.command),
              patch('icloud_uplink.run_delegated_ssh', side_effect=self.delegated),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            rc = icloud_uplink.main(list(flags))
        return rc, stdout.getvalue(), stderr.getvalue()


class RestoreCollectorTests(unittest.TestCase):
    def assert_result(self, result, rc, expected_fields):
        self.assertEqual(result[0], rc)
        self.assertEqual(result[2], '')
        self.assertNotIn(SENSITIVE, result[1])
        fields = json.loads(result[1])
        self.assertLessEqual(abs(fields.pop('checked_at') - time.time()), strict.MAX_AGE)
        self.assertEqual(fields, expected_fields)

    def test_restore_reuses_the_ordinary_success_evidence(self):
        probes = OrdinaryProbes()
        plain = probes.ordinary_cli()
        evidence = json.loads(plain[1])
        del evidence['checked_at']
        self.assertEqual(strict.RESTORE_FLAG, RESTORE_FLAG)
        self.assert_result(plain, 0, evidence)
        plain_calls = probes.calls.copy()
        probes.calls.clear()
        self.assert_result(probes.ordinary_cli(RESTORE_FLAG), 0, evidence)
        self.assertEqual(probes.calls, plain_calls)
        self.assertEqual([name for name, _, _ in probes.calls], ['ipv4', 'ipv6', 'router'])

    def test_only_the_flagged_delegated_router_timeout_has_a_reason(self):
        probes = OrdinaryProbes()
        probes.timeout_stage = 'router'
        generic = {'error': strict.PROBE_ERROR}
        self.assert_result(probes.ordinary_cli(RESTORE_FLAG), 1, {**generic, 'reason': ROUTER_TIMEOUT})
        self.assert_result(probes.ordinary_cli(), 1, generic)
        probes.calls.clear()
        self.assert_result(probes.ordinary_cli(RESTORE_FLAG, uid=1000), 1, generic)
        self.assertEqual(probes.calls, [])

    def test_other_collector_failures_remain_generic(self):
        generic = {'error': strict.PROBE_ERROR}
        for name in ('ipv4', 'ipv6', 'antenna', 'router nonzero', 'router timeout without runuser'):
            with self.subTest(name=name):
                probes = OrdinaryProbes()
                if name == 'antenna':
                    probes.router = probes.router.replace(' clientwan (100%)', ' wan (100%)')
                elif name == 'router nonzero':
                    probes.failed, probes.fail_code = 'router', 255
                elif name == 'router timeout without runuser':
                    probes.drop_runuser = True
                else:
                    probes.timeout_stage = name
                self.assert_result(probes.ordinary_cli(RESTORE_FLAG), 1, generic)
                if name == 'antenna':
                    self.assertEqual(probes.calls[-1][0], 'antenna')


class RestoreCommands(GuardCommands):
    """Carry the actual ordinary CLI output and subprocess status into the guard."""
    def __init__(self, fixture):
        super().__init__(fixture)
        self.ordinary = OrdinaryProbes()
        # Set to decide admission with the real evaluator instead of the canned verdict.
        self.host_policy: Optional[HostPolicy] = None
        # One state change per admission pass, applied just before its router probe.
        self.passes = []

    def run(self, name, *args, **kwargs):
        if name == 'uplink' and args in ((), (RESTORE_FLAG,), (strict.ROUTER_FLAG,)) and self.passes:
            self.passes.pop(0)()
        if self.host_policy and (name, args) == ADMIT_CALL:
            self.calls.append((name, args))
            allowed, reason = cloud_permits(json.loads(kwargs['input_text']), first_run_config(),
                                            self.host_policy, None, time.time(), REMOTE_CONSUMER)
            return json.dumps({'allowed': allowed, 'reason': reason})
        if name != 'uplink' or args not in ((), (RESTORE_FLAG,)):
            return super().run(name, *args, **kwargs)
        self.calls.append((name, args))
        rc, output, stderr = self.ordinary.ordinary_cli(*args)
        if rc:
            raise CommandFailed(SENSITIVE, stderr + output, name=name, returncode=rc)
        if self.after_probe:
            evidence = json.loads(output)
            self.after_probe(evidence)
            return json.dumps(evidence)
        return output


class RestoreAdmissionTests(RetryClock, unittest.TestCase):
    def setUp(self):
        self.f = SmbFixture()
        self.addCleanup(self.f.close)
        result = self.f.prepare_replayed()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.enterContext(patch.dict(os.environ, self.f.env))
        self.commands = RestoreCommands(self.f)
        self.repo = self.repository('restore-test', '--receipt', 'a' * 64, '--path', '/fixture',
                                    '--target', str(self.f.cfg.state / 'restore-target'))
        self.lines = []
        self.enterContext(patch.object(offsite_remote, '_write_diagnostics', self.capture_diagnostics))

    def repository(self, command, *args):
        parsed = offsite_backup.parser(self.f.cfg).parse_args([command, '--label', self.f.label, *args])
        return offsite_backup.repository(self.f.cfg, parsed, self.commands)

    def start_timeout(self, *, verified=True):
        if verified:
            self.repo.verify()
        self.commands.calls.clear()
        self.commands.ordinary.timeout_stage = 'router'

    def recover(self, _):
        self.commands.ordinary.timeout_stage = None

    def test_verified_payload_resumes_after_a_complete_fresh_guard(self):
        self.start_timeout()
        clock = self.fake_clock(after_pause=self.recover)
        original = self.commands.run

        def run(name, *args, **kwargs):
            if self.commands.calls:
                self.assertEqual(clock.events, ['paused'])
            return original(name, *args, **kwargs)

        with patch.object(self.commands, 'run', side_effect=run):
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused', 'resumed'])
        self.assertEqual(self.commands.calls, [RESTORE_CALL, RESTORE_CALL, ADMIT_CALL, TUNNEL_CALL,
                                               ('route', ('-j', '-4', 'route', 'get', self.commands.address))])
        self.assertIn(f'[after-identity-verification:uplink:{ROUTER_TIMEOUT}]', self.diagnostics_text)

    def test_repeated_router_timeouts_share_one_bounded_pause(self):
        self.start_timeout()
        clock = self.fake_clock()
        with self.assertRaisesRegex(Interrupted, rf'\[after-identity-verification:uplink:{ROUTER_TIMEOUT}\]'):
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused'])
        self.assertGreater(len(self.commands.calls), 2)
        self.assertEqual(set(self.commands.calls), {RESTORE_CALL})
        self.assertEqual(sum(clock.sleeps), 225)

    def test_unverified_active_restore_does_not_pause_or_recheck(self):
        self.start_timeout(verified=False)
        self.assert_timeout_stops(paused=True, events=[], phase='before')

    def test_verified_idle_restore_does_not_recheck(self):
        self.start_timeout()
        self.assert_timeout_stops(paused=None, events=[])

    def test_unproved_pause_does_not_recheck(self):
        self.start_timeout()
        self.assert_timeout_stops(paused=False, events=['pause-failed'])

    def assert_timeout_stops(self, *, paused, events, phase='after'):
        clock = self.fake_clock(paused=paused, after_pause=self.recover)
        with self.assertRaisesRegex(Interrupted, rf'\[{phase}-identity-verification:uplink:{ROUTER_TIMEOUT}\]'):
            self.repo.network_guard()
        self.assertEqual(clock.events, events)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(self.commands.calls, [RESTORE_CALL])

    def test_fresh_metering_hold_does_not_thaw_the_payload(self):
        self.start_timeout()
        self.commands.admit = {'allowed': False, 'reason': offsite_remote.COST_HOLD}
        clock = self.fake_clock(after_pause=self.recover)
        with self.assertRaisesRegex(Interrupted, r'\[after-identity-verification:metered:policy-hold\]'):
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(self.commands.calls, [RESTORE_CALL, RESTORE_CALL, ADMIT_CALL])

    def test_stale_success_evidence_on_recheck_does_not_thaw_the_payload(self):
        self.start_timeout()
        clock = self.fake_clock(after_pause=self.recover)
        self.commands.after_probe = lambda evidence: evidence.update(
            checked_at=evidence['checked_at'] - strict.MAX_AGE - 1)
        with self.assertRaisesRegex(Interrupted, r'\[after-identity-verification:uplink:stale-evidence\]'):
            self.repo.network_guard()
        self.assertEqual(clock.events, ['paused'])
        self.assertGreaterEqual(self.commands.calls.count(RESTORE_CALL), 2)

    def router_states(self):
        """Queue-able ordinary router reports, judged by the real admission evaluator."""
        ready = OrdinaryProbes().router
        reports = {
            'ready': ready,
            'unidentified': ready.replace('02:00:00:00:00:01', '00:00:00:00:00:00'),
            'incomplete': ready.replace(' clientwan (100%)\n', ''),
            'metered': ready.replace(PIN, first_run_config().metered_ssids[0]),
        }
        return {name: partial(setattr, self.commands.ordinary, 'router', report)
                for name, report in reports.items()}

    def start_reassociation(self, *names, repo=None):
        repo = repo or self.repo
        self.commands.passes.clear()
        self.commands.ordinary.router = OrdinaryProbes().router
        states = self.router_states()
        self.commands.host_policy = HostPolicy()
        repo.verify()
        self.commands.calls.clear()
        self.commands.passes = [states[name] for name in names]
        return repo

    def assert_stops(self, repo, reason):
        with self.assertRaisesRegex(Interrupted, rf'\[after-identity-verification:{reason}\]'):
            repo.network_guard()

    def test_lagging_default_route_continues_one_pause_until_a_full_success(self):
        self.start_reassociation('unidentified', 'incomplete', 'incomplete', 'ready')
        clock = self.fake_clock()
        self.repo.network_guard()
        self.assertEqual(clock.events, ['paused', 'resumed'])
        route = ('route', ('-j', '-4', 'route', 'get', self.commands.address))
        self.assertEqual(self.commands.calls,
                         [RESTORE_CALL, ADMIT_CALL] * 4 + [TUNNEL_CALL, route])
        self.assertIn(f'retry starting [after-identity-verification:{IDENTITY}]', self.diagnostics_text)
        self.assertEqual(self.diagnostics_text.count(f'result=after-identity-verification:{INCOMPLETE}'), 2)

    def test_empty_default_route_is_denied_despite_an_exemption_or_approval(self):
        now = time.time()
        approval = Approval(ApprovalKind.UNTIL, now + 600, None, 'test', now)
        self.router_states()['incomplete']()
        evidence = json.loads(self.commands.ordinary.ordinary_cli(RESTORE_FLAG)[1])
        self.assertEqual(evidence['router']['route_members'], [])
        self.assertEqual(evidence['wireless_uplinks']['clientwan']['ssid_verified'], PIN)
        for policy in (HostPolicy(exempt=[REMOTE_CONSUMER]),
                       HostPolicy(approvals={REMOTE_CONSUMER: approval})):
            self.assertEqual(cloud_permits(evidence, first_run_config(), policy, None, time.time(), REMOTE_CONSUMER),
                             (False, 'incomplete default-policy evidence'))

    def test_first_incomplete_denial_never_starts_a_pause(self):
        self.start_reassociation('incomplete')
        clock = self.fake_clock()
        self.assert_stops(self.repo, INCOMPLETE)
        self.assertEqual((clock.events, clock.sleeps), ([], []))
        self.assertEqual(self.commands.calls, [RESTORE_CALL, ADMIT_CALL])

    def test_unverified_pause_is_not_continued_by_an_incomplete_denial(self):
        states = self.router_states()
        self.commands.host_policy = HostPolicy()
        self.commands.passes = [states['ready'], states['incomplete']]
        clock = self.fake_clock()
        run = self.commands.run
        timed_out = []

        def first_admission_times_out(name, *args, **kwargs):
            if (name, args) == ADMIT_CALL and not timed_out:
                timed_out.append(True)
                raise CommandTimedOut(SENSITIVE)
            return run(name, *args, **kwargs)

        with patch.object(self.commands, 'run', side_effect=first_admission_times_out):
            with self.assertRaisesRegex(Interrupted, rf'\[before-identity-verification:{INCOMPLETE}\]'):
                self.repo.network_guard()
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(sum(clock.sleeps), 5)

    def test_cost_hold_after_an_incomplete_denial_does_not_thaw(self):
        self.start_reassociation('unidentified', 'incomplete', 'metered', 'ready')
        clock = self.fake_clock()
        self.assert_stops(self.repo, 'metered:policy-hold')
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(self.commands.calls, [RESTORE_CALL, ADMIT_CALL] * 3)

    def test_incomplete_denials_do_not_extend_the_original_deadline(self):
        self.start_reassociation('unidentified', *(['incomplete'] * 16), 'ready')
        clock = self.fake_clock()
        self.assert_stops(self.repo, INCOMPLETE)
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(sum(clock.sleeps), 225)
        self.assertEqual(set(self.commands.calls), {RESTORE_CALL, ADMIT_CALL})

    def test_other_manual_commands_stop_on_the_incomplete_denial(self):
        for command, args in (('check', ('--remote',)), ('receipts', ()), ('backup', ('--remote',))):
            with self.subTest(command=command):
                repo = self.start_reassociation('unidentified', 'incomplete', 'ready',
                                                repo=self.repository(command, *args))
                clock = self.fake_clock()
                self.assert_stops(repo, INCOMPLETE)
                self.assertEqual(clock.events, ['paused'])
                self.assertEqual(self.commands.calls, [('uplink', ()), ADMIT_CALL] * 2)

    def test_scheduled_backup_stops_on_the_incomplete_denial(self):
        repo = self.repository('backup', '--remote')
        schedule = dict(schema=1, label=self.f.label, enabled=True, enabled_at=int(time.time()) - 60,
                        repo_id=self.repo.verify()['repo_id'], ssid=PIN)
        durable_json(self.f.cfg.state / SCHEDULE, schedule)
        repo.require_unlimited(schedule)
        repo.verify()
        self.commands.calls.clear()
        self.commands.passes = [
            partial(setattr, self.commands, 'admit', {'allowed': False, 'reason': reason})
            for reason in ('selected uplink identity is unknown', 'incomplete default-policy evidence')]
        clock = self.fake_clock()
        self.assert_stops(repo, INCOMPLETE)
        self.assertEqual(clock.events, ['paused'])
        self.assertEqual(self.commands.calls.count(ADMIT_CALL), 2)

    def test_metering_hold_without_timeout_remains_terminal(self):
        self.repo.verify()
        self.commands.calls.clear()
        self.commands.admit = {'allowed': False, 'reason': offsite_remote.COST_HOLD}
        clock = self.fake_clock()
        with self.assertRaisesRegex(Interrupted, r'\[after-identity-verification:metered:policy-hold\]'):
            self.repo.network_guard()
        self.assertEqual(clock.events, [])
        self.assertEqual(self.commands.calls, [RESTORE_CALL, ADMIT_CALL])

    def test_only_a_fresh_exact_failure_from_the_expected_command_can_retry(self):
        self.start_timeout()
        rc, output, stderr = self.commands.ordinary.ordinary_cli(RESTORE_FLAG)
        self.assertEqual((rc, stderr), (1, ''))
        payload = json.loads(output)
        clock = self.fake_clock()
        cases = (
            ('generic', 'uplink', 1, json.dumps({k: v for k, v in payload.items() if k != 'reason'})),
            ('unknown', 'uplink', 1, json.dumps({**payload, 'reason': SENSITIVE})),
            ('malformed', 'uplink', 1, '{'),
            ('noisy', 'uplink', 1, f'{SENSITIVE}\n{output}'),
            ('duplicate', 'uplink', 1, '{"reason":"router-ssh-timeout",' + output[1:]),
            ('extra', 'uplink', 1, json.dumps({**payload, 'extra': SENSITIVE})),
            ('stale', 'uplink', 1, json.dumps({**payload, 'checked_at': time.time() - strict.MAX_AGE - 1})),
            ('wrong name', 'metered', 1, output),
            ('wrong rc', 'uplink', 47, output),
        )
        for case, name, status, raw in cases:
            with self.subTest(case=case):
                error = CommandFailed(SENSITIVE, raw, name=name, returncode=status)
                with patch.object(self.commands, 'run', side_effect=error) as run:
                    with self.assertRaisesRegex(Interrupted, r'\[after-identity-verification:uplink:exit\]') as cm:
                        self.repo.network_guard()
                    self.assertNotIn(SENSITIVE, str(cm.exception))
                    self.assertEqual(run.call_count, 1)
        self.assertEqual(clock.events, [])
        self.assertEqual(clock.sleeps, [])
        self.assertNotIn(SENSITIVE, self.diagnostics_text)

    def test_scheduled_router_timeout_envelope_is_terminal(self):
        repo = self.repository('backup', '--remote')
        schedule = dict(schema=1, label=self.f.label, enabled=True, enabled_at=int(time.time()) - 60,
                        repo_id=self.repo.verify()['repo_id'], ssid=PIN)
        durable_json(self.f.cfg.state / SCHEDULE, schedule)
        repo.require_unlimited(schedule)
        repo.verify()
        self.commands.ordinary.timeout_stage = 'router'
        rc, output, stderr = self.commands.ordinary.ordinary_cli(RESTORE_FLAG)
        self.assertEqual((rc, stderr), (1, ''))
        clock = self.fake_clock()
        error = CommandFailed(SENSITIVE, output, name='uplink', returncode=rc)
        with patch.object(self.commands, 'run', side_effect=error) as run:
            with self.assertRaisesRegex(Interrupted, rf'\[after-identity-verification:uplink:{ROUTER_TIMEOUT}\]'):
                repo.network_guard()
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args, ('uplink', strict.ROUTER_FLAG))
        self.assertEqual(clock.events, [])
        self.assertEqual(clock.sleeps, [])

    def test_other_manual_remote_commands_use_the_unflagged_collector(self):
        for command, args in (('check', ('--remote',)), ('receipts', ()), ('backup', ('--remote',))):
            with self.subTest(command=command):
                repo = self.repository(command, *args)
                self.commands.calls.clear()
                repo.verify()
                self.assertEqual([call for call in self.commands.calls if call[0] == 'uplink'], [('uplink', ())] * 2)


if __name__ == '__main__':
    unittest.main()
