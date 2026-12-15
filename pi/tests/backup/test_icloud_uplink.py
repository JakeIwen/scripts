"""Admission keeps selected-route checks without unrelated dashboard probes."""
import ast
import json
import os
import signal
import subprocess
import tempfile
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import icloud_uplink
from icloud_uplink import collect, decide as admission_command
from pi.tests.backup.metered_fixtures import decide
from pi.tests.backup.offsite_fixtures import command_double
from shared.tests.process_state import alive, require_ps


class CollectorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        home = mock.patch('icloud_uplink.Path.home', return_value=Path(temp.name))
        home.start(); self.addCleanup(home.stop)
        euid = mock.patch('icloud_uplink.os.geteuid', return_value=1000)
        self.euid = euid.start(); self.addCleanup(euid.stop)

    def collect(self, members, ssid='SafeWifi', fail_antenna=False, *, use_real_runner=False,
                router_text=str, antenna_text=str):
        calls = []
        def command(args, timeout, **kwargs):
            calls.append((args, kwargs) if use_real_runner else args)
            if args[:3] == ['/usr/bin/ip', '-j', '-6']:
                output = '[]'
            elif args[0] == '/usr/bin/ip':
                output = json.dumps([{'gateway': '192.168.6.1', 'dev': 'eth0', 'prefsrc': '192.168.6.103'}])
            elif 'iwconfig ath0' in args[-1]:
                if fail_antenna:
                    raise subprocess.TimeoutExpired(args, timeout)
                output = antenna_text(f'ath0 ESSID:"{ssid}" Access Point: 00:11:22:33:44:55\ntarget_ssid={ssid}\n')
            else:
                output = router_text('__VAN_DASH_DEFAULT_POLICY__=balanced\nCurrent ipv4 policies:\nbalanced:\n'
                          + ''.join(f' {name} ({weight}%)\n' for name, weight in members)
                          + 'Current ipv6 policies:\nRULE default_rule_v4\nUP clientwan true\n'
                          + 'RADIO clientwan {"ssid":"PhoneHotspot","bssid":"00:11:22:33:44:55","mode":"Client"}\n'
                          + 'UP lifiwan false\n')
            return subprocess.CompletedProcess(args, 0, output, '')
        if use_real_runner:
            def spawn(args, **kwargs):
                result = command(args, None, **kwargs)
                child = mock.MagicMock(returncode=result.returncode)
                child.__enter__.return_value = child
                child.communicate.return_value = (result.stdout, result.stderr)
                return child
            with (mock.patch('icloud_uplink.subprocess.run', side_effect=command),
                  mock.patch('icloud_uplink.subprocess.Popen', side_effect=spawn)):
                return collect(wall_clock=lambda: 1000), calls
        return collect(command, lambda: 1000), calls

    def test_root_wraps_only_ssh_and_leaves_routes_under_root(self):
        self.euid.return_value = 0
        home = Path.home()
        with (mock.patch.dict('os.environ', {'ROOT_ONLY_FIXTURE': 'private'}, clear=True),
              mock.patch('icloud_uplink.connectivity_status.UBNT_IDENTITY', str(home / '.ssh/id_rsa')),
              mock.patch('icloud_uplink.connectivity_status.SSH', '/not/the/ssh/binary')):
            evidence, calls = self.collect([('wan', 100)], use_real_runner=True)
        self.assertTrue(decide(evidence, now=1000)[0])
        ipv4, ipv6, router, antenna = calls
        self.assertEqual(ipv4[0], ['/usr/bin/ip', '-j', '-4', 'route', 'get', '1.1.1.1'])
        self.assertEqual(ipv6[0], ['/usr/bin/ip', '-j', '-6', 'route', 'show', 'default'])
        for _, kwargs in (ipv4, ipv6):
            self.assertNotIn('env', kwargs)
            self.assertNotIn('pass_fds', kwargs)
        for argv, kwargs in (router, antenna):
            self.assertEqual(argv[:7], ['/usr/sbin/runuser', '-u', 'pi', '--', '/usr/bin/ssh', '-S', 'none'])
            self.assertEqual(kwargs['env'], {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})
            self.assertTrue(kwargs['close_fds'])
            self.assertTrue(kwargs['start_new_session'])
            self.assertNotIn('pass_fds', kwargs)
        self.assertEqual(router[0][-3:-1], ['--', icloud_uplink.connectivity_status.ROUTER_TARGET])
        self.assertEqual(antenna[0][-5:-1], ['-i', '~/.ssh/id_rsa', '--', icloud_uplink.connectivity_status.UBNT_TARGET])
        self.assertFalse((home / '.vanpi-icloud-uplink').exists())

    def test_pi_keeps_direct_ssh_and_private_connection_sharing(self):
        _, calls = self.collect([('wan', 100)], use_real_runner=True)
        for argv, kwargs in calls[2:]:
            self.assertEqual(argv[0], icloud_uplink.connectivity_status.SSH)
            self.assertIn('ControlMaster=auto', argv)
            self.assertIn('ControlPersist=30s', argv)
            self.assertIn(f'ControlPath={Path.home()}/.vanpi-icloud-uplink/%C', argv)
            self.assertNotIn('env', kwargs)
        antenna = calls[-1][0]
        self.assertEqual(antenna[antenna.index('-i') + 1], icloud_uplink.connectivity_status.UBNT_IDENTITY)

    def test_root_leaves_configured_identity_for_pi_to_resolve(self):
        self.euid.return_value = 0
        for path in ('~/.ssh/custom', '/home/pi/.ssh/custom'):
            with self.subTest(path=path), mock.patch.dict('os.environ', {'CONNECTIVITY_UBNT_IDENTITY': path}):
                _, calls = self.collect([('wan', 100)])
            antenna = calls[-1]
            self.assertEqual(antenna[antenna.index('-i') + 1], path)

    def test_damaged_ssh_banners_are_ignored_but_damaged_evidence_refuses(self):
        self.euid.return_value = 0
        identity = mock.patch('icloud_uplink.connectivity_status.UBNT_IDENTITY', str(Path.home() / '.ssh/id_rsa'))
        identity.start(); self.addCleanup(identity.stop)
        def banner(output):
            return 'Login banner: \ufffd\n' + output
        evidence, _ = self.collect([('wan', 100)], router_text=banner, antenna_text=banner)
        self.assertTrue(decide(evidence, now=1000)[0])
        for fields in ({'router_text': lambda text: text.replace('balanced', 'bal\ufffdanced')},
                       {'router_text': lambda text: text.replace('wan (100%)', 'wa\ufffdn (100%)')},
                       {'router_text': lambda text: text.replace('PhoneHotspot', 'Phone\ufffdHotspot')},
                       {'antenna_text': lambda text: text.replace('SafeWifi', 'Safe\ufffdWifi')}):
            with self.subTest(fields=tuple(fields)), self.assertRaisesRegex(ValueError, 'undecodable uplink evidence'):
                self.collect([('wan', 100)], **fields)

    def test_unused_antenna_is_not_queried(self):
        evidence, calls = self.collect([('clientwan', 100)], fail_antenna=True)
        self.assertTrue(decide(evidence, now=1000)[0])
        self.assertEqual(len(calls), 3)

    def test_every_selected_antenna_is_checked_and_starlink_blocked(self):
        for members in ([('wan', 100)], [('wan', 50), ('clientwan', 50)]):
            for ssid, allowed in [('SafeWifi', True), ('denlink', False), ('Starlink Mini', True)]:
                evidence, calls = self.collect(members, ssid)
                self.assertEqual(decide(evidence, now=1000)[0], allowed)
                self.assertEqual(evidence['ubnt']['starlink'], not allowed)
                self.assertEqual(len(calls), 4)

    def test_selected_antenna_failure_is_not_ignored(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            self.collect([('wan', 100)], fail_antenna=True)

    def test_failed_route_or_router_probe_fails_closed(self):
        for failed in ('/usr/bin/ip', '/usr/bin/ssh'):
            def command(args, timeout):
                return subprocess.CompletedProcess(args, 1 if args[0] == failed else 0,
                    '[{"gateway":"192.168.6.1"}]', '')
            with self.assertRaises(subprocess.CalledProcessError):
                collect(command)

    def test_invalid_admission_response_is_a_denial_not_an_exception(self):
        for response in ([], {}, {'allowed': 1, 'reason': 'bad'}, {'allowed': True, 'reason': []}):
            def command(args, **kwargs):
                self.assertEqual(args[-2:], ['admit', 'pi.time_machine_cloud'])
                self.assertEqual(json.loads(kwargs['input']), {'sample': True})
                return subprocess.CompletedProcess(args, 0, json.dumps(response), '')
            self.assertFalse(admission_command({'sample': True}, 'pi.time_machine_cloud', command)[0])

    def test_shared_connection_directory_must_be_private_and_not_a_symlink(self):
        from icloud_uplink import probe_ssh_args
        directory = Path.home() / '.vanpi-icloud-uplink'
        directory.mkdir(mode=0o755)
        with self.assertRaises(ValueError): probe_ssh_args('unused')
        directory.rmdir()
        directory.symlink_to(Path.home(), target_is_directory=True)
        with self.assertRaises(ValueError): probe_ssh_args('unused')


STALLING_RUNUSER = r'''import os
from pathlib import Path
import signal
import sys

if os.fork() == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    # Self-clean if a regression strands the fake; the test never kills an observed PID.
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(15)
    ready = Path(sys.argv[1])
    staging = ready.with_suffix('.tmp')
    staging.write_text(f'{os.getppid()} {os.getpid()}')
    staging.rename(ready)
    while True:
        signal.pause()
os.wait()
'''


class DelegatedProcessTests(unittest.TestCase):
    def setUp(self):
        require_ps()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.ready = Path(temporary.name) / 'pids'
        self.double = str(command_double(STALLING_RUNUSER))

    def pids(self):
        deadline = time.monotonic() + 10
        while not self.ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.ready.exists(), 'command double did not fork')
        return tuple(map(int, self.ready.read_text().split()))

    def assert_gone(self, pids):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and any(map(alive, pids)):
            time.sleep(0.02)
        self.assertFalse(any(map(alive, pids)), f'delegated probe left processes alive: {pids}')

    def test_timeout_kills_wrapper_and_ssh_grandchild(self):
        wait = icloud_uplink.wait_for_ssh

        def wait_after_ready(*args):
            self.assertTrue(all(map(alive, self.pids())))
            return wait(*args)

        with (mock.patch('icloud_uplink.RUNUSER', self.double),
              mock.patch('icloud_uplink.wait_for_ssh', side_effect=wait_after_ready)):
            with self.assertRaises(subprocess.TimeoutExpired) as expired:
                icloud_uplink.run_probe_command([self.double, str(self.ready)], timeout=0.1)
        self.assertEqual(expired.exception.timeout, 0.1)
        self.assert_gone(self.pids())

    def test_outer_stop_reaps_detached_ssh_group(self):
        runner = """
import os
import sys
import icloud_uplink
icloud_uplink.RUNUSER = sys.argv[1]
try:
    icloud_uplink.run_probe_command(sys.argv[1:], timeout=30)
except InterruptedError:
    raise SystemExit(17)
"""
        with subprocess.Popen([sys.executable, '-B', '-c', runner, self.double, str(self.ready)],
                              start_new_session=True) as collector:
            try:
                pids = self.pids()
                self.assertEqual(os.getpgid(pids[0]), pids[0])
                self.assertNotEqual(os.getpgid(pids[0]), collector.pid)
                self.assertEqual(os.getpgid(pids[1]), pids[0])
                os.killpg(collector.pid, signal.SIGTERM)
                self.assertEqual(collector.wait(timeout=5), 17)
                self.assert_gone(pids)
            finally:
                if collector.poll() is None:
                    collector.kill()


