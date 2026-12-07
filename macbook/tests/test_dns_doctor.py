import contextlib
import io
import subprocess
import unittest
from collections import defaultdict
from unittest.mock import patch

from macbook.scripts import dns_doctor as doctor


CONFIG = 'resolver #1\n nameserver[0] : 192.0.2.1\n'
HEADER = ';; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 11\n'
SIGNAL = ['/usr/bin/sudo', '-n', '/usr/bin/killall', '-HUP', 'mDNSResponder']


class ProbeCommands:
    def __init__(self, config=CONFIG, native=None, dns=None, sudo_error='', https=True):
        self.config = config
        self.native = native or (lambda name, attempt: 0)
        self.dns = dns or self.address
        self.sudo_error = sudo_error
        self.https = https
        self.by_name = defaultdict(list)
        self.attempts = defaultdict(int)
        self.privileged = []
        self.config_reads = 0

    @staticmethod
    def address(server, name, kind, port, attempt):
        value = '192.0.2.10' if kind == 'A' else '2001:db8::10'
        return HEADER + ';; ANSWER SECTION:\n{}. 60 IN {} {}\n'.format(name, kind, value)

    def run(self, args, **kwargs):
        status, output, error = 0, '', ''
        if args[0] == '/usr/sbin/scutil':
            self.config_reads += 1
            config = self.config(self.config_reads) if callable(self.config) else self.config
            if config is None:
                status, error = 1, 'scutil unavailable'
            else:
                output = config
        elif '--native-lookup' in args:
            name = args[-1]
            self.by_name[name].append('native')
            self.attempts[name] += 1
            status = self.native(name, self.attempts[name])
            if status is None:
                raise subprocess.TimeoutExpired(args, kwargs['timeout'])
            output = 'lookup failed' if status else '192.0.2.10'
        elif args[0] == '/usr/bin/dig':
            server, fqdn, kind = args[1:4]
            name, port = fqdn.rstrip('.'), int(args[args.index('-p') + 1])
            self.by_name[name].append((server, port, kind))
            output = self.dns(server, name, kind, port, self.attempts[name])
        elif args[0] == '/usr/bin/curl':
            output = 'HTTP 204' if self.https else 'HTTP 000'
        elif args[0] == '/usr/bin/sudo':
            self.privileged.append(args)
            status, error = bool(self.sudo_error), self.sudo_error
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, status, stdout=output, stderr=error)

    def diagnose(self, fix=False):
        with patch.object(doctor.subprocess, 'run', side_effect=self.run), \
             patch.object(doctor.socket, 'create_connection', return_value=contextlib.nullcontext()), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            status = doctor.main(['--fix'] if fix else [])
        return status, output.getvalue()


def repeated_failure(name, attempt):
    return doctor.LOOKUP_FAILED if attempt <= 3 else 0


