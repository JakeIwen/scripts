"""The cloud workers' HDD policy check, read in-process when that is provably
the answer executing the deployed `policyctl read` would give.

`icloud_backup.check_parked` runs on every guard tick and on the verifier's
0.25 s idle loops, and each `policyctl read` launch costs about 166 ms of CPU
on the Pi. The check keeps uploads off the metered uplink, so it fails closed:
an answer is computed in-process only for a `policyctl` whose bytes hash to a
version in KNOWN_POLICYCTL_SHA256, and only when the policy and lock are
ordinary files. Every other case runs the real CLI on the calling thread, so
each failure keeps the exception type executing the CLI raises. One deadline
bounds the whole call; a missed deadline releases the policy lock the read
may still hold, raises TimeoutExpired and latches the reader. Nothing is
reused between calls except which script bytes were examined, a file identity
and never a policy answer.

Outside the guarantee, on both routes: a kernel-level stall of flock, fstat,
fchmod or close on the filesystem holding the lock or policy file. The CLI
route's `subprocess.run` kills the timed-out CLI and then waits for it with no
deadline, so a CLI stuck in an uninterruptible call blocks the caller; here
the caller's own unlock of the lock on a missed deadline is the one such call.
The files must be on a local filesystem (on the Pi, the ext4 root).
"""
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import threading
import time

POLICYCTL = '/home/pi/scripts/policyctl'
# policyctl versions whose `read` this reader reproduces (shared flock on the
# lock opened O_RDWR|O_CREAT, strict UTF-8 JSON, validate_policy). Adding a
# digest means re-checking those semantics against the new version first.
KNOWN_POLICYCTL_SHA256 = frozenset({
    'e4f485db8ece627214dc4112d376453bd1c7ba3738386732688a69d69d6a96bc',
})
# policyctl derives its paths from these when its module body runs, so they
# are part of what a classification was examined against.
PATH_ENVIRONMENT = ('VANPI_POLICY_PATH', 'VANPI_POLICY_LOCK_PATH')
MAX_POLICY_BYTES = 64 * 1024
# Far above policyctl's size; a larger script is not one this reader knows.
MAX_SCRIPT_BYTES = 1024 * 1024
LOCK_POLL_SECONDS = 0.05
# How often the caller rechecks the deadline while the fast path runs.
WAIT_SLICE_SECONDS = 0.05
# How long a caller that missed the deadline waits for the read thread to
# leave a (non-blocking) call on the lock descriptor before leaving the unlock
# to that thread; only a lock call stalled in the kernel takes longer.
ABANDON_WAIT_SECONDS = 0.05
# The output check check_parked has always applied to `policyctl read`.
DISKS_ON_OUTPUT = re.compile(r'1 [01] [01]')


class PinnedPolicyctl:
    """Helpers compiled from bytes whose digest is pinned, never re-read from the path."""

    def __init__(self, namespace, interpreter):
        self.validate_policy = namespace['validate_policy']
        self.ensure_state_directory = namespace['ensure_state_directory']
        self.policy_path = os.fspath(namespace['POLICY_PATH'])
        self.lock_path = os.fspath(namespace['LOCK_PATH'])
        # The kernel runs the script through this; parsed from the hashed bytes.
        self.interpreter = interpreter


class Abandoned(Exception):
    """The caller gave up on this read; the lock descriptor is no longer the read's to use."""


class SharedLockHolder:
    """The fast path's policy-lock descriptor, shared with the supervising thread.

    When the CLI times out, `subprocess.run` reaps it and so frees its shared
    flock; a stalled thread cannot be reaped, so on a missed deadline the
    caller unlocks the lock itself. The read thread performs only non-blocking
    calls (fstat, fchmod, flock with LOCK_NB) on the descriptor under `mutex`,
    each only while the read is not abandoned, and checks `abandoned` again
    after leaving the mutex, before any blocking work or new filesystem
    mutation. Only the read thread closes the descriptor, after taking it out
    of the holder under the mutex, so the caller never touches a closed (and
    possibly reused) descriptor number, and a stalled close never delays the
    caller.
    """

    def __init__(self, mutex=None):
        self.mutex = mutex if mutex is not None else threading.Lock()
        self.descriptor = None
        self.abandoned = False

    def adopt(self, descriptor):
        """Take the lock descriptor the read just opened; a late open is closed unlocked."""
        with self.mutex:
            if not self.abandoned:
                self.descriptor = descriptor
                return
        close_quietly(descriptor)
        raise Abandoned

    def apply(self, operation, *args):
        """`operation(descriptor, *args)` under the mutex, unless the read was abandoned."""
        result = None
        with self.mutex:
            if not self.abandoned:
                result = operation(self.descriptor, *args)
        self.check()
        return result

    def check(self):
        """Stop, releasing the lock, if the caller gave up; called outside the mutex.

        This check after leaving the mutex is what makes the handoff complete.
        The caller sets `abandoned` before it tries the mutex. If it obtained
        the mutex, it unlocked the lock itself. If it gave up waiting, the read
        thread held the mutex after the flag was set, so this check, made after
        that hold ends, sees the flag. A flag set after this check finds the
        mutex free, since blocking work and mutations run outside it.
        """
        if self.abandoned:
            self.release()
            raise Abandoned

    def release(self):
        """The read's own unlock and close, outside the mutex once the descriptor is its alone."""
        with self.mutex:
            descriptor, self.descriptor = self.descriptor, None
        if descriptor is not None:
            # Unlock before closing: a descriptor duplicated into a child
            # forked meanwhile shares the open file description, and only
            # LOCK_UN drops the flock for every copy.
            unlock_quietly(descriptor)
            close_quietly(descriptor)

    def abandon(self):
        """Called by the supervising thread on a missed deadline: unlock now.

        Only the unlock, the one call a waiting writer needs; the read thread
        closes the descriptor when it next runs. The flag is set before taking
        the mutex (see `check`), and the caller waits for the mutex at most
        ABANDON_WAIT_SECONDS, so a read call stalled under it cannot hold the
        caller past its deadline. The unlock itself is the one call on the
        lock's filesystem the caller makes (documented in the module docstring).
        """
        self.abandoned = True
        if self.mutex.acquire(timeout=ABANDON_WAIT_SECONDS):
            try:
                if self.descriptor is not None:
                    unlock_quietly(self.descriptor)
            finally:
                self.mutex.release()


