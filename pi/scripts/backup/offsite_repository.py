"""Bounded subprocess supervision and local repository trust boundary."""
# codeshape: allow-size this file is a member of the frozen per-run code closure
# (offsite_config's closure set, the installer cohort); persisted_cause sits beside
# the exception classes it dispatches on, and the stream reader needs the failure
# category helpers, so a split is circular or changes the closure and the installer
# cohort. Splitting the subprocess supervisor out is a separate refactor.
from contextlib import contextmanager
import errno
from functools import lru_cache, partial
import json
import os
from pathlib import Path
import re
import resource
import secrets
import selectors
import signal
import socket
import stat
import subprocess
import sys
import time

from backup_locks import LockBusy, LockClass
from offsite_config import GUARD_SECONDS, LABEL_PATTERN, MARKER, MAX_CAUSE, REPO_ID_PATTERN
from offsite_config import PROXY_VARIABLES, REPO_PATH, SCHEMA, STOP_SECONDS, MarkerRecord, RepositoryRecords
from offsite_config import validate_marker
from time_machine_store import atomic_json

# The Pi's registry of known repositories (label -> MarkerRecord), root-only.
REPOSITORIES = 'repos.json'


RESTIC_REPOSITORY_LOCKED = 'restic:repository-locked'
# Pinned restic 0.19.1 maps IsAlreadyLocked to this exit status.
RESTIC_LOCK_EXIT = 11


class RepositoryLocked(RuntimeError):
    def __init__(self):
        super().__init__(RESTIC_REPOSITORY_LOCKED)


class Interrupted(RuntimeError):
    pass


# offsite_mounts.sh release exit codes (OFFSITE.md "Locks").
RELEASED, RELEASE_BUSY, ALREADY_UNMOUNTED = 0, 3, 4
REDACTED = '[redacted]'
# Bound cooperative stop latency without a filesystem probe for each repository object.
SHARE_GUARD_ENTRIES = 128


def _write_diagnostics(lines):
    """Best effort only; never flush stderr or change its shared file status flags."""
    # Darwin Unix sockets do not reliably honor per-send MSG_DONTWAIT.
    if not sys.platform.startswith('linux') or sys.stderr is None:
        return
    data = ('\n'.join(lines) + '\n').encode('ascii')
    try:
        fd = sys.stderr.fileno()
        mode = os.fstat(fd).st_mode
        if stat.S_ISSOCK(mode):
            # Wrapping the fd must not apply a configured global socket timeout to it.
            if socket.getdefaulttimeout() is not None:
                return
            # systemd supplies a Unix stream socket; this flag applies only to this send.
            journal = socket.socket(fileno=fd)
            try:
                journal.send(data, socket.MSG_DONTWAIT)
            finally:
                journal.detach()
        elif stat.S_ISFIFO(mode) or os.isatty(fd):
            # Reopen, not dup: the new file description owns its O_NONBLOCK flag.
            writer = os.open(f'/proc/self/fd/{fd}', os.O_WRONLY | os.O_NONBLOCK | os.O_NOCTTY)
            try:
                os.write(writer, data)
            finally:
                os.close(writer)
        # Regular files can block on I/O even with O_NONBLOCK. Don't write to them here.
    except (OSError, ValueError):
        pass


def no_core_dumps():
    # restic and this process's own commands hold the repository key and the DSM password; a core
    # file would leave them on disk. As a preexec the child's rclone inherits it; call it directly
    # before this process reads a credential.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


# Linux ioprio_set ABI. The Pi and its Linux test lane use aarch64.
IOPRIO_SET_SYSCALL = {'aarch64': 30, 'x86_64': 251}
IOPRIO_WHO_PROCESS = 1
IOPRIO_BEST_EFFORT_4 = (2 << 13) | 4


@lru_cache(maxsize=1)
def _ioprio_setter():
    # Resolve the syscall in the supervisor, not in the child between fork and exec.
    import ctypes
    syscall = ctypes.CDLL(None).syscall
    return partial(syscall, IOPRIO_SET_SYSCALL[os.uname().machine], IOPRIO_WHO_PROCESS, 0,
                   IOPRIO_BEST_EFFORT_4)


def _set_probe_priority(set_ioprio):
    try:
        original_nice = os.getpriority(os.PRIO_PROCESS, 0)
        if original_nice < 0:
            # A nonstandard caller might not be able to restore a negative nice.
            return
        if original_nice:
            os.setpriority(os.PRIO_PROCESS, 0, 0)
        try:
            if set_ioprio() != 0:
                raise OSError
        except Exception:
            if original_nice:
                os.setpriority(os.PRIO_PROCESS, 0, original_nice)
    except Exception:
        pass  # No I/O before exec: Popen is still waiting for this child.