class ReapedLeaderTests(unittest.TestCase):
    def command(self):
        return [sys.executable, '-I', '-B', '-c', "import os; os.write(1, b'\\xff'); os.write(2, b'\\xfe')"]

    def test_non_utf8_output_after_exit_never_signals_the_group(self):
        with mock.patch('icloud_uplink.os.killpg') as signal_group:
            result = icloud_uplink.run_delegated_ssh(self.command(), timeout=5)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '\ufffd', '\ufffd'))
        signal_group.assert_not_called()

    def test_timeout_stop_and_wait_error_after_reaping_never_signal_the_group(self):
        for outcome, exception in (('timeout', subprocess.TimeoutExpired),
                                   ('stop', InterruptedError), ('error', RuntimeError)):
            def reap_then_fail(child, args, timeout, stopped):
                stdout, stderr = child.communicate(timeout=5)
                self.assertEqual(child.returncode, 0)
                if outcome == 'stop':
                    signal.raise_signal(signal.SIGTERM)
                    self.assertTrue(stopped())
                    return stdout, stderr
                if outcome == 'timeout':
                    raise subprocess.TimeoutExpired(args, timeout)
                raise RuntimeError('simulated post-wait error')

            with (self.subTest(outcome=outcome), mock.patch('icloud_uplink.os.killpg') as signal_group,
                  mock.patch('icloud_uplink.wait_for_ssh', side_effect=reap_then_fail)):
                with self.assertRaises(exception):
                    icloud_uplink.run_delegated_ssh(self.command(), timeout=5)
                signal_group.assert_not_called()


