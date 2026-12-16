"""Runtime pieces of the shared-folder (SMB) transport: restic's rclone backend.

Validation of the remote.json record lives in offsite_config.validate_transport,
which the NAS receiver also installs; nothing here validates it again. restic
starts `<rclone> serve restic --stdio ...` itself and passes it its environment,
so the SMB credentials travel only in RCLONE_SMB_* variables, the password in
rclone's obscured form, and never in argv or a config file.
"""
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


def restic_options(rclone_path):
    return ['-o', 'rclone.program=' + checked_program(rclone_path), '-o', 'rclone.args=' + ' '.join(SERVE_ARGS)]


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
PAUSE_SECONDS = 2
STOPPED_STATES = frozenset('TtZX')


def _proc_stat(path):
    try:
        return path.read_bytes().rsplit(b')', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return None


def _payload_members(root, rclone):
    # Children can leave restic's process group. Keep its full session and the
    # ancestry of any frozen rclone server (the same anchor as the orphan reaper).
    members = {root, *(lingering(processes(), rclone) if rclone is not None else ())}
    rows = {}
    for pid in process_ids(PROC):
        row = _proc_stat(PROC / str(pid) / 'stat')
        if row is not None:
            rows[pid] = row
            if int(row[3]) == root:
                members.add(pid)
    while True:
        children = {pid for pid, row in rows.items() if int(row[1]) in members} - members
        if not children:
            return {pid: rows[pid][19] for pid in members if pid in rows}
        members.update(children)


def _threads_stopped(pid):
    tasks = PROC / str(pid) / 'task'
    try:
        ids = process_ids(tasks)
    except (FileNotFoundError, ProcessLookupError):
        return True
    return all((row := _proc_stat(tasks / str(tid) / 'stat')) is None
               or row[0].decode() in STOPPED_STATES for tid in ids)


class PayloadPause:
    """Temporary pidfds for a retry; the command supervisor still owns teardown."""

    def __init__(self, root, rclone):
        self.root, self.rclone = root, rclone
        self.handles = {}

    def _stop(self, pid, started):
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            return
        try:
            stat = _proc_stat(PROC / str(pid) / 'stat')
            if stat is not None and stat[19] == started:
                self.handles[pid] = (started, fd)
                signal_quietly(signal.pidfd_send_signal, fd, signal.SIGSTOP)
        finally:
            if self.handles.get(pid) != (started, fd):
                os.close(fd)

    def pause(self, allowed):
        if not sys.platform.startswith('linux'):
            return False  # No verified tree-stop implementation on other hosts.
        deadline = time.monotonic() + PAUSE_SECONDS
        confirmed = None
        while time.monotonic() < deadline:
            allowed()
            members = _payload_members(self.root, self.rclone)
            for pid, started in members.items():
                if pid in self.handles and self.handles[pid][0] != started:
                    return False
                if pid not in self.handles:
                    self._stop(pid, started)
            if time.monotonic() >= deadline:
                break
            stopped = all(pid in self.handles and _threads_stopped(pid) for pid in members)
            if members == confirmed and stopped:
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

    def terminate(self):
        try:
            self._signal(signal.SIGTERM)
        finally:
            self._signal(signal.SIGCONT)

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
    unique to the run (job-offsite is a singleton), so no other run's server matches.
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