def _spawn_command(name, argv, *, probe_priority, pass_fds, **kwargs):
    preexec = no_core_dumps if name == 'restic' else None
    if name != 'restic' and probe_priority and sys.platform.startswith('linux'):
        try:
            preexec = partial(_set_probe_priority, _ioprio_setter())
        except (OSError, KeyError, ImportError, AttributeError):
            pass
    return subprocess.Popen(argv, pass_fds=pass_fds, preexec_fn=preexec, **kwargs)


class CommandFailed(RuntimeError):
    """A fixed command exited with an unaccepted status.

    The message is redacted (for restic it is only the fixed `restic exited <rc>[:
    <category>]`); `output` is the command's raw text, for callers that only
    classify it (offsite_remote, offsite_remote_init) and never print or store it.
    name, returncode and category build the persisted form (persisted_cause).
    """

    def __init__(self, message, output, *, name=None, returncode=None, category=None):
        super().__init__(message)
        self.output = output
        self.name, self.returncode, self.category = name, returncode, category


# restic writes a failed operation as `<op> <path>: <errno text>`. Matching only the
# errno phrase at the end keeps a file name holding the same words from setting one.
# Table order is the precedence when a run reports both.
FAILURE_CATEGORIES = (('input-output-error', ': input/output error'),
                      ('no-space', ': no space left on device'))
WITHHELD = 'detail withheld (too long)'
# parse_line's value for a line that is not JSON, told apart from JSON `null`.
NOT_JSON = object()
# restic 0.19.1's normal (stdout) lines that end with a caller-supplied path, at the
# default verbosity of the commands run here without --json: restore's headers
# (cmd/restic/cmd_restore.go:246,262, with data.Snapshot's String) and init's
# (cmd/restic/cmd_init.go:90). Its diagnostics go to stderr, which shares the pipe,
# and some have no fixed form (check's bare errors, cmd_check.go:321,325,400; the
# exit message of a non-fatal error, main.go:213), so every other plain line is
# examined as a diagnostic. With --json restic prints none of these (verbosity 0).
NORMAL_OUTPUT = re.compile(r'restoring snapshot [0-9a-f]{8} of \[.*\] at .* to .*'
                           r'|verifying files in .*'
                           r'|created restic repository [0-9a-f]{10} at .*')


def parse_line(text):
    """The one parse of a command output line: its JSON value, or NOT_JSON."""
    try:
        return json.loads(text)
    except ValueError:
        return NOT_JSON


def output_lines(text):
    """A command's lines as they were on the wire: split at LF only.

    str.splitlines would also split at characters such as U+2028 or U+0085, which
    can occur inside a file name and would cut a JSON message in two.
    """
    return text.split('\n')


def errno_category(text):
    text = text.strip().lower()
    return next((category for category, suffix in FAILURE_CATEGORIES if text.endswith(suffix)), None)


def line_category(text, event):
    """The failure category a line reports, examining only error text, never paths or progress.

    A JSON `error` event is examined by its error.message (never its item); a
    JSON `exit_error` (restic's final fatal message, main.go:136-150) line by line
    of its message, as restic prints it without --json; any other JSON value
    yields none. A non-JSON line is examined whole unless it is one of restic's
    normal output lines (NORMAL_OUTPUT).
    """
    if event is NOT_JSON:
        return None if NORMAL_OUTPUT.fullmatch(text) else errno_category(text)
    if not isinstance(event, dict):
        return None
    if event.get('message_type') == 'error':
        error = event.get('error')
        message = error.get('message') if isinstance(error, dict) else None
        return errno_category(message) if isinstance(message, str) else None
    if event.get('message_type') == 'exit_error':
        message = event.get('message')
        if not isinstance(message, str):
            return None
        return first_category({errno_category(part) for part in output_lines(message)})
    return None


def first_category(categories):
    return next((category for category, _ in FAILURE_CATEGORIES if category in categories), None)