class FastPathAttempt:
    """One run of the in-process read on its own thread; the caller reads it after `done`."""

    def __init__(self, mutex=None):
        self.done = threading.Event()
        self.answer = None  # True or False; None leaves the call to the CLI
        self.finished_at = None
        self.lock = SharedLockHolder(mutex)


class DiskPolicyReader:
    def __init__(self, script=POLICYCTL, clock=time.monotonic, sleep=time.sleep, opener=os.open,
                 access=os.access, thread=threading.Thread, mutex=threading.Lock):
        self.script = script
        self.clock, self.sleep, self.opener = clock, sleep, opener
        self.access, self.thread, self.mutex = access, thread, mutex
        # (classification key, PinnedPolicyctl or None when not eligible) for the
        # script bytes last examined, replaced as one value so a key never pairs
        # with another key's helpers.
        self.classified = (None, None)
        self.latched = False

    def command(self):
        return [self.script, 'read']

    def disks_enabled(self, capture, timeout):
        """Whether `policyctl read` reports disks on, within `timeout` seconds overall.

        `capture(args, timeout=...)` runs the CLI (icloud_backup.capture) for
        every case the fast path does not answer, with its real exceptions.
        """
        if self.latched:
            raise subprocess.TimeoutExpired(self.command(), timeout)
        deadline = self.clock() + timeout
        answer = self.fast_answer(deadline, timeout)
        if answer is not None:
            return answer
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise self.latch(timeout)
        output = capture(self.command(), timeout=remaining)
        return DISKS_ON_OUTPUT.fullmatch(output.strip()) is not None

    def fast_answer(self, deadline, timeout):
        """The fast path's answer, None to use the CLI, or TimeoutExpired raised."""
        attempt = FastPathAttempt(self.mutex())
        try:
            self.thread(target=self.run_fast_path, args=(attempt, deadline), daemon=True,
                        name='disk-policy-read').start()
        except (RuntimeError, MemoryError):
            return None  # no thread (thread or memory pressure): the CLI, with the time left
        if not self.wait(attempt, deadline) or attempt.finished_at > deadline:
            attempt.lock.abandon()
            raise self.latch(timeout)
        return attempt.answer

    def latch(self, timeout):
        # A fast path that missed its deadline may still be blocked; never start
        # another, and never accept an answer from this process again.
        self.latched = True
        return subprocess.TimeoutExpired(self.command(), timeout)

    def wait(self, attempt, deadline):
        while not attempt.done.is_set():
            remaining = deadline - self.clock()
            if remaining <= 0:
                return attempt.done.is_set()
            attempt.done.wait(min(remaining, WAIT_SLICE_SECONDS))
        return True

    def run_fast_path(self, attempt, deadline):
        try:
            pinned = self.classify()
            if pinned is not None:
                attempt.answer = self.read_ordinary_files(pinned, attempt.lock, deadline)
        except Exception:
            attempt.answer = None
        finally:
            attempt.finished_at = self.clock()
            attempt.done.set()

    def classify(self):
        """The pinned helpers for the script at the path now, or None (use the CLI)."""
        key, info = self.examine()
        if key is None:
            self.classified = (None, None)
            return None
        examined, pinned = self.classified
        if key != examined:
            pinned = self.load_pinned(info) if stat.S_ISREG(info.st_mode) else None
        executable = pinned is not None and self.can_execute(pinned)
        if self.examine()[0] != key:
            # The script or the path variables changed while they were
            # examined, so the bytes hashed and the execute check may describe
            # different files.
            return None
        self.classified = (key, pinned)
        return pinned if executable else None

    def examine(self):
        """(classification key, lstat result) for the script path now, or (None, None)."""
        try:
            info = os.lstat(self.script)
        except OSError:
            return None, None
        environment = tuple(os.environ.get(name) for name in PATH_ENVIRONMENT)
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                info.st_mode, *environment), info

    def can_execute(self, pinned):
        """Whether executing the script could start, checked on every call.

        A noexec remount or a removed interpreter changes nothing in the
        classification key but makes the real command fail; such a call goes
        to the CLI, which then produces that failure itself.
        """
        if not self.access(self.script, os.X_OK):
            return False
        try:
            interpreter_is_file = stat.S_ISREG(os.stat(pinned.interpreter).st_mode)
        except OSError:
            return False
        return interpreter_is_file and self.access(pinned.interpreter, os.X_OK)

    def load_pinned(self, info):
        try:
            descriptor = self.opener(self.script, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            return None
        try:
            if not same_regular_file(os.fstat(descriptor), info):
                return None
            data = read_bounded(descriptor, MAX_SCRIPT_BYTES)
        except OSError:
            return None
        finally:
            os.close(descriptor)
        if data is None or hashlib.sha256(data).hexdigest() not in KNOWN_POLICYCTL_SHA256:
            return None
        interpreter = shebang_interpreter(data)
        if interpreter is None:
            return None
        namespace = {'__name__': 'pinned_policyctl', '__file__': self.script}
        try:
            exec(compile(data, self.script, 'exec'), namespace)
            return PinnedPolicyctl(namespace, interpreter)
        except Exception:
            return None

    def read_ordinary_files(self, pinned, holder, deadline):
        """policyctl's `read` on regular files only, or None for anything else."""
        try:
            lock_info = os.lstat(pinned.lock_path)
        except FileNotFoundError:
            lock_info = None  # created below exactly as policyctl creates it
        if lock_info is not None and not stat.S_ISREG(lock_info.st_mode):
            return None
        policy_info = os.lstat(pinned.policy_path)
        if not stat.S_ISREG(policy_info.st_mode):
            return None
        # Classification and routing may have stalled past the deadline: start
        # no filesystem mutation (directories, a missing lock file) after it.
        holder.check()
        pinned.ensure_state_directory()
        holder.check()
        # The open itself can block (it runs outside the holder's mutex); a
        # descriptor it returns after the caller gave up is closed unlocked.
        holder.adopt(self.opener(pinned.lock_path,
                                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600))
        try:
            if not holder.apply(opened_as_examined, lock_info):
                return None
            holder.apply(os.fchmod, 0o600)
            if not self.share_lock(holder, deadline):
                return None
            # Blocking work: outside the mutex, never touching the lock
            # descriptor, and only after the last apply's check showed the
            # read was not abandoned.
            return self.read_policy(pinned, policy_info)
        finally:
            holder.release()

    def share_lock(self, holder, deadline):
        while not holder.apply(try_shared_flock):
            remaining = deadline - self.clock()
            if remaining <= 0:
                return False
            self.sleep(min(LOCK_POLL_SECONDS, remaining))
        return True

    def read_policy(self, pinned, policy_info):
        descriptor = self.opener(pinned.policy_path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            if not same_regular_file(os.fstat(descriptor), policy_info):
                return None
            data = read_bounded(descriptor, MAX_POLICY_BYTES)
        finally:
            os.close(descriptor)
        if data is None:
            return None
        value = pinned.validate_policy(json.loads(data.decode('utf-8')))
        return value['disks_enabled']


def opened_as_examined(lock, lock_info):
    """The lock descriptor is a regular file and, when it existed, the one lstat'ed."""
    opened = os.fstat(lock)
    return stat.S_ISREG(opened.st_mode) and (lock_info is None or same_regular_file(opened, lock_info))


def try_shared_flock(lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def unlock_quietly(descriptor):
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    except OSError:
        pass  # closing the descriptor still drops its lock


def close_quietly(descriptor):
    try:
        os.close(descriptor)
    except OSError:
        pass  # on Linux the descriptor is released even when close reports an error


def shebang_interpreter(data):
    """The absolute interpreter path a `#!` line in these bytes names, or None."""
    if not data.startswith(b'#!'):
        return None
    fields = data[2:].split(b'\n', 1)[0].split()
    if not fields or not fields[0].startswith(b'/'):
        return None
    return os.fsdecode(fields[0])


def same_regular_file(opened, examined):
    return stat.S_ISREG(opened.st_mode) and (opened.st_dev, opened.st_ino) == (examined.st_dev, examined.st_ino)


def read_bounded(descriptor, limit):
    """The whole file, or None when it is larger than `limit` bytes."""
    chunks, size = [], 0
    while True:
        chunk = os.read(descriptor, limit + 1 - size)
        if not chunk:
            return b''.join(chunks)
        chunks.append(chunk)
        size += len(chunk)
        if size > limit:
            return None


# One reader per process, so a latched timeout refuses every later check.
READER = DiskPolicyReader()


def disks_enabled(capture, timeout):
    """Whether the HDD policy has disks on, as the deployed `policyctl read` reports it."""
    return READER.disks_enabled(capture, timeout)
