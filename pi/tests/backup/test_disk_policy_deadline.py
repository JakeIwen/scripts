"""The disk-policy reader's single deadline, its timeout latch, and that no
answer is reused between calls or across a fork."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

import disk_policy
import icloud_backup as backup
from pi.tests.backup.disk_policy_fixtures import (
    POLICYCTL, CountingOpener, ReaderTestCase, RecordingCapture, cli_answer, outcome, policy_text)

DEADLINE = 20  # check_parked's COMMAND_TIMEOUT_SECONDS


class FakeClock:
    """A monotonic clock that only the reader's own sleeps advance."""

    def __init__(self):
        self.now = 1000.0
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            return self.now

    def sleep(self, seconds):
        with self.lock:
            self.now += seconds

    def advance(self, seconds):
        self.sleep(seconds)


class DeadlineFixture(ReaderTestCase):
    def setUp(self):
        self.policy_dir = self.directory()
        self.policy_dir.write(policy_text(True))
        self.use_environment(self.policy_dir)
        self.clock = FakeClock()

    def reader(self, opener=None, clock=None):
        clock = clock or self.clock
        return disk_policy.DiskPolicyReader(script=str(POLICYCTL), clock=clock,
                                            sleep=getattr(clock, 'sleep', time.sleep),
                                            opener=opener or CountingOpener())

    def hold_exclusive(self):
        """An exclusive writer on the policy lock, released by the returned callable."""
        descriptor = os.open(self.policy_dir.lock, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        released = []

        def release():
            if not released:
                released.append(True)
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)
        self.addCleanup(release)
        return release

    def assert_refuses_without_reading(self, reader):
        opener, capture = CountingOpener(), RecordingCapture()
        reader.opener = opener
        with mock.patch.object(disk_policy.os, 'lstat', side_effect=AssertionError('read after the latch')):
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                reader.disks_enabled(capture, DEADLINE)
        self.assertEqual((sum(opener.paths.values()), capture.calls), (0, []))
        self.assertEqual((caught.exception.cmd, caught.exception.timeout), ([str(POLICYCTL), 'read'], DEADLINE))