def persisted_cause(exc, label=None):
    """The only text an exception may leave in status, history, evidence or a notification.

    Built from a fixed form per kind, never from command output or a filesystem
    exception's file names, and never cut short verbatim: a text over MAX_CAUSE
    (after label) is replaced whole. Interrupted and RepositoryLocked texts are
    fixed or classified tokens the scheduler and dashboard match exactly, so they
    pass unchanged (the longest is far below the limit). LockBusy is an OSError
    without errno or strerror whose text is a fixed template naming a lock-registry
    entry (offsite_locks.BUSY_CAUSES, backup_locks), so it passes unchanged too.
    """
    if isinstance(exc, (Interrupted, RepositoryLocked, LockBusy)):
        cause = str(exc)
    elif isinstance(exc, CommandFailed):
        if exc.name is None or type(exc.returncode) is not int:
            cause = type(exc).__name__
        else:
            cause = f'{exc.name} exited {exc.returncode}' + (f': {exc.category}' if exc.category else '')
    elif isinstance(exc, OSError):
        if isinstance(exc.strerror, str) and exc.strerror:
            cause = f'{type(exc).__name__}: {exc.strerror}'
        elif type(exc.errno) is int:
            cause = f'{type(exc).__name__}: {errno.errorcode.get(exc.errno, f"errno {exc.errno}")}'
        else:
            # Only free text, which may name a file: the class alone is safe.
            cause = type(exc).__name__
    else:
        cause = str(exc)
    text = f'{label}: {cause}' if label else cause
    if len(text) <= MAX_CAUSE:
        return text
    return f'{label}: {WITHHELD}' if label else f'{type(exc).__name__}: {WITHHELD}'


class CommandTimedOut(RuntimeError):
    """The command output reader reached its deadline."""


def secret_forms(secret):
    """The secret as printed raw and inside JSON strings (Go's encoder also escapes <, > and &)."""
    escaped = json.dumps(secret, ensure_ascii=False)[1:-1]
    go = escaped.replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    return {secret, escaped, go, json.dumps(secret)[1:-1]}


def redacted(text, hidden):
    """Diagnostic text with every form of each secret replaced; never applied to text that is parsed."""
    for form in sorted({form for secret in hidden if secret for form in secret_forms(secret)}, key=len, reverse=True):
        text = text.replace(form, REDACTED)
    return text