class DnsDoctorTests(unittest.TestCase):
    def test_each_native_failure_needs_fresh_direct_answers(self):
        probe = ProbeCommands(native=repeated_failure, dns=lambda *args:
                              ProbeCommands.address(*args) if args[-1] == 1 else 'no reply')
        status, output = probe.diagnose(fix=True)
        self.assertEqual(status, 1)
        self.assertIn('Configured DNS comparison failed', output)
        self.assertEqual(probe.privileged, [])
        pair = ['native', ('@192.0.2.1', 53, 'A'), ('@192.0.2.1', 53, 'AAAA')]
        for calls in probe.by_name.values():
            self.assertEqual(calls[:6], pair * 2)

    def test_reconfirms_before_sudo(self):
        for probe in (
            ProbeCommands(native=lambda name, attempt: doctor.LOOKUP_FAILED if attempt < 3 else 0),
            ProbeCommands(native=repeated_failure, dns=lambda *args:
                          'no reply' if args[-1] == 3 else ProbeCommands.address(*args)),
        ):
            with self.subTest(probe=probe):
                status, output = probe.diagnose(fix=True)
                self.assertEqual(status, 1)
                self.assertIn('did not reconfirm', output)
                self.assertEqual(probe.privileged, [])
                self.assertEqual(set(probe.attempts.values()), {3})

    def test_configuration_changes_during_confirmation_refuse_refresh(self):
        probe = ProbeCommands(config=lambda read: CONFIG if read < 3 else CONFIG + ' port : 1053\n',
                              native=repeated_failure)
        status, output = probe.diagnose(fix=True)
        self.assertEqual(status, 1)
        self.assertIn('changed during confirmation', output)
        self.assertEqual(probe.privileged, [])

    def test_nonstandard_port_is_used_and_never_falls_back_to_port_53(self):
        probe = ProbeCommands(CONFIG + ' port : 1053\n', native=repeated_failure,
                              dns=lambda *args: 'no reply' if args[3] == 1053 else ProbeCommands.address(*args))
        status, output = probe.diagnose(fix=True)
        self.assertEqual(status, 1)
        self.assertIn('configured DNS 192.0.2.1:1053', output)
        self.assertIn('configured DNS failed while public DNS answered', output)
        self.assertEqual(probe.privileged, [])
        self.assertFalse(any(('@192.0.2.1', 53, 'A') in calls for calls in probe.by_name.values()))

    def test_unparseable_port_is_inconclusive(self):
        probe = ProbeCommands(CONFIG + ' port : unknown\n', native=repeated_failure)
        status, output = probe.diagnose(fix=True)
        self.assertEqual(status, 1)
        self.assertIn('resolver configuration UNKNOWN: invalid DNS port', output)
        self.assertEqual(probe.privileged, [])
        self.assertFalse(any(('@192.0.2.1', 53, 'A') in calls for calls in probe.by_name.values()))

    def test_link_local_scope_is_used(self):
        probe = ProbeCommands('resolver #1\n nameserver[0] : fe80::1\n if_index : 14 (en0)\n')
        self.assertEqual(probe.diagnose()[0], 0)
        for calls in probe.by_name.values():
            self.assertIn(('@fe80::1%14', 53, 'A'), calls)

    def test_refresh_only_signals_mdnsresponder_and_verifies_recovery(self):
        probe = ProbeCommands(native=repeated_failure)
        status, output = probe.diagnose(fix=True)
        self.assertEqual(status, 0)
        self.assertEqual(probe.privileged, [SIGNAL])
        setup, after = output.split('Verifying current connectivity after the refresh.')
        self.assertIn('configured DNS 192.0.2.1:53 amazon.com #confirmation OK', setup)
        self.assertIn('Applications currently work', after)
        self.assertIn('Configured DNS verified', after)

    def test_sudo_denial_prints_manual_command_without_prompting(self):
        for error in ('sudo: a password is required', 'Sorry, user tester is not allowed to execute killall'):
            with self.subTest(error=error):
                probe = ProbeCommands(native=repeated_failure, sudo_error=error)
                status, output = probe.diagnose(fix=True)
                self.assertEqual(status, 3)
                self.assertEqual(probe.privileged, [SIGNAL])
                self.assertIn('\n/usr/bin/sudo /usr/bin/killall -HUP mDNSResponder\n', output)

    def test_failed_signal_does_not_masquerade_as_an_authorization_failure(self):
        probe = ProbeCommands(native=repeated_failure, sudo_error='No matching processes were found')
        status, output = probe.diagnose(fix=True)
        self.assertEqual(status, 1)
        self.assertEqual(probe.privileged, [SIGNAL])
        self.assertIn('No matching processes were found', output)
        self.assertNotIn('authorization unavailable', output)

    def test_cached_application_success_does_not_hide_dns_failure(self):
        probe = ProbeCommands(dns=lambda *args: 'no reply')
        status, output = probe.diagnose(fix=True)
        self.assertEqual(status, 1)
        self.assertIn('Applications currently work', output)
        self.assertIn('Configured DNS comparison failed', output)
        self.assertIn('public DNS amazon.com FAIL', output)
        self.assertEqual(probe.privileged, [])

    def test_unreadable_configuration_is_incomplete_even_if_apps_work(self):
        status, output = ProbeCommands(config=None).diagnose()
        self.assertEqual(status, 1)
        self.assertIn('resolver configuration UNKNOWN: scutil failed: scutil unavailable', output)
        self.assertIn('Applications currently work', output)
        self.assertIn('Configured DNS comparison is incomplete', output)

    def test_post_refresh_dns_failure_is_not_discarded(self):
        probe = ProbeCommands(native=repeated_failure, dns=lambda *args:
                              ProbeCommands.address(*args) if args[-1] <= 3 else 'no reply')
        status, output = probe.diagnose(fix=True)
        self.assertEqual(status, 1)
        self.assertEqual(probe.privileged, [SIGNAL])
        after = output.split('Verifying current connectivity after the refresh.')[1]
        self.assertIn('Applications currently work', after)
        self.assertIn('Configured DNS comparison failed', after)

    def test_multiple_default_nameservers_are_probed_but_not_used_to_repair(self):
        probe = ProbeCommands(CONFIG + ' nameserver[1] : 192.0.2.2\n', native=repeated_failure)
        status, output = probe.diagnose(fix=True)
        self.assertEqual(status, 1)
        self.assertIn('Configured DNS verified', output)
        self.assertEqual(probe.privileged, [])
        for calls in probe.by_name.values():
            for host in ('@192.0.2.1', '@192.0.2.2'):
                for kind in ('A', 'AAAA'):
                    self.assertEqual(calls.count((host, 53, kind)), 2)
            self.assertNotIn(('@1.1.1.1', 53, 'A'), calls)

    def test_native_timeout_is_unknown_even_if_direct_dns_succeeds(self):
        probe = ProbeCommands(native=lambda name, attempt: None)
        status, output = probe.diagnose(fix=True)
        self.assertEqual(status, 1)
        self.assertIn('native amazon.com #2 UNKNOWN: lookup timed out', output)
        self.assertEqual(probe.privileged, [])

    def test_aaaa_failure_is_not_hidden_by_a_success(self):
        probe = ProbeCommands(native=repeated_failure, dns=lambda *args:
                              'no reply' if args[2] == 'AAAA' else ProbeCommands.address(*args))
        status, output = probe.diagnose(fix=True)
        self.assertEqual(status, 1)
        self.assertIn('AAAA no reply', output)
        self.assertEqual(probe.privileged, [])

    def test_requires_addresses_from_the_queried_name_or_cname_chain(self):
        def answer(server, name, kind, port, attempt):
            default = ProbeCommands.address(server, name, kind, port, attempt)
            if kind == 'AAAA':
                return (HEADER + ';; AUTHORITY SECTION:\n'
                        'alias.example. 60 IN SOA ns.example. root.example. 1 2 3 4 5\n')
            return default.replace(name + '.', 'alias.example.') + chain.format(name=name)

        for chain, status in (('', 1),
                              ('{name}. 60 IN CNAME hop.example.\n'
                               'hop.example. 60 IN CNAME alias.example.\n', 0)):
            def both_families(*args):
                if args[2] == 'AAAA' and chain:
                    return answer(*args) + ('\n;; ANSWER SECTION:\n' + chain.format(name=args[1]))
                return answer(*args)

            with self.subTest(chain=chain):
                probe = ProbeCommands(dns=both_families)
                actual, output = probe.diagnose()
                self.assertEqual(actual, status)
                if chain:
                    self.assertIn('AAAA NODATA', output)

    def test_conflicting_scope_is_unknown_even_with_working_default_dns(self):
        for server, port in (('192.0.2.2', 53), ('192.0.2.1', 1053)):
            with self.subTest(server=server, port=port):
                config = (CONFIG + ' if_index : 14 (en0)\nDNS configuration (for scoped queries)\n'
                          'resolver #1\n nameserver[0] : {}\n port : {}\n if_index : 28 (utun9)\n flags : Scoped\n'
                          .format(server, port))
                probe = ProbeCommands(config, native=repeated_failure)
                status, output = probe.diagnose(fix=True)
                self.assertEqual(status, 1)
                self.assertIn('resolver configuration UNKNOWN: 192.0.2.1:53; conflicting', output)
                self.assertIn('configured DNS 192.0.2.1:53 amazon.com #1 OK', output)
                self.assertEqual(probe.privileged, [])

    def test_same_endpoint_on_en0_and_utun9_is_complete(self):
        config = """DNS configuration
resolver #1
  nameserver[0] : 192.168.6.1
  if_index : 14 (en0)
  flags    : Request A records
resolver #2
  domain   : local
  options  : mdns
DNS configuration (for scoped queries)
resolver #1
  nameserver[0] : 192.168.6.1
  if_index : 14 (en0)
  flags    : Scoped, Request A records
resolver #2
  nameserver[0] : 192.168.6.1
  if_index : 28 (utun9)
  flags    : Scoped, Request A records, Request AAAA records
"""
        probe = ProbeCommands(config)
        status, output = probe.diagnose()
        self.assertEqual(status, 0)
        self.assertIn('resolver configuration OK: 192.168.6.1:53', output)
        self.assertIn('Configured DNS verified', output)
        self.assertNotIn('UNKNOWN', output)
        for calls in probe.by_name.values():
            self.assertEqual(calls, ['native', ('@192.168.6.1', 53, 'A'), ('@192.168.6.1', 53, 'AAAA')] * 2)

    def test_link_local_scope_is_part_of_the_endpoint(self):
        default = 'resolver #1\n nameserver[0] : fe80::1\n if_index : 14 (en0)\n'
        scoped_table = 'DNS configuration (for scoped queries)\nresolver #1\n nameserver[0] : fe80::1'
        for zone, interface, expected in (('%en0', ' if_index : 14 (en0)\n', 0),
                                          ('', ' if_index : 28 (utun9)\n', 1), ('', '', 1)):
            with self.subTest(zone=zone, interface=interface):
                probe = ProbeCommands(default + scoped_table + zone + '\n' + interface)
                status, output = probe.diagnose()
                self.assertEqual(status, expected)
                self.assertEqual('resolver configuration UNKNOWN' in output, bool(expected))

    def test_https_failure_alone_does_not_refresh(self):
        probe = ProbeCommands(https=False)
        status, output = probe.diagnose(fix=True)
        self.assertEqual(status, 1)
        self.assertIn('Configured DNS verified', output)
        self.assertEqual(probe.privileged, [])

    def test_cli_help_and_invalid_option(self):
        for args, expected in ((['--help'], 0), (['--invalid'], 2)):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exc:
                    doctor.main(args)
            self.assertEqual(exc.exception.code, expected)


if __name__ == '__main__':
    unittest.main()