if __name__ == '__main__':
    unittest.main()


def evidence():
    return {'checked_at': 1000, 'local_route': {'gateway': '192.168.6.1', 'dev': 'eth0', 'prefsrc': '192.168.6.103'},
            'router': {'reachable': True, 'default_policy': 'balanced', 'route_members': [{'name': 'wan', 'percent': 100}]},
            'rule_names': ['default_rule_v4'], 'ipv6_defaults': [],
            'ubnt': {'reachable': True, 'connected': True, 'ssid_verified': 'FriendsWifi'},
            'wireless_uplinks': {}}


class ReasonClassificationTests(unittest.TestCase):
    """Unknown verdicts hold; a verified metered verdict defers at once."""

    def reason(self, mutate, now=1000):
        value = evidence(); mutate(value)
        allowed, reason = decide(value, now)
        self.assertFalse(allowed)
        return reason

    def test_every_unclassifiable_verdict_is_a_hold_reason(self):
        cases = {
            'stale': lambda e: e.update(checked_at=900),
            'not online': lambda e: e['ubnt'].update(connected=False),
            'identity unknown': lambda e: e['ubnt'].update(ssid_verified=None),
            'incomplete policy': lambda e: e['router'].update(route_members=[]),
            'vpn route': lambda e: e['local_route'].update(dev='tailscale0'),
            'source rules': lambda e: e.update(rule_names=['default_rule_v4', 'custom']),
            'ipv6': lambda e: e.update(ipv6_defaults=[{'dst': 'default'}]),
            'router unreachable': lambda e: e['router'].update(reachable=False),
            'unknown member': lambda e: e['router'].update(route_members=[{'name': 'vpnwan', 'percent': 100}]),
            'joined': lambda e: (e.update(ipv6_defaults=[{}]), e['router'].update(reachable=False)),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                self.assertTrue(icloud_uplink.uplink_unknown(self.reason(mutate)))
        self.assertTrue(icloud_uplink.uplink_unknown(decide({}, 1000)[1]))

    def test_verified_metered_and_starlink_verdicts_defer_now(self):
        starlink = self.reason(lambda e: e['ubnt'].update(ssid_verified='denlink'))
        self.assertEqual(starlink, 'held on a metered or unknown network')
        self.assertFalse(icloud_uplink.uplink_unknown(starlink))

    def test_partly_known_or_malformed_reasons_are_not_holds(self):
        for reason in ('router is unreachable; held on a metered or unknown network', '', None,
                       'selected uplink identity is unknown;'):
            self.assertFalse(icloud_uplink.uplink_unknown(reason))


REPO = Path(__file__).resolve().parents[3]
# Every module whose literals can reach a Pi cloud worker as an admission refusal.
PRODUCERS = ('shared/metered/rules.py', 'shared/metered/evidence.py', 'shared/metered/admission.py',
             'pi/apps/metered/admission.py', 'pi/scripts/backup/icloud_uplink.py',
             'pi/scripts/backup/icloud_backup.py')
DEFER_NOW = {'held on a metered or unknown network'}
ALLOWED = {'unmetered', 'temporary approval', 'not gated (explicit exemption)'}
KNOWN_VERDICTS = {'metered SSID selected', 'all selected uplinks are unmetered'}
# rules.mac_verdict runs only on the Mac; the Pi cloud admission never emits these.
MAC_ONLY = {'Mac network is disconnected', 'Mac SSID is unreadable away from the verified home network',
            'Mac joined a metered SSID', 'Mac SSID is not metered'}
# The only non-literal reason forms a producer may use: the joined normalize()
# reasons, admission's pass-through of a verdict's reason, and unknown()'s own
# Verdict(None, reason) that wraps the literals collected above.
ALLOWED_DYNAMIC = {"'; '.join(evidence.unsupported)", 'verdict.reason', 'reason'}


class ReasonCoverageTests(unittest.TestCase):
    """Structural: a new refusal string cannot silently miss UNKNOWN_UPLINK_REASONS."""

    def emitted(self):
        literals, dynamic = set(), set()
        def take(node):
            if isinstance(node, ast.IfExp):
                take(node.body); take(node.orelse)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                literals.add(node.value)
            else:
                dynamic.add(ast.unparse(node))
        for relative in PRODUCERS:
            tree = ast.parse((REPO / relative).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    name = ast.unparse(node.func)
                    if name == 'unknown' and node.args:
                        take(node.args[0])
                    elif name == 'unsupported.append':
                        take(node.args[0])
                    elif name == 'Verdict' and len(node.args) > 1:
                        take(node.args[1])
                elif isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple):
                    items = node.value.elts
                    if len(items) == 2 and isinstance(items[0], ast.Constant) and items[0].value is False:
                        take(items[1])
                elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Tuple):
                    items = node.value.elts
                    for index, item in enumerate(items[:-1]):
                        if isinstance(item, ast.Constant) and item.value is False:
                            take(items[index + 1])
                elif (isinstance(node, ast.Assign) and len(node.targets) == 1
                      and ast.unparse(node.targets[0]) == 'reason'):
                    take(node.value)
        return literals, dynamic

    def test_every_producer_literal_is_classified(self):
        literals, dynamic = self.emitted()
        classified = icloud_uplink.UNKNOWN_UPLINK_REASONS | DEFER_NOW | ALLOWED | KNOWN_VERDICTS | MAC_ONLY
        self.assertEqual(literals - classified, set(), 'classify new refusal reasons in icloud_uplink.py')
        self.assertEqual(dynamic - ALLOWED_DYNAMIC, set(), 'unrecognized refusal emission form')
        for group in (DEFER_NOW, ALLOWED, KNOWN_VERDICTS, MAC_ONLY):
            self.assertFalse(group & icloud_uplink.UNKNOWN_UPLINK_REASONS)

    def test_every_hold_reason_still_has_a_producer(self):
        literals, _ = self.emitted()
        self.assertEqual(icloud_uplink.UNKNOWN_UPLINK_REASONS - literals, set())
