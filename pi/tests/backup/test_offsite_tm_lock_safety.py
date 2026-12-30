"""Stale local lock recovery must refuse anything it cannot prove abandoned.

Real descriptors, real flocks and a real store layout; the lock objects are
synthetic ciphertext with canned `restic cat lock` plaintext. Killed restic
processes are exercised separately against the pinned binary.
"""
from datetime import datetime, timedelta, timezone
import errno
import fcntl
import hashlib
import json
import os
import pwd
import secrets
import shutil
import subprocess
import unittest
from unittest.mock import patch

from backup_admission import HeldDescriptor
from backup_lock_fixtures import temporary_registry
from backup_locks import LockClass, lock_path, open_lock, try_flock
from offsite_config import JOB_KIND
from offsite_locks import JOB, OffsiteLocks
from offsite_repository import Interrupted
from offsite_tm_stage_fixture import requires_host_pid_namespace
from offsite_tm_state import STAGE_LABEL, StagePhase
from offsite_tm_store import open_store, reset_stage
# Imported as a module so discovery does not collect its cases a second time.
import test_offsite_tm_store as store_tests

OLD = 3600
NANOSECONDS = '.123456789'


class LockCommands(store_tests.StageCommands):
    def __init__(self, cfg, mount):
        super().__init__(cfg, mount)
        self.plaintext, self.reads, self.on_read = {}, [], None
        self.locks_at_restic = []

    def run(self, name, *args, **kwargs):
        if name != 'restic':
            return super().run(name, *args, **kwargs)
        tail = args[5:]
        if tail[:2] == ('cat', 'lock'):
            self.allowed()
            kwargs['guard']()
            lock_id = tail[2]
            assert tail[3:] == ('--no-lock',), tail
            self.reads.append(lock_id)
            output = self.plaintext[lock_id]
            if self.on_read:
                self.on_read()
            return output
        if tail[0] in ('snapshots', 'forget', 'prune'):
            self.locks_at_restic.append((tail[0], len(os.listdir(self.local / 'locks'))))
        return super().run(name, *args, **kwargs)


def dead_pid():
    child = subprocess.Popen(['/bin/sh', '-c', ':'])
    child.wait()
    return child.pid


def stamp(age, hours=-7):
    zone = timezone(timedelta(hours=hours))
    moment = datetime.now(zone) - timedelta(seconds=age)
    return moment.strftime('%Y-%m-%dT%H:%M:%S') + NANOSECONDS + moment.isoformat()[-6:]