class Commands:
    def __init__(self, cfg, locks, *, budget=None):
        # locks: the admitted offsite_locks.OffsiteLocks whose descriptors children inherit.
        self.cfg, self.locks = cfg, locks
        self.cancelled = None  # the signal's name, once TERM/INT arrives
        self.stopped = None  # the latched stop cause; see stop_cause()
        self.remote_control = None  # admitted remote backup's label and immutable revision
        self.schedule_guard = None  # installed only on an admitted automatic attempt
        self.deadline = None if budget is None else time.monotonic() + budget
        self._probe_cleanup_deadline = None
        self._payload = None
        self._paused_seconds = 0.0

    def budget_left(self):
        return self.deadline is None or time.monotonic() < self.deadline

    def bounded_timeout(self, timeout):
        if self.deadline is None:
            return timeout
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise CommandTimedOut('advisory budget exhausted')
        return remaining if timeout is None else min(remaining, timeout)

    def run_setup(self, args, *, timeout, **kwargs):
        try:
            return subprocess.run(args, timeout=self.bounded_timeout(timeout), **kwargs)
        except subprocess.TimeoutExpired:
            raise CommandTimedOut('command timed out') from None

    @contextmanager
    def limit_probe_deadline(self, deadline):
        """Cap probe commands and their cleanup without extending an advisory budget."""
        previous, previous_cleanup = self.deadline, self._probe_cleanup_deadline
        self.deadline = self._probe_cleanup_deadline = deadline if previous is None else min(previous, deadline)
        try:
            yield self.deadline
        finally:
            self.deadline, self._probe_cleanup_deadline = previous, previous_cleanup

    @contextmanager
    def pause_payload(self, diagnostics=None):
        """Yield None when idle, True when quiesced, or False when pause cannot be proved."""
        payload = self._payload
        if payload is None:
            if diagnostics is not None:
                diagnostics.append('offsite: payload pause idle')
            yield None
            return
        from offsite_smb import PauseResult
        started = time.monotonic()
        outcome = payload.pause(self.allowed)
        finished = time.monotonic()
        paused = outcome.result == PauseResult.CONFIRMED
        if diagnostics is not None:
            elapsed = finished - started
            if paused:
                diagnostics.append(f'offsite: payload pause confirmed elapsed={elapsed:.3f}s')
            else:
                states = ' '.join(f'{state}={count}' for state, count in outcome.unstopped) or 'none'
                diagnostics.append(f'offsite: payload pause not-proved reason={outcome.result.value} '
                                   f'elapsed={elapsed:.3f}s unstopped {states}')
        yield paused
        if paused:
            payload.resume()
            # Credit only a confirmed pause that ended in a successful resume.
            self._paused_seconds += time.monotonic() - finished

    @contextmanager
    def signals(self):
        def stop(signum, frame):
            self.cancelled = signal.Signals(signum).name
        previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            yield
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def stop_cause(self):
        """Why the run must stop (TERM/INT or the ignition flag), or None; once seen, for good."""
        # Latched: on_stop may already have closed the run's holds, so an
        # ignition flag that clears again must not let later work run without them.
        if self.stopped is None:
            if self.cancelled:
                self.stopped = f'Stopped by {self.cancelled}; rerun when parked to resume'
            elif self.cfg.ignition.exists() or self.cfg.ignition.is_symlink():
                self.stopped = 'Ignition is on; rerun when parked to resume'
            elif self.remote_control is not None:
                from offsite_control import stop_cause
                self.stopped = stop_cause(self.cfg, self.remote_control)
            if self.stopped is None and self.schedule_guard is not None:
                self.stopped = self.schedule_guard.stop_cause()
        return self.stopped

    def allowed(self):
        cause = self.stop_cause()
        if cause:
            raise Interrupted(cause)

    def run(self, name, *args, **kwargs):
        """Run one fixed command and return its output; any nonzero exit raises."""
        return self.execute(name, *args, accept=(0,), **kwargs)[1]

    def status(self, name, *args, accept, **kwargs):
        """Return the exit code of a command whose accepted nonzero codes carry meaning."""
        return self.execute(name, *args, accept=accept, **kwargs)[0]

    def execute(self, name, *args, accept, timeout=60, input_text=None, line=None, guard=None, cleanup=False,
                rest_auth=None, rclone_env=None, redact=(), holds=True, on_stop=None, probe_priority=False, stage_fd=None):
        """Run one fixed command; returns (exit code, output).

        The output and every `line` are the command's raw text, so parsed JSON is
        never altered; only this method's error text is redacted. `line` gets each
        streamed line with its JSON value (parse_line), and a streamed output keeps
        only a tail of the lines that are not JSON messages (_streamed). rest_auth's
        secret and every string in redact are replaced there, and callers that
        print output use the repository's redact() (plan review R3).
        rclone_env (restic only, never with rest_auth) carries the shared-folder
        transport's RCLONE_* values; afterwards any rclone server restic left
        behind is stopped. holds=False passes only the job descriptor; on_stop
        runs once if a stop arrives while a cleanup command (which ignores stops) still runs.
        """
        if not cleanup:
            self.allowed()
        timeout = self.bounded_timeout(timeout)
        argv = [self.cfg.commands[name], *map(str, args)]
        environment = self._environment(name, holds, rest_auth, rclone_env)
        hidden = (*redact, *(rest_auth[1:] if rest_auth else ()))
        fds = self.locks.fds(resources=holds)
        if stage_fd is not None:
            if name != 'restic' or not holds or guard is None or not stat.S_ISDIR(os.fstat(stage_fd).st_mode):
                raise ValueError('A staging directory can only accompany a guarded restic command')
            fds = (*fds, stage_fd)
        with _spawn_command(name, argv, probe_priority=probe_priority, env=environment,
                            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            pass_fds=fds, start_new_session=True) as child:
            payload = None
            previous_payload, previous_pause = self._payload, self._paused_seconds
            self._paused_seconds = 0.0
            try:
                if name == 'restic' and guard is not None:
                    from offsite_smb import PayloadPause
                    payload = self._payload = PayloadPause(child, self.cfg.commands['rclone'] if rclone_env else None)
                input_data = None
                if input_text is not None:
                    if self.deadline is None:
                        child.stdin.write(input_text.encode())
                        child.stdin.close()
                    else:
                        input_data = memoryview(input_text.encode())
                output, categories = self._read(child, timeout, line, guard, cleanup, on_stop, input_data)
                try:
                    rc = child.wait(timeout=self.bounded_timeout(STOP_SECONDS))
                except subprocess.TimeoutExpired as exc:
                    if not self.budget_left():
                        raise CommandTimedOut('advisory budget exhausted') from None
                    raise RuntimeError(f'{name} closed output but failed to exit') from exc
                if rc not in accept:
                    if name == 'restic' and rc == RESTIC_LOCK_EXIT and (rest_auth is not None or rclone_env is not None):
                        raise RepositoryLocked()
                    raise self._failure(name, rc, output, hidden, categories, streamed=line is not None)
                return rc, output
            finally:
                self._payload, self._paused_seconds = previous_payload, previous_pause
                self._finish_child(child, payload, self.cfg.commands['rclone'] if rclone_env is not None else None)

    @staticmethod
    def _failure(name, rc, output, hidden, categories, *, streamed):
        """The CommandFailed for an unaccepted exit; restic's names only its exit and category.

        restic's output can name any source file (progress, errors), so none of it
        enters the message. Other commands are fixed tools whose redacted tail
        stays in the message; it is still never persisted (persisted_cause).
        """
        if name != 'restic':
            return CommandFailed(f'{name} exited {rc}: {redacted(output, hidden)[-3000:].strip()}', output,
                                 name=name, returncode=rc)
        if not streamed:
            # A streamed command's lines were classified as they arrived.
            categories = {line_category(text, parse_line(text)) for text in output_lines(output)}
        category = first_category(categories)
        message = f'restic exited {rc}' + (f': {category}' if category else '')
        return CommandFailed(message, output, name=name, returncode=rc, category=category)

    def _finish_child(self, child, payload, rclone):
        stopped = payload is not None and payload.has_stopped_members
        try:
            if stopped:
                # A partial proof may still have stopped restic or its descendants.
                payload.close()
            # After SIGKILL the group signal is only for members discovery missed.
            # Signal before polling the unreaped leader in the partial-pause case.
            if stopped or child.poll() is None:
                signal_group(child, signal.SIGTERM)
            if child.poll() is None:
                grace = STOP_SECONDS
                # A timed-out probe must not spend another full TERM grace while restic is paused.
                if self._probe_cleanup_deadline is not None:
                    grace = max(0, min(grace, self._probe_cleanup_deadline - time.monotonic()))
                try:
                    self._wait_discarding_output(child, grace)
                except subprocess.TimeoutExpired:
                    signal_group(child, signal.SIGKILL)
                    child.wait()
        finally:
            try:
                if rclone is not None:
                    # restic is gone; the run's snapshot is removed only after the rclone reaper.
                    from offsite_smb import reap
                    reap(rclone)
            finally:
                if payload is not None:
                    payload.close()
                if stopped:
                    _write_diagnostics(['offsite: restic:paused-payload-killed-lock-may-remain'])

    @staticmethod
    def _wait_discarding_output(child, grace):
        """wait(timeout=grace) that keeps reading the child's pipe and throws the bytes away.

        restic's TERM handler writes its notice to this same pipe before it
        cancels and unlocks; with per-item output and nobody reading, a full pipe
        would block it there until the SIGKILL. Nothing read is parsed or kept.
        Ends when the child exits or the deadline passes, never waiting for EOF
        (an rclone grandchild can hold the write end); reads are non-blocking.
        Draining is best effort: if the selector or the pipe fails (OSError, or
        ValueError for an unusable descriptor), a plain wait finishes the same
        deadline, so the caller's timed SIGKILL still runs and no grace restarts.
        """
        deadline = time.monotonic() + grace
        try:
            stream = child.stdout
            fd = None if stream is None or stream.closed else stream.fileno()
            if fd is not None:
                os.set_blocking(fd, False)
            with selectors.DefaultSelector() as selector:
                if fd is not None:
                    selector.register(fd, selectors.EVENT_READ)
                while child.poll() is None:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise subprocess.TimeoutExpired(child.args, grace)
                    if fd is None:
                        child.wait(timeout=left)
                        break
                    if not selector.select(min(left, 0.05)):
                        continue
                    try:
                        if not os.read(fd, 65536):
                            selector.unregister(fd)
                            fd = None  # EOF: nothing left to drain, just wait out the rest.
                    except BlockingIOError:
                        pass
        except (OSError, ValueError):
            child.wait(timeout=max(0, deadline - time.monotonic()))

    def _environment(self, name, holds, rest_auth, rclone_env):
        # Every held job/disk/data/slot descriptor is inherited (holds=False:
        # only the job's), so an orphaned child (restic above all) keeps the
        # run's holds visible to the drain.
        environment = self.locks.child_environment({**os.environ, 'LC_ALL': 'C'}, resources=holds)
        if rclone_env is not None:
            if (name != 'restic' or rest_auth is not None or not rclone_env
                    or any(not key.startswith('RCLONE_') for key in rclone_env)):
                raise ValueError('An rclone environment is only allowed for restic, without REST authentication')
            from offsite_smb import without_ambient
            environment = {**without_ambient(environment), **rclone_env}
        if name == 'restic':
            environment = {key: value for key, value in environment.items() if not key.startswith('RESTIC_')}
            environment['RESTIC_PROGRESS_FPS'] = '0.2'
        if rest_auth is not None:
            if name != 'restic' or len(rest_auth) != 2:
                raise ValueError('REST authentication is only allowed for restic')
            environment.update(RESTIC_REST_USERNAME=rest_auth[0], RESTIC_REST_PASSWORD=rest_auth[1])
            environment = {key: value for key, value in environment.items() if key.lower() not in PROXY_VARIABLES}
        return environment

    def _read(self, child, timeout, line, guard, cleanup, on_stop, input_data=None):
        started = time.monotonic()
        next_guard = started
        buffer, output, categories = b'', '', set()
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            if input_data is not None:
                os.set_blocking(child.stdin.fileno(), False)
                selector.register(child.stdin, selectors.EVENT_WRITE)
            while selector.get_map():
                now = time.monotonic()
                if not cleanup:
                    self.allowed()
                elif on_stop is not None and self.stop_cause():
                    on_stop()
                    on_stop = None
                # Pausing stops the payload's clock, not the advisory or schedule clocks.
                if timeout is not None and now - started - self._paused_seconds > timeout:
                    raise CommandTimedOut('command timed out')
                if guard and now >= next_guard:
                    guard()
                    next_guard = time.monotonic() + GUARD_SECONDS
                for key, _ in selector.select(self.bounded_timeout(0.25)):
                    if key.fileobj is child.stdin:
                        input_data = self._feed_input(selector, child.stdin, input_data)
                        continue
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    buffer += chunk
                    if len(buffer) > 16 * 1024 * 1024:
                        raise RuntimeError('command output exceeded bounded line size')
                    while b'\n' in buffer:
                        raw, buffer = buffer.split(b'\n', 1)
                        text = raw.decode('utf-8', errors='replace')
                        if line:
                            output = self._streamed(text + '\n', line, output, categories)
                            continue
                        output += text + '\n'
                        if len(output) > 16 * 1024 * 1024:
                            raise RuntimeError('command output exceeded discovery limit')
        if buffer:
            text = buffer.decode('utf-8', errors='replace')
            if line:
                output = self._streamed(text, line, output, categories)
            else:
                output += text
        return output, categories

    @staticmethod
    def _streamed(text, line, output, categories):
        """Hand one streamed line to its consumer; never retain a JSON message.

        The line is parsed once, here. restic's JSON messages (status lines with
        current_files, error events with item) are never retained; an error or
        exit_error event or a non-JSON line contributes only its category. The
        retained tail of other lines is in-memory diagnostics for
        CommandFailed.output and is never persisted.
        """
        body = text[:-1] if text.endswith('\n') else text
        event = parse_line(body)
        consumed = line(body, event)
        category = line_category(body, event)
        if category:
            categories.add(category)
        # A copy consumer also suppresses rclone statistics and verbose path lines.
        if consumed is True or (isinstance(event, dict) and 'message_type' in event):
            return output
        return (output + text)[-65536:]

    @staticmethod
    def _feed_input(selector, stream, data):
        try:
            data = data[os.write(stream.fileno(), data):]
        except BlockingIOError:
            return data
        if not data:
            selector.unregister(stream)
            stream.close()
        return data


