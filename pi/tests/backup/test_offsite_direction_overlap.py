"""Exercise policy, inherited lock metadata and lane isolation with real fixture flocks."""
import json
import subprocess
import unittest

import backup_locks as locks
from backup_locks import LockClass
from offsite_config import JOB_KIND
from offsite_locks import operation_policy
from pi.tests.backup.offsite_lock_fixtures import LockFixtureCase
from pi.tests.backup.offsite_remote_fixtures import RemoteFixture


UPLOAD_FD = 'VANPI_BACKUP_CLOUD_SLOT_FD'
DOWNLOAD_FD = 'VANPI_BACKUP_CLOUD_DOWNLOAD_FD'
CONFIGURE_ARGS = ('configure-smb-run', '--address=100.64.0.10', '--share=Jake_Share',
                  '--path=vanpi-restic', '--user=jake')


class DirectionPolicyTests(LockFixtureCase):
    fixture = RemoteFixture

    def test_unlisted_operation_or_flag_refuses(self):
        for command, flag in (('unknown', False), ('scheduled', False), ('resume-run', False),
                              ('prepare-disk', True), ('configure-smb-run', True)):
            with self.subTest(command=command, remote=flag), self.assertRaisesRegex(RuntimeError, 'no worker lock policy'):
                operation_policy(command, flag)

    def test_slot_descriptors_survive_independent_release_and_ignore_ambient_values(self):
        for first, second in (locks.CLOUD_SLOTS, tuple(reversed(locks.CLOUD_SLOTS))):
            with self.subTest(first=first):
                worker = self.f.locks()
                self.addCleanup(worker.close_resources)
                fds = {slot: worker.take(LockClass.CLOUD, slot, exclusive=True) for slot in locks.CLOUD_SLOTS}
                variables = dict(zip(locks.CLOUD_SLOTS, (UPLOAD_FD, DOWNLOAD_FD)))
                ambient = {UPLOAD_FD: 'stale', DOWNLOAD_FD: 'stale'}
                environment = worker.child_environment(ambient)
                self.assertEqual(environment[variables[first]], str(fds[first]))
                self.assertEqual(environment[variables[second]], str(fds[second]))
                worker.close(LockClass.CLOUD, first)
                environment = worker.child_environment(ambient)
                self.assertNotIn(variables[first], environment)
                self.assertEqual(environment[variables[second]], str(fds[second]))
                self.assertEqual(worker.fds(), tuple(sorted((self.f.job_fd, fds[second]))))
                self.assertTrue(self.free(LockClass.CLOUD, first))
                self.assertFalse(self.free(LockClass.CLOUD, second))
                self.assertFalse({UPLOAD_FD, DOWNLOAD_FD} & worker.child_environment(ambient, resources=False).keys())
                worker.close_resources()

    def test_exclusive_commands_refuse_before_work_and_release_partial_claims(self):
        cases = (('backup', '--only', 'borg'), ('check',), ('check', '--remote'),
                 ('init-remote', '--priority', '1'), CONFIGURE_ARGS)
        config = self.f.remote_config.read_bytes()
        before = self.f.calls()
        # A secondary read exclusion must not overwrite an existing PID record.
        path = locks.lock_path(LockClass.JOB, locks.OFFSITE_READ)
        path.write_text('424242\n')
        with locks.held(LockClass.JOB, locks.OFFSITE_READ):
            for cmd in cases:
                with self.subTest(command=cmd):
                    args = cmd if cmd == CONFIGURE_ARGS else (*cmd, '--label', self.f.label)
                    result = self.f.run(*args)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn('offsite-read backup job is running', result.stderr)
                    self.assertEqual(self.f.calls(), before)
                    self.assertEqual(self.f.remote_config.read_bytes(), config)
                    self.assertEqual(self.f.snapshots(), [])
                    self.assertTrue(all(self.free(LockClass.CLOUD, slot) for slot in locks.CLOUD_SLOTS))
        self.assertEqual(path.read_text(), '424242\n')

    def test_partial_claims_are_released_before_contention_returns(self):
        worker = self.f.locks()
        self.addCleanup(worker.close_resources)
        with locks.held(LockClass.JOB, locks.OFFSITE_READ):
            for remote, slot in ((False, locks.CLOUD_SLOT), (True, locks.DOWNLOAD_SLOT)):
                with self.subTest(remote=remote):
                    with self.assertRaises(locks.LockBusy):
                        worker.hold_policy_locks(operation_policy('check', remote))
                    self.assertTrue(self.free(LockClass.CLOUD, slot))
                    self.assertEqual(worker.fds(), (self.f.job_fd,))

    def test_download_contention_blocks_receipts_and_remote_check_but_not_local_check(self):
        before = self.f.calls()
        with locks.held(LockClass.CLOUD, locks.DOWNLOAD_SLOT):
            for cmd in (('receipts',), ('check', '--remote')):
                with self.subTest(command=cmd):
                    result = self.f.run(*cmd, '--label', self.f.label)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn('cloud download slot is busy', result.stderr)
                    self.assertEqual(self.f.calls(), before)
            result = self.f.run('check', '--label', self.f.label)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with locks.held(LockClass.CLOUD, locks.CLOUD_SLOT):
            result = self.f.run('check', '--remote', '--label', self.f.label)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        check = next(row for row in reversed(self.f.executions()) if row['name'] == 'restic' and 'check' in row['args'])
        self.assertTrue(check['env'][DOWNLOAD_FD].isdecimal())
        self.assertIsNone(check['env'][UPLOAD_FD])
        self.assertEqual(self.f.snapshots(kind=locks.OFFSITE_READ), [])
        self.assertEqual(self.f.snapshots(), [])


