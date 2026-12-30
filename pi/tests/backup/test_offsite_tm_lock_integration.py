"""Recover the lock a killed pinned restic leaves in the disposable Time Machine stage."""
import hashlib
import json
import os
import pwd
import re
import subprocess
import time
import unittest
from unittest.mock import patch

from backup_locks import TIME_MACHINE
from offsite_config import Result
from offsite_tm_stage_fixture import StagedTimeMachineCase, requires_host_pid_namespace
from offsite_tm_state import STAGE_DIR, STAGE_LABEL, load_stage

# `restic cat lock` of the pinned version; uid/gid are omitted only when zero.
LOCK_KEYS = {'time', 'exclusive', 'hostname', 'username', 'pid', 'uid', 'gid'}
LOCK_CONFLICT = 11
LOCK_NAME = re.compile(r'[0-9a-f]{64}')
DEADLINE = 30


@requires_host_pid_namespace
class StagedTimeMachineStaleLocks(StagedTimeMachineCase):
    def setUp(self):
        super().setUp()
        first = self.outcome(self.attempt())
        self.assertEqual(first['result'], Result.OK, first)
        self.local = self.cfg.mount_root / STAGE_LABEL / STAGE_DIR / 'repo'
        self.assertEqual(self.lock_names(), [])

    def command(self, *args):
        return [self.cfg.commands['restic'], '--repo', str(self.local), '--password-file',
                str(self.cfg.password), '--no-cache', *args]

    def restic(self, *args):
        return subprocess.run(self.command(*args), stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=DEADLINE)

    def lock_names(self):
        return sorted(os.listdir(self.local / 'locks'))

    def published_lock(self):
        # A final name can still have mode 0600. Exercise a fully published lock.
        for name in filter(LOCK_NAME.fullmatch, self.lock_names()):
            try:
                if (self.local / 'locks' / name).stat().st_mode & 0o7777 == 0o400:
                    return True
            except FileNotFoundError:
                pass
        return False

    def abandon_lock(self, *args):
        """SIGKILL our own restic as soon as its complete lock is published.

        The reader blocks on a pipe nobody writes. Restic sleeps after writing any
        lock before it does the operation, so prune dies before changing the store.
        """
        child = subprocess.Popen(self.command(*args), stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + DEADLINE
            while not self.published_lock():
                self.assertIsNone(child.poll(), 'restic exited before it published a lock')
                self.assertLess(time.monotonic(), deadline, 'restic published no lock')
                time.sleep(0.001)
        finally:
            child.kill()
            child.communicate(timeout=DEADLINE)
        with self.assertRaises(ProcessLookupError):
            os.kill(child.pid, 0)
        self.assertEqual([path for path in self.local.rglob('*') if '-tmp-' in path.name], [])
        names = self.lock_names()
        self.assertEqual(len(names), 1, names)
        return names[0], child.pid

    def assert_pinned_lock(self, name, pid, *, exclusive):
        path = self.local / 'locks' / name
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), name)
        self.assertEqual(path.stat().st_mode & 0o7777, 0o400)
        read = self.restic('cat', 'lock', name, '--no-lock')
        self.assertEqual(read.returncode, 0, read.stderr)
        lock = json.loads(read.stdout)
        expected = LOCK_KEYS - {key for key, value in (('uid', os.getuid()), ('gid', os.getgid())) if not value}
        self.assertEqual(set(lock), expected)
        self.assertEqual(
            (lock['exclusive'], lock['pid'], lock['hostname'], lock['username']),
            (exclusive, pid, os.uname().nodename, pwd.getpwuid(os.getuid()).pw_name))

    def assert_recovery(self, holder, blocked, *, exclusive, content):
        prior = load_stage(self.cfg)
        name, pid = self.abandon_lock(*holder)
        self.assert_pinned_lock(name, pid, exclusive=exclusive)
        original = (self.local / 'locks' / name).read_bytes()
        refused = self.restic(*blocked)
        self.assertEqual(refused.returncode, LOCK_CONFLICT, refused.stderr)
        self.assertEqual(self.lock_names(), [name])
        self.assertEqual((self.local / 'locks' / name).read_bytes(), original)

        self.changed.write_bytes(content)
        with patch('offsite_tm_maintenance.LOCK_MIN_AGE', 0):  # the lock is seconds old
            status = self.attempt()
        outcome = self.outcome(status)
        self.assertEqual(outcome['result'], Result.OK, status)
        self.assertEqual(self.lock_names(), [])
        stage = load_stage(self.cfg)
        self.assertEqual(stage.parent, prior.snapshot)
        self.assertNotEqual(stage.snapshot, prior.snapshot)
        self.assertNotEqual(outcome['receipt'], prior.receipt)
        self.assertEqual(self.progress['sources'][TIME_MACHINE]['receipt'], outcome['receipt'])
        listed = self.restic('snapshots', '--json')
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual({row['id'] for row in json.loads(listed.stdout)}, {prior.snapshot, stage.snapshot})
        return outcome['receipt']

    def test_next_attempt_recovers_the_lock_of_a_killed_reader_and_of_a_killed_prune(self):
        # One store for both: the second recovery starts from the first one's capture.
        self.assert_recovery(('backup', '--stdin', '--stdin-filename', 'blocked'), ('check',),
                             exclusive=False, content=b'generation after the reader lock')
        receipt = self.assert_recovery(('prune',), ('snapshots',), exclusive=True,
                                       content=b'generation after the prune lock')
        self.restore(receipt, 'recovered-restore', b'generation after the prune lock')


if __name__ == '__main__':
    unittest.main()
