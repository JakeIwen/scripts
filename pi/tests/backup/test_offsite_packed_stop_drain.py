"""A stopped restic whose output fills the pipe still gets to clean up before the grace runs out.

restic's TERM handler writes its notice to stderr, the pipe the supervisor reads,
before it cancels and unlocks the repository. With per-item (--verbose=2) output
that pipe is easily full when a stop arrives, so the supervisor has to keep
reading during the termination grace or restic blocks there until the SIGKILL.
"""
from dataclasses import replace
import errno
import os
from pathlib import Path
import selectors
import signal
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import offsite_repository
from offsite_config import STOP_SECONDS
from offsite_repository import Commands, Interrupted
from pi.tests.backup.offsite_fixtures import OffsiteFixture, command_double

# Models restic: writes one line, waits until the parent has stopped reading,
# then fills the pipe (no size assumed: non-blocking writes until EAGAIN) and
# blocks in a further write. On TERM it first writes a notice to stderr (the
# same pipe), and only then runs its cleanup (the marker) and exits.
FLOODING_CHILD = '''
import os
from pathlib import Path
import signal
import time

root = Path(os.environ['DRAIN_ROOT'])
signal.alarm(30)  # watchdog: never outlive a broken test


def stop(signum, frame):
    os.write(2, b'signal terminated received, cleaning up\\n')
    (root / 'cleaned-up').touch()
    os._exit(130)


signal.signal(signal.SIGTERM, stop)
(root / 'child.pid').write_text(str(os.getpid()))
line = b'{"message_type":"verbose_status","action":"new","item":"/' + b'x' * 200 + b'"}\\n'
os.write(1, line)
while not (root / 'parent-stopped-reading').exists():
    time.sleep(0.002)
os.set_blocking(1, False)
for chunk in (line, b'x'):  # then single bytes, so not even the short notice fits
    try:
        while True:
            os.write(1, chunk)
    except BlockingIOError:
        pass
os.set_blocking(1, True)
(root / 'pipe-full').touch()
while True:
    os.write(1, line)
'''



# Ignores TERM, so only the supervisor's timed SIGKILL ends it; the alarm bounds
# it on its own should a broken supervisor never send one.
TERM_IGNORING_CHILD = '''
import os
from pathlib import Path
import signal
import time

signal.alarm(15)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(os.environ['DRAIN_ROOT'], 'child.pid').write_text(str(os.getpid()))
os.write(1, b'{"message_type":"status"}\\n')
while True:
    time.sleep(1)
'''
GRACE = 3.0
LATE = 2.6  # a failure this far into the grace leaves only the rest of it


def failing_cleanup_selector(stage):
    """_read's selector is real; the termination drain's fails at `stage`."""
    real, made = selectors.DefaultSelector, []

    class LateFailure:
        def __init__(self):
            self.inner, self.until = real(), time.monotonic() + LATE

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.inner.close()

        def register(self, fileobj, events):
            if stage == 'register':
                raise ValueError('Invalid file descriptor: -1')
            return self.inner.register(fileobj, events)

        def select(self, timeout):
            if stage == 'select' and time.monotonic() + timeout >= self.until:
                time.sleep(max(0, self.until - time.monotonic()))
                raise OSError(errno.EBADF, 'Bad file descriptor')
            return self.inner.select(timeout)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    def factory():
        made.append(stage)
        if len(made) == 1:
            return real()
        if stage == 'create':
            raise OSError(errno.ENOMEM, 'Cannot allocate memory')
        return LateFailure()
    return SimpleNamespace(DefaultSelector=factory, EVENT_READ=selectors.EVENT_READ,
                           EVENT_WRITE=selectors.EVENT_WRITE)


class StopCase(unittest.TestCase):
    child = FLOODING_CHILD

    def setUp(self):
        self.f = OffsiteFixture()
        self.addCleanup(self.f.close)
        self.root = Path(self.f.root)
        cfg = replace(self.f.cfg, commands={**self.f.cfg.commands, 'restic': str(command_double(self.child))})
        self.commands = Commands(cfg, self.f.locks())

    def assert_reaped(self):
        pid = int((self.root / 'child.pid').read_text())
        # A zombie also answers signal 0. Test that the PID is gone, not merely dead.
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


class DrainFailureTests(StopCase):
    child = TERM_IGNORING_CHILD

    def test_a_failing_drain_still_kills_at_the_original_deadline_and_keeps_the_stop(self):
        for stage in ('create', 'register', 'select'):
            with self.subTest(stage=stage):
                (self.root / 'child.pid').unlink(missing_ok=True)
                stopped = []

                def line(text, event):
                    if not stopped:
                        stopped.append(time.monotonic())
                        os.kill(os.getpid(), signal.SIGTERM)

                environment = {**self.f.env, 'DRAIN_ROOT': str(self.root)}
                with (patch.dict(os.environ, environment, clear=True), self.commands.signals(),
                      patch.object(offsite_repository, 'STOP_SECONDS', GRACE),
                      patch.object(offsite_repository, 'selectors', failing_cleanup_selector(stage))):
                    self.commands.cancelled = self.commands.stopped = None
                    with self.assertRaisesRegex(Interrupted, 'Stopped by SIGTERM'):
                        self.commands.execute('restic', 'backup', '--json', accept=(0,), line=line, timeout=60)
                elapsed = time.monotonic() - stopped[0]
                # Killed at the grace's own deadline: not earlier, and a late failure
                # (stage select, at LATE) does not start another grace.
                self.assertGreater(elapsed, GRACE - 0.3)
                self.assertLess(elapsed, GRACE + 1.2)
                self.assert_reaped()


class StopDrainTests(StopCase):

    def wait_for(self, path, seconds=10):
        deadline = time.monotonic() + seconds
        while not path.exists():
            if time.monotonic() > deadline:
                raise AssertionError(f'{path.name} never appeared')
            time.sleep(0.002)

    def test_term_with_a_full_pipe_lets_restic_clean_up_and_exit_inside_the_grace(self):
        stopped = []

        def line(text, event):
            if stopped:
                return
            # Stop reading until the child has filled the pipe, then stop the
            # run the way TERM does; _read unwinds without reading again.
            (self.root / 'parent-stopped-reading').touch()
            self.wait_for(self.root / 'pipe-full')
            stopped.append(time.monotonic())
            os.kill(os.getpid(), signal.SIGTERM)

        environment = {**self.f.env, 'DRAIN_ROOT': str(self.root)}
        with patch.dict(os.environ, environment, clear=True), self.commands.signals():
            with self.assertRaisesRegex(Interrupted, 'Stopped by SIGTERM'):
                self.commands.execute('restic', 'backup', '--json', accept=(0,), line=line, timeout=60)
        elapsed = time.monotonic() - stopped[0]
        self.assertTrue((self.root / 'cleaned-up').exists(), f'child was killed after {elapsed:.1f}s')
        self.assertLess(elapsed, STOP_SECONDS / 3)
        self.assert_reaped()


if __name__ == '__main__':
    unittest.main()
