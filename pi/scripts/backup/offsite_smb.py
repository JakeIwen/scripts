"""Runtime pieces of the shared-folder (SMB) transport: restic's rclone backend.

Validation of the remote.json record lives in offsite_config.validate_transport,
which the NAS receiver also installs; nothing here validates it again. restic
starts `<rclone> serve restic --stdio ...` itself and passes it its environment,
so the SMB credentials travel only in RCLONE_SMB_* variables, the password in
rclone's obscured form, and never in argv or a config file.
"""
from collections import Counter
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import time

from offsite_config import PROXY_VARIABLES, RCLONE_VERSION
from offsite_repository import no_core_dumps

# What restic runs as `<rclone.program> <rclone.args> <remote>`. --append-only makes
# rclone refuse deleting repository data (locks excepted), so a buggy or hostile
# restic command cannot prune; a compromised Pi can still bypass it (plan review R8).
SERVE_ARGS = ('serve', 'restic', '--stdio', '--append-only')
# A lingering server is recognised by its program path followed by these arguments.
SERVE_PREFIX = SERVE_ARGS[:3]
# Extra in-flight pack reads hide SMB round trips, but each restore worker can hold a pack in RAM.
PARALLEL_READ_OPTIONS = ('-o', 'rclone.connections=8')
COPY_STATS_INTERVAL = 10
COPY_STATS_ARGS = ('--stats', f'{COPY_STATS_INTERVAL}s', '--stats-one-line',
                   '--stats-log-level', 'NOTICE', '--use-json-log')
CHILD_SECONDS = 10
REAP_SECONDS = 5
AMBIENT_PREFIXES = ('RCLONE_', 'RESTIC_')
OBSCURED_PATTERN = r'[A-Za-z0-9_-]{22,}'


def checked_program(rclone_path):
    # Absolute only: restic and subprocess would otherwise search PATH for "rclone".
    if not isinstance(rclone_path, str) or not os.path.isabs(rclone_path):
        raise ValueError('The rclone program must be an absolute path')
    return rclone_path


def restic_repository(transport):
    """restic strips `rclone:`; rclone gets the on-the-fly remote `:smb:<share>/<path>`."""
    return 'rclone::smb:{}/{}'.format(transport['share'], transport['path'])


def restic_options(rclone_path, *, copy_stats=False):
    args = (*SERVE_ARGS, *COPY_STATS_ARGS) if copy_stats else SERVE_ARGS
    return ['-o', 'rclone.program=' + checked_program(rclone_path), '-o', 'rclone.args=' + ' '.join(args)]


def minimal_environment():
    # No HOME, PATH or ambient RCLONE_*: nothing but the argv and stdin can steer rclone.
    return {'LC_ALL': 'C', 'RCLONE_CONFIG': ''}


def child(rclone_path, args, run, input_text=None):
    """One short rclone command; its output is never put in an error message."""
    try:
        return run([checked_program(rclone_path), *args], input=input_text, capture_output=True, text=True,
                   env=minimal_environment(), timeout=CHILD_SECONDS, check=False,
                   preexec_fn=no_core_dumps)  # obscure holds the DSM password
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(f'Cannot run {rclone_path}; install rclone v{RCLONE_VERSION} there') from None


def obscure(rclone_path, password, run=subprocess.run):
    """rclone's reversible obscured form, which RCLONE_SMB_PASS must carry; password via stdin."""
    result = child(rclone_path, ('obscure', '-'), run, input_text=password + '\n')
    obscured = result.stdout.strip()
    if result.returncode or not re.fullmatch(OBSCURED_PATTERN, obscured) or obscured == password:
        raise RuntimeError(f'rclone obscure failed (exit {result.returncode})')
    return obscured


def check_rclone_version(rclone_path, run=subprocess.run):
    result = child(rclone_path, ('version',), run)
    if result.returncode or result.stdout.splitlines()[:1] != ['rclone v' + RCLONE_VERSION]:
        raise RuntimeError(f'{rclone_path} is not rclone v{RCLONE_VERSION}; reinstall it or update '
                           'offsite_config.RCLONE_VERSION after testing the new version in the Linux lane')


def without_ambient(base_env):
    """base_env minus every variable that could redirect restic, rclone or their traffic."""
    return {key: value for key, value in base_env.items()
            if not key.upper().startswith(AMBIENT_PREFIXES) and key.lower() not in PROXY_VARIABLES}


def rclone_environment(transport, obscured, base_env):
    # RCLONE_CONFIG='' loads no config file, so a stray rclone.conf cannot add or redirect remotes.
    return {**without_ambient(base_env), 'RCLONE_CONFIG': '', 'RCLONE_SMB_HOST': transport['address'],
            'RCLONE_SMB_PORT': str(transport['port']), 'RCLONE_SMB_USER': transport['user'],
            'RCLONE_SMB_PASS': obscured}


def lingering(processes, rclone_path):
    """PIDs among (pid, argv) rows that are restic servers started from rclone_path."""
    prefix = (rclone_path, *SERVE_PREFIX)
    return [pid for pid, argv in processes if tuple(argv[:len(prefix)]) == prefix]


