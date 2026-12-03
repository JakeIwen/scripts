"""A read that misses its deadline releases the shared policy lock while it is
still stalled, as reaping a timed-out CLI does; only the read thread closes
the lock descriptor, so no descriptor number is closed while the stalled
thread may still act on it; and abandoned work starts no filesystem mutation."""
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
from pi.tests.backup.disk_policy_fixtures import (
    DEADLINE, POLICYCTL, CountingOpener, DeadlineFixture, RecordingCapture)

READ_THREAD = 'disk-policy-read'
TRY_EXCLUSIVE = ('import fcntl, os, sys\n'
                 'descriptor = os.open(sys.argv[1], os.O_RDWR)\n'
                 'fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)\n')


def exclusive_lock_available(path):
    """Whether an independent process can take the exclusive flock on `path` now."""
    attempt = subprocess.run([sys.executable, '-c', TRY_EXCLUSIVE, os.fspath(path)],
                             capture_output=True, timeout=30)
    return attempt.returncode == 0


class RecordingThreads:
    """The reader's thread-class seam, keeping each read thread it creates.

    A reference taken at creation stays valid however soon the thread ends,
    unlike a scan of live threads after the call.
    """

    def __init__(self):
        self.created = []

    def __call__(self, *args, **kwargs):
        thread = threading.Thread(*args, **kwargs)
        self.created.append(thread)
        return thread


def refers_to(descriptor, path):
    """Whether `descriptor` is open on the file at `path`."""
    try:
        return os.fstat(descriptor).st_ino == os.stat(path).st_ino
    except OSError:
        return False


class HandoffMutex:
    """The holder's mutex seam. Once armed, the read thread's next release of
    it waits until the supervising thread has given up acquiring it, so the
    read resumes, outside the mutex, after the supervisor's whole attempt."""

    def __init__(self, on_armed_release):
        self.real, self.armed = threading.Lock(), False
        self.gave_up = threading.Event()
        self.on_armed_release = on_armed_release

    def acquire(self, blocking=True, timeout=-1):
        acquired = self.real.acquire(blocking, timeout)
        if not acquired:
            self.gave_up.set()
        return acquired

    def release(self):
        if self.armed and threading.current_thread().name == READ_THREAD:
            self.armed = False
            self.on_armed_release()
            self.gave_up.wait(30)
        self.real.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


class LockReleaseTests(DeadlineFixture):
    def setUp(self):
        super().setUp()
        self.policy, self.lock = str(self.policy_dir.policy), str(self.policy_dir.lock)
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)

    def time_out(self, reader):
        """One call that raises TimeoutExpired; returns the read thread it started."""
        reader.thread = threads = RecordingThreads()
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            reader.disks_enabled(RecordingCapture(), DEADLINE)
        self.assertLess(time.monotonic() - started, 5, 'the caller must not wait on the stalled read')
        (thread,) = threads.created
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

    def test_only_the_late_read_closes_the_lock_descriptor(self):
        # The caller unlocks but never closes, so the number cannot be reused
        # while the stalled read may still act on it; the read closes it.
        reader, opener = self.stall_opening(self.policy)
        thread = self.time_out(reader)
        number = opener.descriptors[self.lock]
        self.assertTrue(exclusive_lock_available(self.lock))
        self.assertTrue(refers_to(number, self.lock), 'the caller closed the descriptor')
        self.finish(thread)
        self.assertFalse(refers_to(number, self.lock), 'the late read left the descriptor open')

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

    def test_a_read_resuming_after_the_caller_gave_up_on_the_mutex_releases_and_stops(self):
        # The shared flock succeeds and the read passes its in-mutex check;
        # the deadline passes before it leaves the mutex, and it resumes only
        # after the caller set `abandoned` and gave up waiting for the mutex.
        mutex = HandoffMutex(on_armed_release=lambda: self.clock.advance(DEADLINE + 1))
        real_flock = fcntl.flock

        def flock(descriptor, operation):
            result = real_flock(descriptor, operation)
            if threading.current_thread().name == READ_THREAD and operation == fcntl.LOCK_SH | fcntl.LOCK_NB:
                mutex.armed = True
            return result
        opener = CountingOpener()
        with mock.patch.object(disk_policy.fcntl, 'flock', flock):
            thread = self.time_out(self.reader(opener, mutex=lambda: mutex))
            self.finish(thread)
        self.assertTrue(mutex.gave_up.is_set())
        self.assertEqual(opener.paths[self.policy], 0, 'the read entered the policy read after abandonment')
        self.assertFalse(refers_to(opener.descriptors[self.lock], self.lock))
        self.assertTrue(exclusive_lock_available(self.lock))

    def test_a_stalled_close_in_the_read_does_not_delay_the_timeout(self):
        # The read finished and is closing the lock when the deadline passes.
        real_close, opener = disk_policy.close_quietly, CountingOpener()

        def close(descriptor):
            if threading.current_thread().name == READ_THREAD and descriptor == opener.descriptors.get(self.lock):
                self.clock.advance(DEADLINE + 1)
                self.gate.wait(30)
            real_close(descriptor)
        with mock.patch.object(disk_policy, 'close_quietly', close):
            thread = self.time_out(self.reader(opener))
            # The read unlocked before its close stalled.
            self.assertTrue(exclusive_lock_available(self.lock))
            self.finish(thread)

    def test_a_stalled_unlock_by_the_caller_holds_the_timeout_documented_limit(self):
        # Documented exception (d): the caller's own LOCK_UN on a missed
        # deadline has no bound, as `subprocess.run`'s wait for a killed CLI
        # stuck in the kernel has none; a lock on a local filesystem does not
        # stall there.
        caller, entered = 'disk-policy-caller', threading.Event()
        real_unlock = disk_policy.unlock_quietly

        def unlock(descriptor):
            if threading.current_thread().name == caller:
                entered.set()
                self.gate.wait(30)
            real_unlock(descriptor)
        reader, opener = self.stall_opening(self.policy)
        outcome = []

        def call():
            try:
                reader.disks_enabled(RecordingCapture(), DEADLINE)
            except subprocess.TimeoutExpired as exc:
                outcome.append(exc)
        with mock.patch.object(disk_policy, 'unlock_quietly', unlock):
            calling = threading.Thread(target=call, name=caller)
            calling.start()
            self.assertTrue(entered.wait(10))
            self.assertTrue(calling.is_alive(), 'no TimeoutExpired while the unlock is stalled')
            self.assertEqual(outcome, [])
            self.gate.set()
            calling.join(10)
        self.assertEqual(len(outcome), 1)
        self.assertTrue(reader.latched)


class NoMutationAfterAbandonTests(DeadlineFixture):
    def test_a_classification_stall_past_the_deadline_creates_no_lock_or_directory(self):
        lock_dir = self.policy_dir.root / 'state'
        lock = lock_dir / 'policy.lock'
        self.enterContext(mock.patch.dict(os.environ, {'VANPI_POLICY_LOCK_PATH': str(lock)}))
        gate = threading.Event()
        self.addCleanup(gate.set)

        def before(path):
            if path == str(POLICYCTL):
                self.clock.advance(DEADLINE + 1)
                gate.wait(30)
        opener = CountingOpener(before=before)
        threads = RecordingThreads()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.reader(opener, thread=threads).disks_enabled(RecordingCapture(), DEADLINE)
        (thread,) = threads.created
        gate.set()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(opener.paths[str(lock)], 0)
        self.assertFalse(lock_dir.exists(), 'abandoned work created the lock directory')


if __name__ == '__main__':
    unittest.main()
