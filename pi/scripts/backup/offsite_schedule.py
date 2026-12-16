"""One advisory check or one admitted, frozen SMB attempt; never sleep between runs."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import time

import backup_locks
from backup_locks import LockBusy, LockClass, TIME_MACHINE, held
import backup_priority
import backup_settings
import cloud_backup_requests
from offsite_config import BORG_REPOSITORY_LOCK, BORG_SOURCE, JOB_KIND, REMOTE_CONFIG, SCHEMA
from offsite_config import RemoteControlGuard, Result, TransportKind
from offsite_control import ControlConflict, admit_backup, read_control
from offsite_remote import ADMISSION_REFUSAL, RemoteRepository, transport_config
from offsite_repository import CommandTimedOut, Commands, Interrupted, durable_json, records
from offsite_run import Backup
from offsite_samba import PAUSE_MESSAGE, handle_state
from offsite_schedule_state import SCHEDULE, TICK, WEEK, Reason, begin, due_sources, finish
from offsite_schedule_state import load_progress, load_schedule, private_record, save_progress, valid_id, validate_schedule

SYNCHRONIZED = Path('/run/systemd/timesync/synchronized')
NO_PROGRESS = 3600
TM_DEADLINE = 18 * 3600
BORG_LEAD_HOURS = 2
# Leave room for command termination and the launcher below systemd's 90 s default.
ADVISORY_BUDGET = 60


class AdvisoryLocks:
    """Probes inherit no locks and receive no backup admission metadata."""
    @staticmethod
    def fds(*, resources):
        return ()

    @staticmethod
    def child_environment(environment, *, resources):
        return {k: v for k, v in environment.items() if not k.startswith(('VANPI_BACKUP_', 'OFFSITE_ADMISSION'))}


def cloud_blocker():
    if SYNCHRONIZED.is_symlink() or not SYNCHRONIZED.is_file():
        return Reason.CLOCK
    if (backup_priority.policy() != backup_priority.PriorityMode.NORMAL or
            any(cloud_backup_requests.pending(job.directory) for job in backup_priority.JOBS.values())):
        return Reason.PRIORITY
    return None


def borg_window():
    values = backup_settings.effective()
    start, end = values['disk.start'], values['disk.end']
    # Include the lead time even when it wraps midnight or spans the whole remaining gap.
    return (time.localtime().tm_hour - start + BORG_LEAD_HOURS) % 24 < (end - start) % 24 + BORG_LEAD_HOURS


def check_identity(cfg, schedule):
    marker = records(cfg)['repos'].get(schedule['label'])
    if marker is None or marker['repo_id'] != schedule['repo_id']:
        raise ValueError('Offsite schedule registration changed')


def bind_manual(repo):
    schedule = load_schedule(repo.cfg)
    if schedule and schedule['enabled'] and schedule['label'] == repo.label:
        check_identity(repo.cfg, schedule)
        repo.require_unlimited(schedule)


def check_control(cfg, schedule):
    check_identity(cfg, schedule)
    control = read_control(cfg, schedule['label'])
    if not control or control['repo_id'] != schedule['repo_id']:
        raise ValueError('Missing or mismatched scheduled remote control')
    return control


def handles_busy(commands, source):
    # A foreign drain is never ours to clear, or a reason to consume the weekly reservation.
    try:
        commands.cfg.drain.lstat()
    except FileNotFoundError:
        pass
    else:
        return True
    try:
        handle_state(commands, source)
    except RuntimeError as exc:
        if str(exc) == PAUSE_MESSAGE:
            return True
        raise
    return False


def choose_source(commands, candidates):
    for name in candidates:
        source = commands.cfg.sources()[name]
        if name == BORG_SOURCE and borg_window():
            continue
        try:
            with held(LockClass.DISK, source.label, exclusive=False):
                if name == BORG_SOURCE:
                    with held(LockClass.DATA, BORG_REPOSITORY_LOCK):
                        pass
        except LockBusy:
            continue
        if name == TIME_MACHINE and handles_busy(commands, source.paths[0]):
            continue
        return name
    return None


def interruption_detail(cause):
    # Only the remote guard emits a bracketed phase/stage/reason; never relay probe output.
    detail = cause.removeprefix(ADMISSION_REFUSAL + ' ')
    if detail != cause and re.fullmatch(r'\[(before|after)-identity-verification:[a-z-]{1,32}:[a-z-]{1,60}\]', detail):
        return detail
    if cause.startswith('Ignition'):
        return Reason.IGNITION
    if cause.startswith('Stopped by'):
        return Reason.SIGNAL
    if cause.startswith('Remote offsite'):
        return Reason.PAUSE
    return Reason.INTERRUPTED


def skip(reason, advisory):
    print(f'offsite: scheduled skip ({reason}); reconsider at next {TICK // 60}-minute tick', flush=True)
    return os.EX_TEMPFAIL if advisory else 0


def tick(cfg, locks=None):
    """The live advisory owns no resources across probes. Only the frozen path may write."""
    if os.geteuid() != cfg.owner:
        raise RuntimeError('Run offsite scheduling as root')
    advisory = locks is None
    commands = Commands(cfg, AdvisoryLocks() if advisory else locks, budget=ADVISORY_BUDGET if advisory else None)
    with commands.signals():
        try:
            schedule = load_schedule(cfg)
            if not schedule or not schedule['enabled']:
                return skip('not enabled', advisory)
            commands.allowed()
            control = check_control(cfg, schedule)
            if control['paused']:
                return skip('paused; explicit resume required', advisory)
            commands.remote_control = RemoteControlGuard(control['label'], control['revision'])
            progress = load_progress(cfg, schedule)
            candidates = due_sources(progress, int(time.time()))
            if not candidates:
                return skip('not due or in backoff', advisory)
            blocker = cloud_blocker()
            if blocker:
                return skip(blocker, advisory)
            if advisory:
                with held(LockClass.JOB, JOB_KIND), held(LockClass.CLOUD, backup_locks.CLOUD_SLOT):
                    pass
            else:
                locks.hold_policy_locks()
            name = choose_source(commands, candidates)
            if name is None:
                return skip('source busy, Time Machine image open or local Borg window', advisory)
            repo = RemoteRepository(cfg, commands, schedule['label'])
            repo.require_unlimited(schedule)
            commands.allowed()
            if advisory:
                repo.network_guard()
                commands.allowed()
                return 0
            blocker = cloud_blocker()
            if blocker:
                return skip(blocker, advisory)
            admit_backup(repo, [name], expected=control)
        except (LockBusy, ControlConflict):
            return skip('lock busy or control changed', advisory)
        except CommandTimedOut:
            if not advisory:
                raise
            return skip('advisory:timeout', advisory)
        except Interrupted as exc:
            return skip(interruption_detail(str(exc)), advisory)
        # Never turn a post-admission exception (e.g. a failed durable write) into a skip.
        return run_attempt(repo, name, schedule, progress)


class Attempt:
    def __init__(self, name, schedule, progress):
        self.name, self.schedule, self.progress = name, schedule, progress
        self.started = self.advanced = time.monotonic()
        self.maxima = {'bytes_done': 0, 'files_done': 0}
        self.reason = None

    def stop_cause(self):
        if self.reason is None:
            try:
                self.reason = cloud_blocker()
                if not self.reason and self.name == BORG_SOURCE and borg_window():
                    self.reason = Reason.WINDOW
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
                self.reason = Reason.POLICY
            now = time.monotonic()
            if not self.reason and self.name == TIME_MACHINE and now - self.started >= TM_DEADLINE:
                self.reason = Reason.DEADLINE
            if not self.reason and now - self.advanced >= NO_PROGRESS:
                self.reason = Reason.STALLED
        return f'Scheduled offsite stopped: {self.reason}' if self.reason else None

    def observe(self, event):
        for key, high in self.maxima.items():
            value = event.get(key, 0)
            if type(value) is not int or not 0 <= value < 2**64:
                raise ValueError('Invalid restic progress counter')
            if value > high:
                self.maxima[key] = value
                self.advanced = time.monotonic()

    def reserve_capture(self, commands, source):
        # Only after remote identity, locks and mount checks. The capture itself still
        # proves ownership and repeats the handle check under its no-replace gate.
        commands.allowed()
        busy = handles_busy(commands, source)
        commands.allowed()
        if busy:
            self.reason = Reason.HANDLES
            raise Interrupted('Time Machine image or drain in use')
        self.progress['sources'][TIME_MACHINE]['retry_at'] = int(time.time()) + WEEK
        save_progress(commands.cfg, self.schedule, self.progress)
        commands.allowed()

    def outcome(self, backup, rc):
        if rc == 0 and backup.state['result'] == Result.OK:
            return Reason.OK
        if backup.state['result'] != Result.INTERRUPTED:
            return Reason.FAILED
        if self.reason:
            return self.reason
        detail = interruption_detail(backup.state.get('cause', ''))
        if isinstance(detail, Reason):
            return detail
        print(f'offsite: scheduled admission refused {detail}', flush=True)
        return Reason.NETWORK


def run_attempt(repo, name, schedule, progress):
    attempt = Attempt(name, schedule, progress)
    repo.commands.schedule_guard = attempt
    begin(progress, name, int(time.time()))
    save_progress(repo.cfg, schedule, progress)
    backup = Backup(repo, [name])
    rc = backup.run()
    reason = attempt.outcome(backup, rc)
    row = backup.state['sources'][name]
    if reason == Reason.OK and row['result'] != Result.OK:
        raise RuntimeError('Missing completed source')
    finish(progress, name, int(time.time()), reason, row.get('receipt'))
    save_progress(repo.cfg, schedule, progress)
    print(f"offsite: scheduled {name}: {progress['last_reason']}; next eligible tick at or after "
          f"epoch {progress['next_at']} subject to source and admission checks", flush=True)
    if reason == Reason.OK:
        backup.notify()
    return 0


@contextmanager
def operator_lock(cfg):
    if os.geteuid() != cfg.owner:
        raise RuntimeError('Run offsite scheduling as root')
    with held(LockClass.JOB, JOB_KIND):
        yield load_schedule(cfg)


def enable(cfg, *, label, repo_id, ssid, receipt, source_sha256, restored_sha256):
    """Operator supplies the independently checked pin, ID and both file digests, never argv."""
    with operator_lock(cfg) as existing:
        now = int(time.time())
        schedule = validate_schedule({'schema': SCHEMA, 'label': label, 'repo_id': repo_id, 'ssid': ssid,
                                      'enabled_at': existing['enabled_at'] if existing else now, 'enabled': True}, now)
        if existing and schedule != {**existing, 'enabled': True}:
            raise ValueError('An existing offsite schedule cannot be retargeted')
        check_control(cfg, schedule)
        if SYNCHRONIZED.is_symlink() or not SYNCHRONIZED.is_file():
            raise ValueError('Offsite clock not synchronized')
        if transport_config(cfg.state / REMOTE_CONFIG).get('kind') != TransportKind.SMB:
            raise ValueError('Only a registered SMB target can be scheduled')
        if not valid_id(receipt) or not valid_id(source_sha256) or source_sha256 != restored_sha256:
            raise ValueError('Missing receipt or independent restore hash proof')
        for operation, details in [('restore-test', {'receipt': receipt}), ('check', {'subset': '0.1%'})]:
            proof = private_record(cfg, f'remote-{operation}.json')
            expected = {'schema': SCHEMA, 'operation': operation, 'repo_id': repo_id, 'label': label,
                        'result': 'ok', **details}
            if (not isinstance(proof, dict) or type(proof.get('schema')) is not int
                    or any(proof.get(k) != v for k, v in expected.items())
                    or type(proof.get('finished')) not in (int, float) or not 0 < proof['finished'] <= time.time()):
                raise ValueError('Missing successful remote sample or restore proof')
        load_progress(cfg, schedule)
        if existing != schedule:
            durable_json(cfg.state / SCHEDULE, schedule)


def disable(cfg):
    with operator_lock(cfg) as schedule:
        if schedule and schedule['enabled']:
            durable_json(cfg.state / SCHEDULE, {**schedule, 'enabled': False})


def reset_tm_deadlines(cfg):
    """Do not undo the weekly reservation or reset any global/source retry evidence."""
    with operator_lock(cfg) as schedule:
        if not schedule:
            raise ValueError('No offsite schedule exists')
        progress = load_progress(cfg, schedule)
        progress['sources'][TIME_MACHINE]['tm_deadlines'] = 0
        save_progress(cfg, schedule, progress)