def process_ids(proc):
    return [int(entry.name) for entry in os.scandir(proc) if entry.name.isdigit()]


def processes(proc=Path('/proc')):
    """(pid, argv) for every process whose command line is readable."""
    try:
        entries = process_ids(proc)
    except FileNotFoundError:
        if sys.platform.startswith('linux'):
            raise
        return []  # Non-Linux test hosts never run a real rclone server.
    rows = []
    for name in entries:
        try:
            raw = (proc / str(name) / 'cmdline').read_bytes()
        except OSError:
            continue  # exited meanwhile, or a kernel thread
        argv = [part.decode('utf-8', 'surrogateescape') for part in raw.split(b'\0')]
        rows.append((name, argv[:-1] if argv and argv[-1] == '' else argv))
    return rows


PROC = Path('/proc')
# Let threads stuck in disk reads finish and stop before giving up on the pause.
PAUSE_SECONDS = 10
STOPPED_STATES = frozenset((b'T', b't', b'Z', b'X'))
# Both dedicated launchers use KillMode=mixed with the final cgroup SIGKILL.
OFFSITE_SERVICE_CGROUPS = frozenset({
    '0::/system.slice/vanpi-offsite-auto.service',
    '0::/system.slice/vanpi-offsite.service',
})


def _service_cgroup():
    return (PROC / 'self/cgroup').read_text().strip()


def _check_pause_deadline(deadline):
    if time.monotonic() >= deadline:
        raise TimeoutError('offsite payload discovery deadline')


