"""Admission and lock ownership for one offsite command (CONCURRENCY.md, OFFSITE.md "Locks").

offsite_backup.sh takes the operation's job lock (or, for prepare-disk, the
exclusive legacy lock) and execs the worker. This module proves that inherited hold, then takes
the run's own resource locks on existing registry inodes, non-blocking except
the bounded Borg repository wait. Release is by close, never unlock: an
orphaned child keeps its inherited hold, so the emergency drain still finds it.
"""
from dataclasses import dataclass
import os
from pathlib import Path
import time

import backup_admission
import backup_locks as locks
from backup_locks import LockClass
from offsite_config import EXCLUDED_LOCAL_JOBS, HOLD_CLOUD_SLOT, JOB_KIND, MANIFEST
from offsite_snapshot import validate_run_root

# OFFSITE_ADMISSION values; offsite_mounts.sh validates the same two modes.
JOB = 'job'
PREPARE = 'prepare'
POLL_SECONDS = 1
BUSY_CAUSES = {
    LockClass.DISK: '{name} is being unmounted, drained or prepared (its disk lock is held exclusively); retry later',
    LockClass.CLOUD: 'The cloud {name} slot is busy; retry after the current job finishes',
    LockClass.JOB: 'The {name} backup job is running; retry after it finishes',
}
SLOT_METADATA = {
    locks.CLOUD_SLOT: 'VANPI_BACKUP_CLOUD_SLOT_FD',
    locks.DOWNLOAD_SLOT: 'VANPI_BACKUP_CLOUD_DOWNLOAD_FD',
}


@dataclass(frozen=True)
class OperationPolicy:
    kind: str | None
    slots: tuple[str, ...] = ()
    exclude_reader: bool = False
    exclude_local_jobs: bool = True


# The parsed command and remote flag select identity and whole-run holds.
# The fallback local-job exclusion is independent of the direction locks.
_LOCAL_EXCLUSIVE = OperationPolicy(JOB_KIND, (locks.CLOUD_SLOT,) if HOLD_CLOUD_SLOT else (), exclude_reader=True)
_UPLOAD = OperationPolicy(JOB_KIND, (locks.CLOUD_SLOT,))
_READER = OperationPolicy(locks.OFFSITE_READ, (locks.DOWNLOAD_SLOT,))
OPERATIONS = {
    ('prepare-disk', False): OperationPolicy(None, exclude_local_jobs=False),
    ('tm-stage-reset', False): OperationPolicy(JOB_KIND, exclude_reader=True),
    ('backup', False): _LOCAL_EXCLUSIVE,
    ('backup', True): _UPLOAD,
    ('resume-run', True): _UPLOAD,
    ('scheduled', True): _UPLOAD,
    ('check', False): _LOCAL_EXCLUSIVE,
    ('check', True): OperationPolicy(JOB_KIND, (locks.DOWNLOAD_SLOT,), exclude_reader=True),
    ('init-remote', False): _LOCAL_EXCLUSIVE,
    ('configure-smb-run', False): OperationPolicy(JOB_KIND, exclude_reader=True, exclude_local_jobs=False),
    ('receipts', False): _READER,
    ('restore-test', False): _READER,
}


def operation_policy(command, remote):
    try:
        return OPERATIONS[command, remote]
    except KeyError:
        raise RuntimeError('offsite operation has no worker lock policy') from None


