"""Exercise the SMB read opt-in through frozen offsite CLI workers."""
import json
import unittest

from pi.tests.backup.offsite_overlap_fixtures import RcloneProtocolFixture
from pi.tests.backup.offsite_remote_fixtures import RemoteFixture, SmbFixture

PARALLEL = '--smb-parallel'
CONNECTIONS = 'rclone.connections=8'
SUBSET = ('--read-data-subset', '5%')


class SmbParallelReadTests(unittest.TestCase):
    def fixture(self, factory: type[RemoteFixture] = SmbFixture) -> RemoteFixture:
        fixture = factory()
        self.addCleanup(fixture.close)
        self.assert_success(fixture.prepare_replayed())
        fixture.sources()
        return fixture

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def command(self, fixture, operation, *args):
        before = len(fixture.executions())
        result = fixture.run(operation, '--label', fixture.label, *args)
        calls = fixture.executions()[before:]
        return result, calls

    def restore_args(self, fixture, name, receipt='d' * 64):
        target = fixture.root / name
        target.mkdir()
        return ('--receipt', receipt, '--path', str(fixture.cfg.borg / 'sample'), '--target', str(target))

    def assert_connections(self, commands, *, final=False):
        for i, args in enumerate(commands):
            settings = [arg for arg in args if 'rclone.connections' in arg]
            if final and i == len(commands) - 1:
                self.assertEqual(settings, [CONNECTIONS])
                self.assertEqual(args[args.index(CONNECTIONS) - 1], '-o')
            else:
                self.assertEqual(settings, [], args)

    def test_only_final_verified_restore_uses_parallel_connections(self):
        fixture = self.fixture()
        result, calls = self.command(fixture, 'backup', '--remote', '--only', 'borg')
        self.assert_success(result)
        self.assert_connections(restic_args(calls))
        receipt = json.loads(result.stdout)['sources']['borg']['receipt']
        for parallel in (False, True):
            with self.subTest(parallel=parallel):
                args = self.restore_args(fixture, f'restore-{parallel}', receipt)
                result, calls = self.command(fixture, 'restore-test', *args, *((PARALLEL,) if parallel else ()))
                self.assert_success(result)
                commands = restic_args(calls)
                self.assertEqual(commands[0][-2:], ['cat', 'config'])
                payload = ['restore', 'b' * 64, '--target', args[-1], '--include', args[3], '--verify']
                self.assertEqual(commands[-1][-len(payload):], payload)
                self.assertIn('--no-cache', commands[-1])
                self.assert_connections(commands, final=parallel)

    def test_only_final_subset_check_uses_parallel_connections(self):
        fixture = self.fixture()
        for args in ((), SUBSET, (*SUBSET, PARALLEL)):
            with self.subTest(args=args):
                result, calls = self.command(fixture, 'check', '--remote', *args)
                self.assert_success(result)
                identity, payload = restic_args(calls)
                self.assertEqual(identity[-2:], ['cat', 'config'])
                tail = ['check', *(arg for arg in args if arg != PARALLEL)]
                self.assertEqual(payload[-len(tail):], tail)
                self.assertIn('--no-cache', payload)
                self.assert_connections([identity, payload], final=PARALLEL in args)

    def test_admission_denial_after_identity_still_prevents_payload(self):
        fixture = self.fixture()
        for operation, args in (('check', ('--remote', *SUBSET)),
                                ('restore-test', self.restore_args(fixture, 'denied-restore'))):
            with self.subTest(operation=operation):
                (fixture.root / 'metered.after-verify').write_text(json.dumps({'allowed': False, 'reason': 'fixture'}))
                result, calls = self.command(fixture, operation, *args, PARALLEL)
                self.assertEqual(result.returncode, 143, result.stdout + result.stderr)
                self.assertIn('after-identity-verification:metered:denied', result.stderr)
                commands = restic_args(calls)
                self.assertEqual([args[-2:] for args in commands], [['cat', 'config']])
                self.assert_connections(commands)
                (fixture.root / 'metered.response').unlink()

    def test_rest_refuses_opt_in_without_contacting_repository(self):
        fixture = self.fixture(RemoteFixture)
        for operation, args in (('check', ('--remote', *SUBSET)),
                                ('restore-test', self.restore_args(fixture, 'rest-restore'))):
            with self.subTest(operation=operation):
                result, calls = self.command(fixture, operation, *args, PARALLEL)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(PARALLEL, result.stderr)
                self.assertEqual(restic_args(calls), [])

    def test_check_refuses_invalid_combinations_before_probes(self):
        fixture = self.fixture()
        fixture.install_stub_helpers()
        fixture.state['snapshot_commands'].append('uplink')
        fixture.save()
        for args in (SUBSET, ('--remote',), ('--remote', '--read-data-subset', 'not-a-subset')):
            with self.subTest(args=args):
                result, calls = self.command(fixture, 'check', *args, PARALLEL)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn('--read-data-subset', result.stderr)
                self.assertEqual(calls, [])

    def test_cli_requires_exact_boolean_flag_and_refuses_it_on_backup(self):
        fixture = self.fixture()
        restore = self.restore_args(fixture, 'bad-flag-restore')
        for operation, args, flag in (
            ('restore-test', restore, '--smb-paralle'),
            ('restore-test', restore, '--smb-parallel=8'),
            ('check', ('--remote', *SUBSET), '--smb-paralle'),
            ('backup', ('--remote', '--only', 'borg'), PARALLEL),
        ):
            with self.subTest(operation=operation, flag=flag):
                result, calls = self.command(fixture, operation, *args, flag)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(calls, [])


class ParallelRcloneTests(RcloneProtocolFixture):
    def test_parallel_restore_alongside_upload_then_exclusive_data_check(self):
        self.run_overlap(self.seed_borg(), reader_first=False, restore_options=('--smb-parallel',))
        checked = self.f.run('check', '--remote', '--label', self.f.label,
                             '--read-data-subset', '100%', '--smb-parallel')
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertIn('no errors were found', checked.stdout)
        self.assertFalse(self.repository_locks())


def restic_args(executions):
    return [row['args'] for row in executions if row['name'] == 'restic']


if __name__ == '__main__':
    unittest.main()