def _proc_stat(path):
    try:
        return path.read_bytes().rsplit(b')', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return None


def _task_paths(pid, deadline):
    try:
        with os.scandir(PROC / str(pid) / 'task') as tasks:
            for task in tasks:
                _check_pause_deadline(deadline)
                yield Path(task.path)
    except (FileNotFoundError, ProcessLookupError):
        return


def _task_children(pid, deadline):
    children = set()
    for task in _task_paths(pid, deadline):
        try:
            for child in (task / 'children').read_bytes().split():
                _check_pause_deadline(deadline)
                children.add(int(child))
        except (FileNotFoundError, ProcessLookupError):
            if task.exists():
                return None  # A running kernel may omit CONFIG_CHECKPOINT_RESTORE.
    return children


def _payload_members(root, rclone, deadline):
    # The fallback and orphan check run only after the initial restic SIGSTOP.
    # The server's frozen executable is unique to this run, as in the reaper.
    members = {root}
    rows = {}
    prefix = b'' if rclone is None else b'\0'.join(map(os.fsencode, (rclone, *SERVE_PREFIX, '')))
    with os.scandir(PROC) as processes:
        for entry in processes:
            _check_pause_deadline(deadline)
            if not entry.name.isdigit():
                continue
            pid, path = int(entry.name), Path(entry.path)
            row = _proc_stat(path / 'stat')
            if row is None:
                continue
            rows[pid] = row
            try:
                if int(row[3]) == root:
                    members.add(pid)
                elif prefix:
                    with (path / 'cmdline').open('rb', buffering=0) as cmdline:
                        if cmdline.read(len(prefix)) == prefix:
                            members.add(pid)
            except (FileNotFoundError, ProcessLookupError):
                continue
    while True:
        children = set()
        for pid, row in rows.items():
            _check_pause_deadline(deadline)
            if pid not in members and int(row[1]) in members:
                children.add(pid)
        if not children:
            return {pid: rows[pid][19] for pid in members if pid in rows}
        members.update(children)


class PauseResult(str, Enum):
    CONFIRMED = 'confirmed'
    DEADLINE = 'deadline'
    THREADS_RUNNING = 'threads-running'
    IDENTITY_CHANGED = 'identity-changed'
    OS_ERROR = 'os-error'
    NOT_SERVICE = 'not-service'


@dataclass(frozen=True)
class PauseOutcome:
    result: PauseResult
    unstopped: tuple[tuple[str, int], ...] = ()


def _count_unstopped(pid, deadline, counts):
    for task in _task_paths(pid, deadline):
        row = _proc_stat(task / 'stat')
        if row is not None and row[0] not in STOPPED_STATES:
            # Do not print arbitrary /proc content as a state token.
            state = row[0]
            counts[state.decode() if len(state) == 1 and state.isalpha() else 'unknown'] += 1


class PayloadPause:
    """Temporary pidfds for a retry; the command supervisor still owns teardown."""

    def __init__(self, child, rclone):
        self.root, self.rclone = child.pid, rclone
        self.handles = {}

    def _stop(self, pid, started, deadline):
        _check_pause_deadline(deadline)
        if pid in self.handles:
            original, _ = self.handles[pid]
            if original is not None and started != original:
                raise ProcessLookupError('offsite payload identity changed')
            return
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            return
        try:
            # The Popen child has not been reaped; no lookup precedes its SIGSTOP.
            if started is None or ((row := _proc_stat(PROC / str(pid) / 'stat')) and row[19] == started):
                _check_pause_deadline(deadline)
                # Retain the pidfd before signalling so an interrupt cannot lose a stopped member.
                self.handles[pid] = (started, fd)
                signal_quietly(signal.pidfd_send_signal, fd, signal.SIGSTOP)
        finally:
            if self.handles.get(pid) != (started, fd):
                os.close(fd)

    def _stop_children(self, allowed, deadline):
        pending = [self.root]
        seen = {self.root}
        while pending:
            allowed()
            _check_pause_deadline(deadline)
            parent = pending.pop()
            children = _task_children(parent, deadline)
            if children is None:
                return False  # Fall back to process ancestry and exact server identity.
            for pid in children - seen:
                _check_pause_deadline(deadline)
                row = _proc_stat(PROC / str(pid) / 'stat')
                if row is not None and int(row[1]) == parent:
                    self._stop(pid, row[19], deadline)
                    if pid in self.handles:
                        seen.add(pid)
                        pending.append(pid)
        return True

    def pause(self, allowed):
        # A killed supervisor cannot CONT its children; require the service's cgroup backstop.
        counts = Counter()
        try:
            if not sys.platform.startswith('linux') or _service_cgroup() not in OFFSITE_SERVICE_CGROUPS:
                return PauseOutcome(PauseResult.NOT_SERVICE)
            if self._prove_pause(allowed, counts):
                return PauseOutcome(PauseResult.CONFIRMED)
        except ProcessLookupError:
            result = PauseResult.IDENTITY_CHANGED
        except TimeoutError:
            result = PauseResult.THREADS_RUNNING if counts else PauseResult.DEADLINE
        except OSError:
            result = PauseResult.OS_ERROR
        else:
            result = PauseResult.THREADS_RUNNING if counts else PauseResult.DEADLINE
        return PauseOutcome(result, tuple(sorted(counts.items())))

    def _prove_pause(self, allowed, counts):
        deadline = time.monotonic() + PAUSE_SECONDS
        allowed()
        self._stop(self.root, None, deadline)
        confirmed = None
        while time.monotonic() < deadline:
            allowed()
            used_children = self._stop_children(allowed, deadline)
            required = self.handles if used_children else (self.root,)
            counts.clear()
            for pid in required:
                _count_unstopped(pid, deadline, counts)
            if counts:
                confirmed = None
                time.sleep(0.01)
                continue
            members = _payload_members(self.root, self.rclone, deadline)
            for pid, started in members.items():
                self._stop(pid, started, deadline)
            for pid in members:
                _count_unstopped(pid, deadline, counts)
            stopped = not counts and members.keys() <= self.handles.keys()
            _check_pause_deadline(deadline)
            if stopped and members == confirmed:
                return True
            confirmed = members if stopped else None
            time.sleep(0.01)
        return False

    def _signal(self, sig):
        error = None
        for _, fd in self.handles.values():
            try:
                signal_quietly(signal.pidfd_send_signal, fd, sig)
            except OSError as exc:
                error = exc
        if error is not None:
            raise error

    def resume(self):
        self._signal(signal.SIGCONT)
        self._release()

    @property
    def has_stopped_members(self):
        return bool(self.handles)

    def close(self):
        try:
            if self.handles:
                self._signal(signal.SIGKILL)
                poller = select.poll()
                for _, fd in self.handles.values():
                    poller.register(fd, select.POLLIN)
                deadline = time.monotonic() + REAP_SECONDS
                pending = {fd for _, fd in self.handles.values()}
                while pending and time.monotonic() < deadline:
                    for fd, _ in poller.poll(max(1, int((deadline - time.monotonic()) * 1000))):
                        poller.unregister(fd)
                        pending.discard(fd)
                if pending:
                    raise RuntimeError('Offsite payload did not exit after SIGKILL')
        finally:
            self._release()

    def _release(self):
        while self.handles:
            _, (_, fd) = self.handles.popitem()
            os.close(fd)


def reap(rclone_path, *, listing=processes, kill=os.kill, clock=time.monotonic, sleep=time.sleep,
         grace=REAP_SECONDS):
    """TERM, then after grace KILL, every rclone server restic left running; returns the PIDs.

    restic starts rclone in its own process group, so stopping restic's group
    does not stop it; it normally exits when its stdio closes. The frozen path is
    unique to the run, including across the writer and reader lanes, so no other run's server matches.
    """
    found = lingering(listing(), rclone_path)
    for pid in found:
        signal_quietly(kill, pid, signal.SIGTERM)
    deadline = clock() + grace
    remaining = found
    while remaining and clock() < deadline:
        sleep(0.1)
        remaining = [pid for pid in lingering(listing(), rclone_path) if pid in found]
    for pid in remaining:
        signal_quietly(kill, pid, signal.SIGKILL)
    if found:
        print(f'offsite: stopped {len(found)} rclone server(s) left after restic exited', file=sys.stderr, flush=True)
    return found


def signal_quietly(kill, pid, number):
    try:
        kill(pid, number)
    except ProcessLookupError:
        pass  # It exited between the listing and the signal.