class OffsiteLocks:
    """The admitted descriptor plus every resource lock the run took, in order."""

    def __init__(self, mode, admitted, *, kind: str | None = JOB_KIND):
        self.mode, self.admitted, self.kind = mode, admitted, kind
        self.resources = {}

    def take(self, lock_class, name, *, exclusive, wait=None, allowed=None):
        """Lock an existing registry inode; LockBusy once `wait` seconds pass (None: at once)."""
        if self.mode != JOB:
            raise RuntimeError('prepare-disk runs under the exclusive legacy lock and takes no resource locks')
        key = (LockClass(lock_class), name)
        if key in self.resources:
            raise RuntimeError(f'offsite run already holds {key[0].value}-{name}')
        path = locks.lock_path(*key)
        fd = locks.open_lock(path)
        try:
            deadline = None if wait is None else time.monotonic() + wait
            while True:
                try:
                    locks.try_flock(fd, exclusive)
                    break
                except locks.LockBusy:
                    if deadline is None or time.monotonic() >= deadline:
                        cause = BUSY_CAUSES.get(key[0], '{path} is busy')
                        raise locks.LockBusy(cause.format(name=name, path=path.name)) from None
                # try_flock's own timed wait cannot see TERM or ignition; this one must.
                if allowed:
                    allowed()
                time.sleep(min(POLL_SECONDS, max(0.0, deadline - time.monotonic())))
            if allowed:
                allowed()
            info = os.fstat(fd)
        except BaseException:
            os.close(fd)
            raise
        self.resources[key] = backup_admission.HeldDescriptor(fd, path, info.st_dev, info.st_ino)
        return fd

    def close(self, lock_class, name):
        held = self.resources.pop((LockClass(lock_class), name), None)
        if held is not None:
            os.close(held.fd)

    def close_resources(self):
        for lock_class, name in reversed(list(self.resources)):
            self.close(lock_class, name)

    def hold_policy_locks(self, policy):
        """Take the whole set or close partial acquisitions before returning busy."""
        if policy.kind != self.kind:
            raise RuntimeError('offsite worker policy has the wrong job kind')
        claims = [(LockClass.CLOUD, slot) for slot in policy.slots]
        if policy.exclude_reader:
            # Do not publish a PID on this secondary exclusion: the writer
            # belongs to the main lane, and is not a reader to drain separately.
            claims.append((LockClass.JOB, locks.OFFSITE_READ))
        if policy.exclude_local_jobs:
            claims.extend((LockClass.JOB, kind) for kind in EXCLUDED_LOCAL_JOBS)
        acquired = []
        try:
            for key in claims:
                self.take(*key, exclusive=True)
                acquired.append(key)
        except BaseException:
            for key in reversed(acquired):
                self.close(*key)
            raise

    def fds(self, resources=True):
        """Descriptors a child inherits; resources=False: only the admitted one."""
        held = (self.admitted, *(self.resources.values() if resources else ()))
        for record in held:
            record.check_identity()
        return tuple(sorted(record.fd for record in held))

    def child_environment(self, environment, resources=True):
        """Admission metadata a child (offsite_mounts.sh above all) validates."""
        environment = {key: value for key, value in environment.items() if key not in (
            'VANPI_BACKUP_JOB_KIND', 'VANPI_BACKUP_JOB_LOCK_FD', 'VANPI_BACKUP_DISK_LOCK_FDS', *SLOT_METADATA.values())}
        environment['OFFSITE_ADMISSION'] = self.mode
        if self.mode == JOB:
            held = self.resources if resources else {}
            environment['VANPI_BACKUP_JOB_KIND'] = self.kind
            environment['VANPI_BACKUP_JOB_LOCK_FD'] = str(self.admitted.fd)
            environment['VANPI_BACKUP_DISK_LOCK_FDS'] = ','.join(
                f'{name}={record.fd}' for (lock_class, name), record in held.items()
                if lock_class == LockClass.DISK)
            for slot, variable in SLOT_METADATA.items():
                record = held.get((LockClass.CLOUD, slot))
                if record is not None:
                    environment[variable] = str(record.fd)
        return environment


def admit(cfg, policy):
    """Prove the launcher selected the job descriptor and snapshot for this operation."""
    if os.geteuid() != cfg.owner:
        raise RuntimeError('Run offsite_backup.sh as root')
    kind = policy.kind
    if kind is None:
        if cfg.code_root is not None:
            raise RuntimeError('prepare-disk cannot run from a code snapshot')
        return OffsiteLocks(PREPARE, backup_admission.validated_descriptor(
            cfg.lock_fd, locks.legacy_lock(), exclusive=True), kind=None)
    environment = dict(os.environ)
    if backup_admission.required_value(environment, 'VANPI_BACKUP_JOB_KIND') != kind:
        raise RuntimeError('offsite worker admission has the wrong job kind')
    if not Path(backup_admission.required_value(environment, 'VANPI_BACKUP_LOCK_DIR')).is_absolute():
        raise RuntimeError('offsite worker admission requires an absolute registry path')
    locks.validate_registry()
    check_code_root(cfg, kind)
    fd = backup_admission.descriptor_number(backup_admission.required_value(environment, 'VANPI_BACKUP_JOB_LOCK_FD'))
    path = locks.lock_path(LockClass.JOB, kind)
    declared = environment.get('VANPI_BACKUP_JOB_LOCK_PATH')
    if declared is not None and Path(declared) != path:
        raise RuntimeError('offsite worker admission names a different job lock')
    job = backup_admission.validated_descriptor(fd, path, exclusive=True)
    # A leaked legacy descriptor would block the deploy fence for the whole run,
    # and a stray disk descriptor would make the run a holder of that disk.
    stray = [other for other in locks.inherited_lock_fds() if other != fd]
    if stray:
        raise RuntimeError(f'offsite worker inherited other backup lock descriptors {stray}; refusing')
    return OffsiteLocks(JOB, job, kind=kind)


def check_code_root(cfg, kind):
    if cfg.code_root is None:
        raise RuntimeError('offsite run must execute from its code snapshot (OFFSITE_CODE_ROOT)')
    try:
        root = validate_run_root(cfg.state, cfg.code_root, kind=kind)
    except (OSError, RuntimeError):
        raise RuntimeError('offsite code snapshot does not match the admitted lane') from None
    if not (root / MANIFEST).is_file():
        raise RuntimeError('offsite code snapshot has no manifest')
    if not Path(__file__).resolve().is_relative_to(root):
        raise RuntimeError('offsite worker is not running from its code snapshot')