EXIT_RECHECK_SECONDS = 2


def signal_group(child, sig):
    """Signal a command's process group, tolerating one that just exited.

    A child that exits between poll() and the signal is gone (ESRCH on Linux,
    EPERM on macOS while its leader is an unreaped zombie); raising would turn
    a stop or a finished guard command into a spurious failure. The error is
    swallowed only once the child is confirmed exited; against a live child (a real
    permission denial) it propagates, since the caller would otherwise wait on
    a process it failed to signal.
    """
    try:
        os.killpg(child.pid, sig)
    except (ProcessLookupError, PermissionError) as exc:
        # macOS reports EPERM while the child is still tearing down, before
        # poll() can reap it, so give an exiting child a short bounded moment.
        try:
            child.wait(timeout=EXIT_RECHECK_SECONDS)
        except subprocess.TimeoutExpired:
            raise exc from None


def private_directory(path, owner):
    if path.is_symlink():
        raise RuntimeError(f'Unsafe private directory: {path}')
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = path.stat()
    if info.st_uid != owner or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError(f'Private directory must be owner-only mode 0700: {path}')


def read_record(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise RuntimeError(f'Missing or unsafe record: {path}')
    return json.loads(path.read_text())


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def durable_json(path, value):
    atomic_json(path, value)
    sync_directory(path.parent)


def password(cfg, create=False):
    path = cfg.password
    if create:
        private_directory(path.parent, cfg.owner)
        if not path.exists() and not path.is_symlink():
            # Exclusive creation never replaces the one password shared by all drives.
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w') as stream:
                stream.write(secrets.token_urlsafe(48) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
            sync_directory(path.parent)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != cfg.owner or
            stat.S_IMODE(info.st_mode) != 0o600 or info.st_size < 32):
        raise RuntimeError('Offsite password must be a root-owned mode-0600 regular file')


def records(cfg, optional=False) -> RepositoryRecords:
    path = cfg.state / REPOSITORIES
    if optional and not path.exists() and not path.is_symlink():
        return {'schema': SCHEMA, 'repos': {}}
    info = path.lstat()
    if info.st_uid != cfg.owner or stat.S_IMODE(info.st_mode) != 0o600:
        raise RuntimeError('Known repositories must be owner-only')
    value = read_record(path)
    if (not isinstance(value, dict) or type(value.get('schema')) is not int or
            value['schema'] != SCHEMA or not isinstance(value.get('repos'), dict)):
        raise RuntimeError('Invalid known repository record')
    for label, marker in value['repos'].items():
        validate_marker(marker, label)
    return value


def register(cfg, known: RepositoryRecords, marker: MarkerRecord):
    """Add a new label's marker to the records read as `known`, keeping every other entry.

    Callers hold job-offsite (prepare-disk also the exclusive legacy lock), so no
    other writer can change repos.json between their read and this write.
    """
    validate_marker(marker, marker.get('label'))
    if marker['label'] in known['repos']:
        raise RuntimeError(f"{marker['label']} is already a known repository; nothing registered")
    known['repos'][marker['label']] = marker
    durable_json(cfg.state / REPOSITORIES, known)


def block_device_number(path):
    """The kernel device number, not the filesystem holding its /dev node."""
    info = os.stat(path)
    if not stat.S_ISBLK(info.st_mode):
        raise RuntimeError('Verified offsite source is not a block device')
    return info.st_rdev


class LocalRepository:
    transport_kind = None  # a local disk has no network transport

    def __init__(self, cfg, commands, label):
        if not re.fullmatch(LABEL_PATTERN, label):
            raise ValueError('Label must be 1–16 ASCII letters/digits/dot/underscore/hyphen')
        self.cfg, self.commands, self.label = cfg, commands, label
        self.mount = cfg.mount_root / label
        self.path = self.mount / REPO_PATH

    def exact_mount(self, label=None, *, cleanup=False):
        label = label or self.label
        target = self.cfg.mount_root / label
        if target.is_symlink() or target.resolve() != target:
            raise RuntimeError(f'Unsafe mount path: {target}')
        device = self.commands.run('mounts', 'resolve', label, cleanup=cleanup).strip()
        if not device.startswith('/') or '\n' in device:
            raise RuntimeError(f'Ambiguous device for {label}')
        source = self.commands.run('findmnt', '-rn', '-M', target, '-o', 'SOURCE', cleanup=cleanup).strip()
        if source != device:
            # findmnt's SOURCE can name a bind-mounted subdirectory or a share: never in the message.
            raise RuntimeError(f'{target} is not mounted from exact label {label}')
        targets = self.commands.run('findmnt', '-rn', '-S', device, '-o', 'TARGET', cleanup=cleanup).strip()
        if targets != str(target):
            raise RuntimeError(f'{label} has unexpected or duplicate mounts')
        return device

    def mount_source(self, label, on_mount=None):
        # A full successful findmnt inventory distinguishes absence from probe failure.
        rows = json.loads(self.commands.run('findmnt', '--json', '--list', '-o', 'TARGET,SOURCE'))
        entries = rows.get('filesystems')
        if not isinstance(entries, list) or not entries:
            raise RuntimeError('Cannot establish mount inventory')
        target = self.cfg.mount_root / label
        existing = any(row.get('target') == str(target) for row in entries)
        if not existing:
            if on_mount:
                on_mount(label)
            self.commands.run('mounts', 'mount', label)
        self.exact_mount(label)
        return not existing

    def hold_target(self):
        """Shared target-disk lock, taken before mounting; the ignition drain waits on it."""
        self.commands.locks.take(LockClass.DISK, self.label, exclusive=False)

    def release(self, label):
        """Unmount a disk this run mounted unless another job still holds it.

        The run's own descriptor must already be closed. Returns a note for the
        two expected non-errors; anything else raises as a cleanup error.
        The helper inherits only the job descriptor, and a stop arriving while it
        runs closes every resource descriptor at once: a stalled unmount must not
        keep the run's other disks (the target above all) past a drain's wait.
        """
        rc = self.commands.status('mounts', 'release', label, cleanup=True, holds=False,
                                  on_stop=self.commands.locks.close_resources,
                                  accept=(RELEASED, RELEASE_BUSY, ALREADY_UNMOUNTED))
        return {RELEASED: None, RELEASE_BUSY: f'{label}: left mounted; another job holds its disk lock',
                ALREADY_UNMOUNTED: f'{label}: already unmounted (by a drain or another job)'}[rc]

    def unmount(self):
        self.commands.locks.close(LockClass.DISK, self.label)
        return self.release(self.label)

    def restic(self, *args, **kwargs):
        return self.commands.run('restic', '--repo', self.path, '--password-file',
                                 self.cfg.password, '--no-cache', *args, **kwargs)

    def redact(self, text):
        """Text fit to print or record; a local repository passes no secret to restic."""
        return text

    def share_for_smb(self):
        """Add cross-uid access inside the verified repository, never to its marker/mount.

        DSM's non-root SMB uid differs from Pi root. Descriptor-relative, no-follow
        opens keep a replaced entry from redirecting chmod outside the repository;
        fchmod also avoids Linux's unsupported chmod(follow_symlinks=False).
        """
        if getattr(self, 'remote', False):
            raise RuntimeError('Only local repositories can be shared for SMB')
        self.commands.allowed()
        expected_device = self.exact_mount()
        if self.path.resolve() != self.path:
            raise RuntimeError('Unsafe repository directory for SMB sharing')
        rejected = {'symlinks': 0, 'filesystem boundaries': 0, 'special files': 0, 'hard links': 0}
        visited = 0

        def share(parent, name):
            nonlocal visited
            if visited % SHARE_GUARD_ENTRIES == 0 or self.commands.cancelled:
                self.commands.allowed()
            visited += 1
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                rejected['symlinks'] += 1
                return
            if info.st_dev != device:
                rejected['filesystem boundaries'] += 1
                return
            directory = stat.S_ISDIR(info.st_mode)
            if not directory and not stat.S_ISREG(info.st_mode):
                rejected['special files'] += 1
                return
            # A file hard-linked elsewhere would change permissions outside this tree.
            if not directory and info.st_nlink != 1:
                rejected['hard links'] += 1
                return
            wanted = 0o777 if directory else 0o666
            if not directory and stat.S_IMODE(info.st_mode) & wanted == wanted:
                return
            flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if directory else os.O_NONBLOCK)
            fd = os.open(name, flags, dir_fd=parent)
            try:
                current = os.fstat(fd)
                if (current.st_dev, current.st_ino, current.st_mode, current.st_nlink) != (
                        info.st_dev, info.st_ino, info.st_mode, info.st_nlink):
                    raise RuntimeError('Repository entry changed during SMB sharing')
                if directory:
                    with os.scandir(fd) as entries:
                        for entry in entries:
                            share(fd, entry.name)
                mode = stat.S_IMODE(os.fstat(fd).st_mode)
                if mode | wanted != mode:
                    os.fchmod(fd, mode | wanted)
            finally:
                os.close(fd)

        # Pin the verified mount too, so opening the root cannot follow a replaced parent.
        mount_fd = os.open(self.mount, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            device = os.fstat(mount_fd).st_dev
            if block_device_number(expected_device) != device:
                raise RuntimeError('Offsite mount changed before SMB sharing')
            root = os.stat(REPO_PATH, dir_fd=mount_fd, follow_symlinks=False)
            if not stat.S_ISDIR(root.st_mode) or root.st_dev != device:
                raise RuntimeError('Unsafe repository directory for SMB sharing')
            share(mount_fd, REPO_PATH)
        finally:
            os.close(mount_fd)
        self.commands.allowed()
        if any(rejected.values()):
            detail = ', '.join(f'{count} {kind}' for kind, count in rejected.items() if count)
            raise RuntimeError(f'Repository SMB sharing refused {detail}')

    def check(self, subset=None):
        owned, verified = [], False
        self.hold_target()
        try:
            self.commands.allowed()
            self.mount_source(self.label, on_mount=owned.append)
            self.verify()
            verified = True
            options = ['--read-data-subset', subset] if subset else []
            output = self.restic('check', *options, timeout=None, guard=self.exact_mount)
            try:
                self.share_for_smb()
            except Exception:
                # Passing restic evidence survives a stop or refusal during the permission walk.
                print(output, end='', flush=True)
                raise
            return output
        finally:
            try:
                if owned or (verified and self.commands.cancelled):
                    note = self.unmount()
                    if note:
                        print(note, file=sys.stderr, flush=True)
            finally:
                self.commands.locks.close(LockClass.DISK, self.label)

    def verify(self):
        self.exact_mount()
        password(self.cfg)
        marker = read_record(self.mount / MARKER)
        validate_marker(marker, self.label)
        known = records(self.cfg)['repos'].get(self.label)
        if known != marker:
            raise RuntimeError('Offsite marker/repository is not recorded on this Pi')
        if self.path.is_symlink() or self.path.resolve() != self.path or not self.path.is_dir():
            raise RuntimeError('Unsafe repository directory')
        actual = json.loads(self.restic('cat', 'config')).get('id')
        if actual != marker['repo_id']:
            raise RuntimeError('Unknown repository ID: restic config does not match the recorded marker')
        return marker