class WorkerAdmissionTests(LockFixtureCase):
    def test_worker_refuses_wrong_identity_descriptor_or_code_lane(self):
        main_root = self.f.snapshot()
        options = (
            ({'VANPI_BACKUP_JOB_KIND': JOB_KIND}, 'wrong job kind', ()),
            ({'VANPI_BACKUP_JOB_LOCK_FD': str(self.f.job_fd)}, 'backup (lock|descriptor|worker)', (self.f.job_fd,)),
            ({'OFFSITE_CODE_ROOT': str(main_root)}, 'snapshot does not match the admitted lane', ()),
        )
        before = self.f.calls()
        for env, message, inherited in options:
            with self.subTest(env=env):
                result = self.f.run('receipts', '--label', self.f.label, env=env, extra_fds=inherited)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertRegex(result.stderr, message)
                self.assertEqual(self.f.calls(), before)
                self.assertTrue((main_root / 'manifest.json').exists())


class ConcurrentDirectionsTests(LockFixtureCase):
    fixture = RemoteFixture

    def setUp(self):
        super().setUp()
        self.backup_args = ('backup', '--remote', '--label', self.f.label, '--only', 'borg')
        seeded = self.f.run_replayed(*self.backup_args)
        self.assertEqual(seeded.returncode, 0, seeded.stdout + seeded.stderr)
        receipt = json.loads(seeded.stdout)['sources']['borg']['receipt']
        self.target = self.f.root / 'restore-target'
        self.target.mkdir()
        self.path = self.f.cfg.borg / 'sample'
        self.restore_args = ('restore-test', '--label', self.f.label, '--receipt', receipt,
                             '--path', str(self.path), '--target', str(self.target))
        self.upload_start = self.f.root / 'backup-started'
        self.upload_start.unlink()
        self.upload_end = self.f.root / 'backup-continue'
        self.download_start = self.f.root / 'restore-started'
        self.download_end = self.f.root / 'restore-continue'
        self.f.env.update({UPLOAD_FD: 'stale', DOWNLOAD_FD: 'stale'})
        self.update(hold_until=str(self.upload_end), snapshot_commands=['restic'], verify_transfer_admission=True,
                    restore_stall={'stalled': str(self.download_start), 'proceed': str(self.download_end)})

    def stop_transfer(self, child, proceed):
        proceed.touch()
        if child.poll() is None:
            child.terminate()  # Let the real worker reap its child before forcing exit.
            try:
                child.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                self.stop(child)

    def start_wait(self, args, marker, proceed):
        child = self.f.start(*args)
        self.addCleanup(self.stop_transfer, child, proceed)
        self.wait_for(marker.exists, child, 'transfer did not reach its hold point')
        return child

    def finish(self, child, proceed):
        proceed.touch()
        out, err = child.communicate(timeout=self.f.command_timeout)
        self.assertEqual(child.returncode, 0, out + err)

    def overlap(self, *, upload_first):
        if upload_first:
            upload = self.start_wait(self.backup_args, self.upload_start, self.upload_end)
            download = self.start_wait(self.restore_args, self.download_start, self.download_end)
        else:
            download = self.start_wait(self.restore_args, self.download_start, self.download_end)
            upload = self.start_wait(self.backup_args, self.upload_start, self.upload_end)
        self.assertFalse(self.free(LockClass.CLOUD, locks.CLOUD_SLOT))
        self.assertFalse(self.free(LockClass.CLOUD, locks.DOWNLOAD_SLOT))
        self.assertFalse(self.free(LockClass.JOB, locks.OFFSITE_READ))
        [writer_root] = self.f.snapshots()
        [reader_root] = self.f.snapshots(kind=locks.OFFSITE_READ)
        self.assertNotEqual(writer_root.parent, reader_root.parent)
        calls = self.f.executions()
        writer = next(row for row in reversed(calls) if row['name'] == 'restic' and 'backup' in row['args'])
        reader = next(row for row in reversed(calls) if row['name'] == 'restic' and 'restore' in row['args'])
        for row, kind, root, own, absent in ((writer, JOB_KIND, writer_root, UPLOAD_FD, DOWNLOAD_FD),
                                              (reader, locks.OFFSITE_READ, reader_root, DOWNLOAD_FD, UPLOAD_FD)):
            self.assertEqual(row['env']['VANPI_BACKUP_JOB_KIND'], kind)
            self.assertTrue(row['env'][own].isdecimal())
            self.assertIsNone(row['env'][absent])
            self.assertEqual(row['path'], str(root / 'bin' / 'restic'))
        if upload_first:
            self.finish(download, self.download_end)
            self.assertTrue(self.free(LockClass.CLOUD, locks.DOWNLOAD_SLOT))
            self.assertFalse(self.free(LockClass.CLOUD, locks.CLOUD_SLOT))
            self.assertTrue(writer_root.exists())
            self.assertFalse(reader_root.exists())
            self.finish(upload, self.upload_end)
        else:
            self.finish(upload, self.upload_end)
            self.assertTrue(self.free(LockClass.CLOUD, locks.CLOUD_SLOT))
            self.assertFalse(self.free(LockClass.CLOUD, locks.DOWNLOAD_SLOT))
            self.assertTrue(reader_root.exists())
            self.assertFalse(writer_root.exists())
            self.finish(download, self.download_end)
        self.assertEqual((self.target / self.path.relative_to('/')).read_text(), 'content')
        self.assertTrue((self.f.cfg.state / 'remote-restore-test.json').exists())
        self.assertEqual(self.status()['result'], 'ok')
        self.assertTrue(all(self.free(LockClass.CLOUD, slot) for slot in locks.CLOUD_SLOTS))
        self.assertTrue(self.free(LockClass.JOB, locks.OFFSITE_READ))
        self.assertEqual(self.f.snapshots(), [])
        self.assertEqual(self.f.snapshots(kind=locks.OFFSITE_READ), [])

    def test_remote_upload_first(self):
        self.overlap(upload_first=True)

    def test_remote_reader_first(self):
        self.overlap(upload_first=False)


if __name__ == '__main__':
    unittest.main()