@requires_host_pid_namespace
class LockSafetyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(temporary_registry())
        # The store tests' disposable bigboi stage, owned by a case that is never run.
        self.base = store_tests.StoreTests()
        self.addCleanup(self.base.doCleanups)
        with patch.object(store_tests, 'StageCommands', LockCommands):
            self.base.setUp()
        self.base.provision()
        self.cfg, self.repo, self.commands = self.base.cfg, self.base.repo, self.base.commands
        self.locks_dir = self.commands.local / 'locks'
        self.job_fd = self.lock_fd(JOB_KIND)
        try_flock(self.job_fd, True)
        self.offsite = OffsiteLocks(JOB, self.held_job(JOB_KIND, self.job_fd))
        self.addCleanup(self.offsite.close_resources)
        self.offsite.take(LockClass.DISK, STAGE_LABEL, exclusive=False)
        self.commands.locks = self.offsite

    def lock_fd(self, kind):
        fd = open_lock(lock_path(LockClass.JOB, kind))
        self.addCleanup(os.close, fd)
        return fd

    def held_job(self, kind, fd):
        info = os.fstat(fd)
        return HeldDescriptor(fd, lock_path(LockClass.JOB, kind), info.st_dev, info.st_ino)

    def record(self, **changes):
        record = {'time': stamp(OLD), 'exclusive': False, 'hostname': os.uname().nodename,
                  'username': pwd.getpwuid(os.geteuid()).pw_name, 'pid': dead_pid()}
        # restic omits a zero uid or gid.
        record.update({key: value for key, value in (('uid', os.getuid()), ('gid', os.getgid())) if value})
        record.update(changes)
        return record

    def add_lock(self, record=None, *, text=None, data=None, name=None, age=OLD, mode=0o400):
        data = secrets.token_bytes(64) if data is None else data
        lock_id = hashlib.sha256(data).hexdigest()
        path = self.locks_dir / (name or lock_id)
        path.write_bytes(data)
        path.chmod(mode)
        moment = os.stat(path).st_mtime - age
        os.utime(path, (moment, moment))
        self.commands.plaintext[path.name] = text if text is not None else json.dumps(
            self.record() if record is None else record)
        return path

    def prepare(self):
        with open_store(self.repo, self.base.stage) as store:
            self.base.stage = store.stage
            store.prepare()

    def inventory(self):
        return {path.name: (path.lstat().st_ino, path.lstat().st_mode) for path in self.locks_dir.iterdir()}

    def clear(self):
        for path in list(self.locks_dir.iterdir()):
            if path.is_dir() and not path.is_symlink():
                path.rmdir()
            else:
                path.unlink()
        self.commands.reads.clear()
        self.commands.on_read = None

    def assert_refused(self, *, expected=None):
        """No lock removed, no retention started, and nothing private in the message."""
        before = self.inventory() if expected is None else None
        with self.assertRaises(RuntimeError) as caught:
            self.prepare()
        self.assertEqual(self.inventory() if expected is None else set(self.inventory()),
                         before if expected is None else expected)
        self.assertEqual(self.base.actions(), [])
        message = str(caught.exception)
        for private in (*self.commands.plaintext, os.uname().nodename, str(self.base.mount), '/proc/'):
            self.assertNotIn(private, message)

    def refuses_beside_a_stale_lock(self, make):
        """A provably stale neighbour must survive: the batch is all or nothing."""
        self.add_lock()
        make()
        self.assert_refused()
        self.clear()

    def assert_recovers(self):
        self.commands.locks_at_restic.clear()
        self.prepare()
        self.assertEqual(self.inventory(), {})
        self.assertEqual(self.base.actions()[-1][0], 'prune')
        # Every restic operation that takes a lock runs after the cleanup.
        self.assertTrue(self.commands.locks_at_restic)
        self.assertEqual({count for _, count in self.commands.locks_at_restic}, {0})

    def test_every_provably_stale_lock_is_removed_before_locking_commands(self):
        for record in (self.record(), self.record(exclusive=True), self.record(time=stamp(OLD, hours=0)),
                       self.record(time=stamp(OLD, hours=0)[:-6] + 'Z'), self.record(time=stamp(1900))):
            self.add_lock(record)
        self.add_lock(age=1900)
        with patch('offsite_tm_maintenance._write_diagnostics') as log:
            self.assert_recovers()
        log.assert_called_once_with(['offsite: recovered 6 abandoned local Time Machine staging locks'])
        self.assertEqual(len(self.commands.reads), 6)

    def test_no_locks_needs_no_ownership_proof(self):
        self.offsite.close(LockClass.DISK, STAGE_LABEL)
        self.prepare()
        self.assertEqual(self.commands.reads, [])
        self.assertEqual([args[0] for args in self.base.actions()], ['prune'])

    def test_live_reused_and_unprovable_owners_are_refused(self):
        # A live unrelated process stands for a PID reused since the lock was written.
        live = subprocess.Popen(['sleep', '60'])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        for pid in (os.getpid(), live.pid, 1, 0, -1, 2**22, 2**64, str(dead_pid()), float(dead_pid()), True, None):
            with self.subTest(pid=pid):
                self.refuses_beside_a_stale_lock(lambda: self.add_lock(self.record(pid=pid)))
        for failure in (PermissionError(errno.EPERM, 'fixture'), OSError(errno.EINVAL, 'fixture')):
            with self.subTest(failure=failure), patch('offsite_tm_maintenance.os.kill', side_effect=failure):
                self.add_lock()
                self.assert_refused()
                self.clear()

    def test_foreign_or_unknown_identity_and_schema_are_refused(self):
        changes = [{'hostname': 'another-host'}, {'hostname': ''}, {'username': 'another-user'},
                   {'uid': os.getuid() + 1}, {'gid': os.getgid() + 1}, {'uid': str(os.getuid())},
                   {'exclusive': 0}, {'exclusive': 'false'}, {'exclusive': None}, {'unknown': 1}]
        records = [self.record(**change) for change in changes]
        for missing in ('time', 'exclusive', 'hostname', 'username', 'pid',
                        *(key for key in ('uid', 'gid') if key in records[0])):
            record = self.record()
            del record[missing]
            records.append(record)
        for record in records:
            with self.subTest(record=sorted(record.items())):
                self.refuses_beside_a_stale_lock(lambda: self.add_lock(record))

    def test_malformed_plaintext_is_refused(self):
        good = json.dumps(self.record())
        for text in ('', 'not json', '[]', 'null', f'[{good}]', good + good,
                     good[:-1] + ', "pid": ' + str(dead_pid()) + '}'):
            with self.subTest(text=text):
                self.refuses_beside_a_stale_lock(lambda: self.add_lock(text=text))

    def test_recent_future_or_unreadable_age_is_refused(self):
        naive = stamp(OLD)[:-6]
        for time in (stamp(1700), stamp(0), stamp(-OLD), naive, naive + '+25:00', naive + '-0700',
                     naive + '+01:60',
                     '2026-02-30T00:00:00Z', 'yesterday', 0, None):
            with self.subTest(time=time):
                self.refuses_beside_a_stale_lock(lambda: self.add_lock(self.record(time=time)))
        for age in (1700, 0, -OLD):
            with self.subTest(file_age=age):
                self.refuses_beside_a_stale_lock(lambda: self.add_lock(age=age))

    def test_unsafe_lock_objects_are_refused(self):
        outside = self.base.mount / 'foreign-file'
        outside.write_bytes(b'untouched')
        outside.chmod(0o400)
        linked = self.locks_dir / hashlib.sha256(b'untouched').hexdigest()
        makers = {
            'writable mode': lambda: self.add_lock(mode=0o600),
            'readable by others': lambda: self.add_lock(mode=0o444),
            'name differs from content': lambda: self.add_lock(name='0' * 64),
            'uppercase name': lambda: self.add_lock(name='A' * 64),
            'temporary name': lambda: self.add_lock(name='0' * 64 + '-tmp-1234'),
            'oversized': lambda: self.add_lock(data=b'x' * (16 * 1024 + 1)),
            'symlink': lambda: linked.symlink_to(outside),
            'hardlink': lambda: os.link(outside, linked),
            'fifo': lambda: os.mkfifo(linked, 0o400),
            'directory': lambda: linked.mkdir(mode=0o700),
        }
        for label, make in makers.items():
            with self.subTest(label):
                self.refuses_beside_a_stale_lock(make)
        self.assertEqual(outside.read_bytes(), b'untouched')

    def test_inventory_is_bounded(self):
        record = self.record()
        for _ in range(257):
            self.add_lock(record)
        self.assert_refused()
        next(self.locks_dir.iterdir()).unlink()
        self.assert_recovers()

    def test_missing_or_wrong_job_and_disk_holds_are_refused(self):
        self.add_lock()
        admitted = self.offsite.admitted
        with self.subTest('no disk hold'):
            self.offsite.close(LockClass.DISK, STAGE_LABEL)
            self.assert_refused()
        with self.subTest('exclusive disk hold is not the admitted mode'):
            self.offsite.take(LockClass.DISK, STAGE_LABEL, exclusive=True)
            self.assert_refused()
            self.offsite.close(LockClass.DISK, STAGE_LABEL)
        with self.subTest('unlocked disk descriptor beside another holder'):
            fd = self.offsite.take(LockClass.DISK, STAGE_LABEL, exclusive=False)
            fcntl.flock(fd, fcntl.LOCK_UN)
            other = open_lock(lock_path(LockClass.DISK, STAGE_LABEL))
            try:
                try_flock(other, False)
                self.assert_refused()
            finally:
                os.close(other)
            try_flock(fd, False)
        with self.subTest('shared job hold'):
            try_flock(self.job_fd, False)
            self.assert_refused()
        with self.subTest('unlocked job descriptor'):
            fcntl.flock(self.job_fd, fcntl.LOCK_UN)
            self.assert_refused()
            try_flock(self.job_fd, True)
        with self.subTest('another job kind'):
            fd = self.lock_fd('borg')
            try_flock(fd, True)
            self.offsite.admitted = self.held_job('borg', fd)
            self.assert_refused()
            self.offsite.admitted = admitted
        self.assert_recovers()

    def test_other_pid_namespace_is_refused(self):
        self.add_lock()
        stat = os.stat

        def nested(path, *args, **kwargs):
            info = stat(path, *args, **kwargs)
            if str(path) == '/proc/self/ns/pid':
                return os.stat_result((info.st_mode, info.st_ino + 1, *info[2:10]))
            return info

        with patch('offsite_tm_maintenance.os.stat', side_effect=nested):
            self.assert_refused()
        self.assert_recovers()

    def change_after_the_last_read(self, change):
        first, second = self.add_lock(), self.add_lock()
        expected = {first.name, second.name}

        def on_read():
            if len(self.commands.reads) == 2:
                self.commands.on_read = None
                change(expected, self.locks_dir / self.commands.reads[0])

        self.commands.on_read = on_read
        self.assert_refused(expected=expected)
        self.commands.stopped = False

    def test_anything_changing_after_inspection_removes_nothing(self):
        def replace_inode(expected, path):
            copy = self.base.root / 'replacement'
            shutil.copy2(path, copy)
            copy.replace(path)

        def rewrite(expected, path):
            path.chmod(0o600)
            path.write_bytes(b'different ciphertext')
            path.chmod(0o400)

        def touch_metadata(expected, path):
            path.chmod(0o600)
            path.chmod(0o400)

        def appear(expected, path):
            expected.add(self.add_lock().name)

        def vanish(expected, path):
            expected.remove(path.name)
            path.unlink()

        def lose_disk(expected, path):
            self.offsite.close(LockClass.DISK, STAGE_LABEL)

        def stop(expected, path):
            self.commands.stopped = True

        for change in (replace_inode, rewrite, touch_metadata, appear, vanish, lose_disk, stop):
            with self.subTest(change=change.__name__):
                self.change_after_the_last_read(change)
                self.clear()
                if (LockClass.DISK, STAGE_LABEL) not in self.offsite.resources:
                    self.offsite.take(LockClass.DISK, STAGE_LABEL, exclusive=False)

    def test_replaced_lock_directory_keeps_both_copies(self):
        moved = self.base.root / 'moved-locks'

        def swap(expected, path):
            self.locks_dir.rename(moved)
            self.locks_dir.mkdir(mode=0o700)
            for source in moved.iterdir():
                shutil.copy2(source, self.locks_dir / source.name)

        self.change_after_the_last_read(swap)
        self.assertEqual(len(list(moved.iterdir())), 2)

    def test_owner_pid_reused_after_inspection_removes_nothing(self):
        self.add_lock()
        probes = []

        def kill(pid, signal):
            self.assertEqual(signal, 0)
            probes.append(pid)
            if len(probes) == 1:
                raise ProcessLookupError(errno.ESRCH, 'fixture')

        with patch('offsite_tm_maintenance.os.kill', side_effect=kill):
            self.assert_refused()
        self.assertGreater(len(probes), 1)

    def interrupted_after_one_removal(self, fail):
        """Run cleanup of three stale locks and break it once exactly one is gone."""
        names = {self.add_lock().name for _ in range(3)}
        unlink, removed = os.unlink, []

        def interrupted(name, *args, **kwargs):
            if name not in names:
                return unlink(name, *args, **kwargs)
            if removed:
                fail()
            unlink(name, *args, **kwargs)
            removed.append(name)

        with patch('offsite_tm_maintenance.os.unlink', side_effect=interrupted):
            with self.assertRaises((OSError, RuntimeError)):
                self.prepare()
        return names

    def test_failed_unlink_leaves_a_subset_that_a_restart_finishes(self):
        def fail():
            raise OSError(errno.EIO, 'fixture')

        names = self.interrupted_after_one_removal(fail)
        self.assertEqual(len(self.inventory()), 2)
        self.assertLess(set(self.inventory()), names)
        self.assertEqual(self.base.actions(), [])
        self.assert_recovers()

    def test_cancellation_between_removals_stops_and_a_restart_reproves(self):
        def stop_after_first(name, *args, **kwargs):
            unlink(name, *args, **kwargs)
            if name in names:
                self.commands.stopped = True

        unlink = os.unlink
        names = {self.add_lock().name for _ in range(3)}
        with patch('offsite_tm_maintenance.os.unlink', side_effect=stop_after_first):
            with self.assertRaises(Interrupted):
                self.prepare()
        self.assertEqual(len(self.inventory()), 2)
        self.assertEqual(self.base.actions(), [])
        self.commands.stopped = False
        # The restart trusts nothing from the stopped run: a new live lock blocks it.
        live = self.add_lock(self.record(pid=os.getpid()))
        self.assert_refused()
        live.unlink()
        self.assert_recovers()

    def test_operator_reset_never_removes_locks(self):
        path = self.add_lock()
        self.commands.locks = self.commands
        self.base.phase(StagePhase.RESETTING)
        reset_stage(self.cfg, self.commands, self.base.stage)
        self.assertTrue(path.exists())
        self.assertEqual(self.commands.reads, [])


if __name__ == '__main__':
    unittest.main()
