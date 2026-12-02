"""A read that misses its deadline releases the shared policy lock while it is
still stalled, as the old `subprocess.run` timeout did by reaping the reader,
and the stalled thread never later acts on a descriptor number the process
has reused."""
import fcntl
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

import disk_policy
from pi.tests.backup.disk_policy_fixtures import DEADLINE, CountingOpener, DeadlineFixture, RecordingCapture

READ_THREAD = 'disk-policy-read'
TRY_EXCLUSIVE = ('import fcntl, os, sys\n'
                 'descriptor = os.open(sys.argv[1], os.O_RDWR)\n'
                 'fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)\n')


def exclusive_lock_available(path):
    """Whether an independent process can take the exclusive flock on `path` now."""
    attempt = subprocess.run([sys.executable, '-c', TRY_EXCLUSIVE, os.fspath(path)],
                             capture_output=True, timeout=30)
    return attempt.returncode == 0


def read_threads():
    return {thread for thread in threading.enumerate() if thread.name == READ_THREAD}


class LockReleaseTests(DeadlineFixture):
    def setUp(self):
        super().setUp()
        self.policy, self.lock = str(self.policy_dir.policy), str(self.policy_dir.lock)
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)

    def time_out(self, reader):
        """One call that raises TimeoutExpired; returns the read thread it left behind."""
        before = read_threads()
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            reader.disks_enabled(RecordingCapture(), DEADLINE)
        self.assertLess(time.monotonic() - started, 5, 'the caller must not wait on the stalled read')
        (thread,) = read_threads() - before
        return thread

    def stall_opening(self, stalled_path, on_stall=lambda: None):
        """A reader whose open of `stalled_path` blocks until the gate opens; the
        deadline passes while it is blocked (the fake clock moves past it there)."""
        def before(path):
            if path == stalled_path:
                on_stall()
                self.clock.advance(DEADLINE + 1)
                self.gate.wait(30)
        opener = CountingOpener(before=before)
        return self.reader(opener), opener

    def finish(self, thread):
        self.gate.set()
        thread.join(10)
        self.assertFalse(thread.is_alive())

    def test_a_writer_takes_the_lock_while_a_timed_out_read_is_still_stalled(self):
        held_at_stall = []
        reader, opener = self.stall_opening(
            self.policy, on_stall=lambda: held_at_stall.append(not exclusive_lock_available(self.lock)))
        thread = self.time_out(reader)
        self.assertEqual(held_at_stall, [True], 'the read held the shared lock when it stalled')
        writer = self.start_writer()
        self.assertEqual(writer.wait(timeout=10), 0, writer.stderr.read())
        self.assertTrue(thread.is_alive(), 'the writer ran while the read was still stalled')
        self.assertFalse(json.loads(self.policy_dir.policy.read_text())['disks_enabled'])
        self.finish(thread)

    def test_the_late_read_never_touches_a_reused_descriptor_number(self):
        reader, opener = self.stall_opening(self.policy)
        thread = self.time_out(reader)
        number = opener.descriptors[self.lock]
        self.assertTrue(exclusive_lock_available(self.lock))
        # The process reuses the number for an unrelated file and locks it.
        unrelated_path = self.policy_dir.root / 'unrelated'
        unrelated_path.write_text('')
        unrelated = os.open(unrelated_path, os.O_RDWR)
        if unrelated != number:
            os.dup2(unrelated, number)
            os.close(unrelated)
        self.addCleanup(os.close, number)
        fcntl.flock(number, fcntl.LOCK_EX)
        self.finish(thread)
        self.assertEqual(os.fstat(number).st_ino, unrelated_path.stat().st_ino, 'the late read closed it')
        self.assertFalse(exclusive_lock_available(unrelated_path), 'the late read unlocked it')

    def test_a_lock_open_that_returns_after_the_deadline_is_closed_without_a_flock(self):
        real_flock, read_thread_flocks = fcntl.flock, []

        def flock(descriptor, operation):
            if threading.current_thread().name == READ_THREAD:
                read_thread_flocks.append(operation)
            return real_flock(descriptor, operation)
        reader, opener = self.stall_opening(self.lock)
        with mock.patch.object(disk_policy.fcntl, 'flock', flock):
            thread = self.time_out(reader)
            self.finish(thread)
        late = opener.descriptors[self.lock]
        self.assertEqual(read_thread_flocks, [])
        self.assertEqual(opener.paths[self.policy], 0)
        try:
            still_open = os.fstat(late).st_ino == os.stat(self.lock).st_ino
        except OSError:
            still_open = False
        self.assertFalse(still_open, 'the late lock descriptor was left open')
        self.assertTrue(exclusive_lock_available(self.lock))

    def test_a_lock_call_stalled_under_the_mutex_releases_the_lock_when_it_returns(self):
        # The documented limit: the caller cannot close a descriptor while a
        # call on it is in progress, so it times out on time and the read
        # thread drops the lock itself the moment that call returns.
        real_flock = fcntl.flock

        def flock(descriptor, operation):
            result = real_flock(descriptor, operation)
            if threading.current_thread().name == READ_THREAD and operation == fcntl.LOCK_SH | fcntl.LOCK_NB:
                self.clock.advance(DEADLINE + 1)
                self.gate.wait(30)
            return result
        with mock.patch.object(disk_policy.fcntl, 'flock', flock):
            thread = self.time_out(self.reader())
            self.assertFalse(exclusive_lock_available(self.lock))
            self.finish(thread)
        self.assertTrue(exclusive_lock_available(self.lock))


if __name__ == '__main__':
    unittest.main()
