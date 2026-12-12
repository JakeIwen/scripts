"""Shared fixtures for the disk-policy reader tests: policy directories, script
copies, route recording and outcome classes compared with the real CLI."""
from collections import Counter
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import disk_policy
import icloud_backup as backup

REPO = Path(__file__).resolve().parents[3]
POLICYCTL = REPO / 'pi/scripts/policyctl'
DEADLINE = 20  # check_parked's COMMAND_TIMEOUT_SECONDS


def policy_text(disks=True, torrents=True, version=2, **extra):
    value = {'version': version, 'disks_enabled': disks, 'torrents_enabled': torrents, **extra}
    return json.dumps(value, sort_keys=True)


def legacy_text(disks=True):
    return json.dumps({'version': 1, 'disks_enabled': disks, 'torrents_enabled': True,
                       'allow_starlink_torrents': False})


def tighten_read_policy(source):
    original = ('def read_policy():\n    with policy_lock(exclusive=False):\n'
                '        return read_policy_unlocked()\n')
    assert original in source
    return source.replace(original, 'def read_policy():\n    raise PolicyError("tightened read")\n')


class RecordingCapture:
    """The worker's real capture(); a call means the CLI route answered."""

    def __init__(self):
        self.calls = []

    def __call__(self, args, timeout):
        self.calls.append(list(args))
        return backup.capture(args, timeout=timeout)


class CountingOpener:
    """The reader's os.open seam, counting opens per path and keeping the last descriptor."""

    def __init__(self, before=None):
        self.paths = Counter()
        self.descriptors = {}
        self.before = before

    def __call__(self, path, flags, mode=0o777):
        path = os.fspath(path)
        self.paths[path] += 1
        if self.before is not None:
            self.before(path)
        self.descriptors[path] = os.open(path, flags, mode)
        return self.descriptors[path]


def cli_answer(script, timeout):
    """What check_parked concluded before the reader: run the CLI, match its output."""
    output = backup.capture([os.fspath(script), 'read'], timeout=timeout)
    return disk_policy.DISKS_ON_OUTPUT.fullmatch(output.strip()) is not None


def outcome(call):
    """The outcome class: on, off, or the exception type the caller sees."""
    try:
        return 'on' if call() else 'off'
    except Exception as exc:  # the class is what the callers dispatch on
        return type(exc).__name__


class PolicyDirectory:
    """One independent policy/lock pair under its own directory."""

    def __init__(self, root):
        self.root = Path(root)
        self.config = self.root / 'config'
        self.config.mkdir(parents=True)
        self.policy = self.config / 'policy.json'
        self.lock = self.config / 'policy.lock'

    def environment(self):
        return {'VANPI_POLICY_PATH': str(self.policy), 'VANPI_POLICY_LOCK_PATH': str(self.lock)}

    def write(self, text, encoding='utf-8'):
        self.policy.write_bytes(text.encode(encoding) if isinstance(text, str) else text)

    def replace(self, text):
        temporary = self.config / '.policy.new'
        temporary.write_text(text)
        os.replace(temporary, self.policy)

    def script_copy(self, transform=None, mode=0o755):
        script = self.root / 'policyctl'
        data = POLICYCTL.read_text()
        script.write_text(transform(data) if transform else data)
        script.chmod(mode)
        return script


class ReaderTestCase(unittest.TestCase):
    def directory(self):
        return PolicyDirectory(self.enterContext(tempfile.TemporaryDirectory()))

    def use_environment(self, directory):
        self.enterContext(mock.patch.dict(os.environ, directory.environment()))

    def lstat_kind(self, path):
        try:
            return stat.S_IFMT(os.lstat(path).st_mode)
        except FileNotFoundError:
            return None


def wait_until(condition, message, timeout=10):
    """Poll `condition` until it holds; the tests wait on conditions, never fixed sleeps."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f'timed out waiting until {message}')
        time.sleep(0.01)


def require_unprivileged(case):
    if os.geteuid() == 0:
        case.skipTest('permission rows need an unprivileged owner; root bypasses file modes')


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

    def reader(self, opener=None, clock=None, **seams):
        clock = clock or self.clock
        return disk_policy.DiskPolicyReader(script=str(POLICYCTL), clock=clock,
                                            sleep=getattr(clock, 'sleep', time.sleep),
                                            opener=opener or CountingOpener(), **seams)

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

    def start_writer(self):
        """A real `policyctl disks off` writer, which takes the exclusive policy lock."""
        mountinfo = self.policy_dir.root / 'mountinfo'
        mountinfo.write_text('24 1 179:2 / / rw,relatime - ext4 /dev/mmcblk0p2 rw\n')
        # The isolated policy has no torrent client. Exit 1 means pgrep found none.
        writer = subprocess.Popen([str(POLICYCTL), '--no-reconcile', 'disks', 'off'],
                                  env={**os.environ, 'VANPI_POLICY_MOUNTINFO_PATH': str(mountinfo),
                                       'VANPI_POLICY_PGREP': '/usr/bin/false'},
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(writer.stderr.close)
        self.addCleanup(writer.kill)
        return writer

    def assert_refuses_without_reading(self, reader):
        opener, capture = CountingOpener(), RecordingCapture()
        reader.opener = opener
        with mock.patch.object(disk_policy.os, 'lstat', side_effect=AssertionError('read after the latch')):
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                reader.disks_enabled(capture, DEADLINE)
        self.assertEqual((sum(opener.paths.values()), capture.calls), (0, []))
        self.assertEqual((caught.exception.cmd, caught.exception.timeout), ([str(POLICYCTL), 'read'], DEADLINE))