class DeadlineAndLatchTests(DeadlineFixture):
    def test_an_exclusive_writer_past_the_deadline_times_out_and_the_latch_outlasts_it(self):
        release = self.hold_exclusive()
        # The CLI under the same writer: the same outcome class at its own timeout.
        self.assertEqual(outcome(lambda: cli_answer(POLICYCTL, 1)), 'TimeoutExpired')
        reader, capture = self.reader(), RecordingCapture()
        started = self.clock()
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            reader.disks_enabled(capture, DEADLINE)
        self.assertEqual((caught.exception.cmd, caught.exception.timeout), ([str(POLICYCTL), 'read'], DEADLINE))
        self.assertGreaterEqual(self.clock() - started, DEADLINE)
        self.assertEqual(capture.calls, [])
        # A real writer now waits behind the held lock; the caller checks again.
        mountinfo = self.policy_dir.root / 'mountinfo'
        mountinfo.write_text('24 1 179:2 / / rw,relatime - ext4 /dev/mmcblk0p2 rw\n')
        writer = subprocess.Popen([str(POLICYCTL), '--no-reconcile', 'disks', 'off'],
                                  env={**os.environ, 'VANPI_POLICY_MOUNTINFO_PATH': str(mountinfo)},
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(writer.stderr.close)
        self.addCleanup(writer.kill)
        self.assert_refuses_without_reading(reader)
        release()
        self.assertEqual(writer.wait(timeout=30), 0, writer.stderr.read())
        self.assertFalse(json.loads(self.policy_dir.policy.read_text())['disks_enabled'])
        self.assert_refuses_without_reading(reader)
        # A fresh process (here a fresh reader) reads the writer's result.
        self.assertFalse(self.reader().disks_enabled(RecordingCapture(), DEADLINE))

    def test_a_result_completed_after_the_deadline_is_not_used(self):
        policy = str(self.policy_dir.policy)

        def late(path):
            if path == policy:
                self.clock.advance(DEADLINE + 1)
        reader, capture = self.reader(CountingOpener(before=late)), RecordingCapture()
        with self.assertRaises(subprocess.TimeoutExpired):
            reader.disks_enabled(capture, DEADLINE)
        self.assertEqual(capture.calls, [])
        self.assert_refuses_without_reading(reader)

    def test_a_fast_path_still_blocked_at_the_deadline_times_out_on_time(self):
        policy, gate = str(self.policy_dir.policy), threading.Event()
        self.addCleanup(gate.set)

        def blocked(path):
            if path == policy:
                gate.wait(30)
        reader, capture = self.reader(CountingOpener(before=blocked), clock=time.monotonic), RecordingCapture()
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            reader.disks_enabled(capture, 0.3)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(capture.calls, [])
        self.assert_refuses_without_reading(reader)

    def test_no_time_left_after_a_slow_fall_through_times_out_without_the_cli(self):
        policy = str(self.policy_dir.policy)
        self.policy_dir.write('{"version": 2,')  # falls through to the CLI

        def slow(path):
            if path == policy:
                self.clock.advance(DEADLINE)  # finishes exactly at the deadline
        reader, capture = self.reader(CountingOpener(before=slow)), RecordingCapture()
        with self.assertRaises(subprocess.TimeoutExpired):
            reader.disks_enabled(capture, DEADLINE)
        self.assertEqual(capture.calls, [])
        self.assert_refuses_without_reading(reader)

    def test_a_slow_fall_through_leaves_the_cli_only_the_time_left(self):
        policy = str(self.policy_dir.policy)
        self.policy_dir.write('{"version": 2,')

        def slow(path):
            if path == policy:
                self.clock.advance(DEADLINE - 5)
        reader = self.reader(CountingOpener(before=slow))
        capture = mock.Mock(return_value='1 1 0\n')
        self.assertTrue(reader.disks_enabled(capture, DEADLINE))
        capture.assert_called_once_with([str(POLICYCTL), 'read'], timeout=5)


class NoReuseTests(DeadlineFixture):
    def test_a_policy_change_between_two_calls_is_read(self):
        reader = self.reader()
        self.assertTrue(reader.disks_enabled(RecordingCapture(), DEADLINE))
        self.policy_dir.replace(policy_text(False))
        self.assertFalse(reader.disks_enabled(RecordingCapture(), DEADLINE))
        self.policy_dir.write(policy_text(True))  # rewritten in place, same inode
        self.assertTrue(reader.disks_enabled(RecordingCapture(), DEADLINE))

    @unittest.skipUnless(hasattr(os, 'fork'), 'needs fork')
    def test_a_policy_change_after_a_fork_is_read_by_the_child(self):
        reader = self.reader(clock=time.monotonic)
        self.assertTrue(reader.disks_enabled(RecordingCapture(), DEADLINE))
        read_end, write_end = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                os.close(read_end)
                self.policy_dir.replace(policy_text(False))
                answer = outcome(lambda: reader.disks_enabled(RecordingCapture(), DEADLINE))
                os.write(write_end, answer.encode())
            finally:
                os._exit(0)
        os.close(write_end)
        with os.fdopen(read_end) as child:
            answer = child.read()
        os.waitpid(pid, 0)
        self.assertEqual(answer, 'off')
        self.assertFalse(reader.disks_enabled(RecordingCapture(), DEADLINE))


class ParkingTimeoutReapingTests(DeadlineFixture):
    """A policy timeout during a running client's work check reaps it through run_attempt."""

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {'VANPI_ICLOUD_IGNITION_FLAG': str(self.policy_dir.root / 'ignition')}))
        self.enterContext(mock.patch.object(backup.admission, 'client_fds', return_value=()))
        self.enterContext(mock.patch.object(disk_policy, 'READER', self.reader()))
        self.cfg = {'guard_interval_seconds': 0.01, 'no_progress_timeout_seconds': 60}

    def attempt(self):
        client = [sys.executable, '-c', 'import time; time.sleep(60)']
        return backup.run_attempt(client, self.cfg, False, False, True, False, None, None, None, False, None)

    def test_a_running_client_is_reaped_and_no_later_client_starts(self):
        real_popen, started = subprocess.Popen, []

        def popen(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            started.append(child)
            self.hold_exclusive()  # the next work check meets a writer that never releases
            return child
        with mock.patch.object(backup.subprocess, 'Popen', side_effect=popen):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.attempt()
        self.assertEqual(len(started), 1)
        self.assertIsNotNone(started[0].returncode)
        self.assertIsNone(backup.CHILD)
        with self.assertRaises(ProcessLookupError):
            os.kill(started[0].pid, 0)
        with mock.patch.object(backup.subprocess, 'Popen') as later:
            with self.assertRaises(subprocess.TimeoutExpired):
                self.attempt()
        later.assert_not_called()


if __name__ == '__main__':
    unittest.main()
