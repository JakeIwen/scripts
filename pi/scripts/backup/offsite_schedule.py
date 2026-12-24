"""One advisory check or one admitted, frozen SMB attempt; never sleep between runs."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat
import sys
import time

import backup_locks
from backup_locks import LockBusy, LockClass, OFFSITE_READ, TIME_MACHINE, held
import backup_priority
import backup_settings
import cloud_backup_requests
from offsite_config import BORG_REPOSITORY_LOCK, BORG_SOURCE, JOB_KIND, REMOTE_CONFIG, SCHEMA
from offsite_config import RemoteControlGuard, Result, TransportKind
from offsite_control import SOURCE_PAUSE_CAUSE, STATE_ERRORS, ControlConflict, admit_backup, control_lock
from offsite_control import check_schedule_identity, load_intent, registered_schedule_control, source_context, source_states
from offsite_remote import ADMISSION_REFUSAL, RemoteRepository, transport_config
from offsite_repository import CommandTimedOut, Commands, Interrupted, durable_json
from offsite_run import Backup
import offsite_tm_state as staging
from protected_json import MISSING
from time_machine_store import atomic_json
from offsite_samba import PAUSE_MESSAGE, handle_state
from offsite_unlimited import ProbeReason
from offsite_schedule_state import SCHEDULE, TICK, WEEK, TM_DEADLINE_GAP, Reason, begin, due_sources, finish
from offsite_schedule_state import NETWORK_RETRY, latest_source, load_network, load_progress, load_schedule, private_record
from offsite_schedule_state import save_network, save_progress, valid_id, validate_schedule
from offsite_schedule_state import UPLOAD_STOP_MARGIN, UPLOAD_WINDOW, UPLOAD_WINDOW_LIMIT, UploadWindow
from offsite_schedule_state import load_upload_window, upload_window_remaining
import offsite_schedule_state as schedule_state

SYNCHRONIZED = Path('/run/systemd/timesync/synchronized')
NEXT_CHECK = Path('/run/vanpi-offsite/next-check')
NO_PROGRESS = 3600
# Internal classification only; saved ledgers still use Reason.PAUSE.
SOURCE_PAUSE = 'source-paused'
TM_DEADLINE = 18 * 3600
BORG_LEAD_HOURS = 2
# Leave room for command termination and the launcher below systemd's 90 s default.
ADVISORY_BUDGET = 60
# Scheduler only: do not use this to decide whether a stopped payload may resume.
NETWORK_WAIT = frozenset({
    ('uplink', 'timeout'), ('uplink', 'stale-evidence'), ('uplink', 'clientwan-disconnecting'),
    ('uplink', ProbeReason.METERED_UPLINK.value), ('uplink', ProbeReason.UPLINK_OFFLINE.value),
    ('uplink', 'clientwan-offline'), ('uplink', 'policy-rejected'), ('uplink', 'local-route-failed'),
    ('uplink', 'router-ssh-timeout'), ('uplink', 'router-ssh-failed'),
    ('metered', 'timeout'), ('metered', 'stale-evidence'), ('metered', 'incomplete-default-policy'),
    ('metered', 'uplink-offline'), ('metered', 'identity-unknown'), ('metered', 'policy-hold'),
    ('metered', 'incomplete-evidence'), ('metered', 'router-unreachable'),
    ('metered-status', 'timeout'), ('metered-status', 'changed'),
    ('tailscale-status', 'timeout'), ('tailscale-status', 'backend-not-running'),
    ('tailscale-status', 'peer-missing'), ('tailscale-status', 'peer-offline'),
    ('tailscale-status', 'self-offline'), ('tailscale-status', 'self-and-peer-offline'),
    ('tailscale-ping', 'timeout'),
    ('route', 'timeout'), ('route', 'wrong-device'),
    ('antenna', 'timeout'),
})


class AdvisoryLocks:
    """Probes inherit no locks and receive no backup admission metadata."""
    @staticmethod
    def fds(*, resources):
        return ()

    @staticmethod
    def child_environment(environment, *, resources):
        return {k: v for k, v in environment.items() if not k.startswith(('VANPI_BACKUP_', 'OFFSITE_ADMISSION'))}


def clock_synchronized():
    try:
        return stat.S_ISREG(SYNCHRONIZED.lstat().st_mode)
    except OSError:
        return False


def cloud_blocker():
    if not clock_synchronized():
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


def bind_manual(repo):
    schedule = load_schedule(repo.cfg)
    if schedule and schedule['enabled'] and schedule['label'] == repo.label:
        check_schedule_identity(repo.cfg, schedule)
        repo.require_unlimited(schedule)


def active_upload_window(cfg, schedule) -> UploadWindow | None:
    """The grant usable right now for this schedule; any doubt means no extra permission."""
    try:
        window = load_upload_window(cfg)
        if (window is None or not clock_synchronized() or not schedule['enabled']
                or (window.label, window.repo_id, window.enabled_at)
                != (schedule['label'], schedule['repo_id'], schedule['enabled_at'])
                or int(time.time()) < window.issued_at
                or upload_window_remaining(window) <= UPLOAD_STOP_MARGIN):
            return None
        return window
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
        return None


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


def choose_source(commands, candidates, tm_mode=staging.Mode.DIRECT):
    for name in candidates:
        source = commands.cfg.sources()[name]
        if name == BORG_SOURCE and borg_window():
            continue
        try:
            if name == TIME_MACHINE and tm_mode != staging.Mode.DIRECT:
                with held(LockClass.DISK, staging.STAGE_LABEL, exclusive=False):
                    if tm_mode == staging.Mode.RESUME:
                        return name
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
    if cause == SOURCE_PAUSE_CAUSE:
        return SOURCE_PAUSE
    if cause.startswith('Remote offsite'):
        return Reason.PAUSE
    return Reason.INTERRUPTED


def network_wait(detail):
    return detail.startswith('[') and detail.endswith(']') and tuple(detail[1:-1].split(':')[1:]) in NETWORK_WAIT


def stamp_next_check(epoch=None):
    try:
        if epoch is None:
            NEXT_CHECK.unlink(missing_ok=True)
        else:
            atomic_json(NEXT_CHECK, epoch)
    except OSError:
        print('offsite: next-check-write-failed', file=sys.stderr, flush=True)


def skip(reason, advisory, managed, *, next_at=0):
    now = int(time.time())
    if reason in (Reason.IGNITION, SOURCE_PAUSE) or network_wait(reason):
        delay = NETWORK_RETRY
        when = 'about a minute'
    elif now < next_at < now + TICK:
        delay = next_at - now
        when = f'the first tick at or after epoch {next_at}'
    else:
        delay = TICK
        when = f'about {TICK // 60} minutes'
    if managed:
        stamp_next_check(now + delay)
    print(f'offsite: scheduled skip ({reason}); next full check: {when}', flush=True)
    return os.EX_TEMPFAIL if advisory else 0


def eligible_source(commands, candidates, schedule, progress, *, managed=False):
    mode = staging.Mode.DIRECT
    if TIME_MACHINE in candidates:
        try:
            mode = staging.mode(commands.cfg, schedule, progress)
        except STATE_ERRORS:
            # Never bypass a broken checkpoint, nor block unrelated due sources behind it.
            candidates = [name for name in candidates if name != TIME_MACHINE]
            if not candidates:
                if managed:
                    stamp_next_check(int(time.time()) + TICK)
                raise
            print('offsite: Time Machine checkpoint unavailable; considering other sources', file=sys.stderr)
        # A failed stage may need operator attention. Give a due peer one turn
        # after a fault/crash rather than retry the same broken store forever.
        if (mode != staging.Mode.DIRECT and latest_source(progress) == TIME_MACHINE
                and progress['last_reason'] in (Reason.STARTED, Reason.FAILED, Reason.STALLED)):
            candidates = sorted(candidates, key=lambda name: name == TIME_MACHINE)
    return choose_source(commands, candidates, mode)


def tick(cfg, locks=None, *, managed=False, policy=None):
    """The advisory owns no resources across probes; only the frozen worker writes the ledger."""
    if os.geteuid() != cfg.owner:
        raise RuntimeError('Run offsite scheduling as root')
    advisory = locks is None
    if managed and not advisory:
        raise ValueError('Managed condition must not own the worker locks')
    if not advisory and policy is None:
        raise ValueError('Scheduled worker requires an operation lock policy')
    commands = Commands(cfg, AdvisoryLocks() if advisory else locks, budget=ADVISORY_BUDGET if advisory else None)
    with commands.signals():
        try:
            schedule = load_schedule(cfg)
            if not schedule or not schedule['enabled']:
                return skip('not enabled', advisory, managed)
            commands.allowed()
            control = registered_schedule_control(cfg, schedule)
            if control['paused']:
                return skip('paused; explicit resume required', advisory, managed)
            commands.remote_control = RemoteControlGuard(control['label'], control['revision'])
            progress = load_progress(cfg, schedule)
            intent = load_intent(cfg, schedule)
            assert intent is not None
            network = load_network(cfg)
            candidates = due_sources(progress, int(time.time()), network, intent=intent['sources'])
            if not candidates:
                return skip('not due or in backoff', advisory, managed, next_at=progress['next_at'])
            blocker = cloud_blocker()
            if blocker:
                return skip(blocker, advisory, managed)
            if advisory:
                with held(LockClass.JOB, JOB_KIND), held(LockClass.CLOUD, backup_locks.CLOUD_SLOT):
                    pass
            else:
                locks.hold_policy_locks(policy)
            name = eligible_source(commands, candidates, schedule, progress, managed=managed)
            if name is None:
                return skip('source busy, Time Machine image open or local Borg window', advisory, managed)
            repo = RemoteRepository(cfg, commands, schedule['label'])
            repo.require_unlimited(schedule, upload_window=lambda: active_upload_window(cfg, schedule))
            commands.allowed()
            if advisory:
                repo.network_guard()
                commands.allowed()
                if managed:
                    stamp_next_check()
                return 0
            blocker = cloud_blocker()
            if blocker:
                return skip(blocker, advisory, managed)
            admit_backup(repo, [name], expected=control, expected_source_revision=intent['revision'])
        except (LockBusy, ControlConflict):
            return skip('lock busy or control changed', advisory, managed)
        except CommandTimedOut:
            if not advisory:
                raise
            return skip('advisory:timeout', advisory, managed)
        except Interrupted as exc:
            return skip(interruption_detail(str(exc)), advisory, managed)
        # Never turn a post-admission exception (e.g. a failed durable write) into a skip.
        return run_attempt(repo, name, schedule, progress, network)


class Attempt:
    def __init__(self, name, schedule, progress, *, cfg=None):
        self.cfg = cfg
        self.name, self.schedule, self.progress = name, schedule, progress
        self.prior_failures = progress['failures']
        self.previous_attempt = progress['sources'][name]['attempt']
        self.started = self.advanced = time.monotonic()
        self.maxima = {'bytes_done': 0, 'files_done': 0}
        self.reason = None
        self.staged = False
        self.copy_bytes = 0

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
        # A crash before sealing should not take the Mac offline repeatedly or block a week.
        floor = TM_DEADLINE_GAP if self.staged else WEEK
        self.progress['sources'][TIME_MACHINE]['retry_at'] = int(time.time()) + floor
        save_progress(commands.cfg, self.schedule, self.progress)
        commands.allowed()

    def sealed(self):
        self.progress['sources'][TIME_MACHINE]['retry_at'] = 0
        save_progress(self.cfg, self.schedule, self.progress)
        self.advanced = time.monotonic()

    def copy_progress(self, n):
        if type(n) is not int or not 0 <= n < 2**63:
            raise ValueError('Invalid copy activity counter')
        if n > self.copy_bytes:
            self.copy_bytes = n
            self.advanced = time.monotonic()

    def outcome(self, backup, rc):
        result = backup.state['result']
        if result == Result.INTERRUPTED:
            reason = self.reason or self.interrupted_outcome(backup.state.get('cause', ''))
        else:
            reason = Reason.OK if rc == 0 and result == Result.OK else Reason.FAILED
        # A failed deferred disk release needs fault backoff, not a quick retry.
        if reason in (Reason.NETWORK, Reason.IGNITION, SOURCE_PAUSE) and backup.state.get('cleanup_errors'):
            return Reason.FAILED
        return reason

    @staticmethod
    def interrupted_outcome(cause):
        detail = interruption_detail(cause)
        if isinstance(detail, Reason) or detail == SOURCE_PAUSE:
            return detail
        print(f'offsite: scheduled admission refused {detail}', flush=True)
        return Reason.NETWORK if network_wait(detail) else Reason.FAILED


def run_attempt(repo, name, schedule, progress, network):
    attempt = Attempt(name, schedule, progress, cfg=repo.cfg)
    if name == TIME_MACHINE:
        attempt.staged = staging.mode(repo.cfg, schedule, progress) != staging.Mode.DIRECT
    repo.commands.schedule_guard = attempt
    if progress['last_reason'] != Reason.NETWORK or (network is not None and latest_source(progress) != name):
        network = None
    begin(progress, name, int(time.time()))
    save_progress(repo.cfg, schedule, progress)
    backup = Backup(repo, [name])
    rc = backup.run()
    reason = attempt.outcome(backup, rc)
    row = backup.state['sources'][name]
    if reason == Reason.OK and row['result'] != Result.OK:
        raise RuntimeError('Missing completed source')
    finish(progress, name, int(time.time()), Reason.PAUSE if reason == SOURCE_PAUSE else reason, row.get('receipt'),
           prior_failures=attempt.prior_failures, made_progress=bool(attempt.copy_bytes or any(attempt.maxima.values())),
           source_paused=reason == SOURCE_PAUSE)
    if attempt.staged and reason == Reason.OK:
        staging.credit_capture(repo.cfg, schedule, progress, row, int(time.time()))
    save_progress(repo.cfg, schedule, progress)
    save_network(repo.cfg, progress, name, attempt.previous_attempt, network)
    print(f"offsite: scheduled {name}: {progress['last_reason']}; next eligible tick at or after "
          f"epoch {progress['next_at']} subject to source and admission checks", flush=True)
    if reason == Reason.OK:
        backup.notify()
    return 0


@contextmanager
def operator_lock(cfg):
    if os.geteuid() != cfg.owner:
        raise RuntimeError('Run offsite scheduling as root')
    with held(LockClass.JOB, JOB_KIND), held(LockClass.JOB, OFFSITE_READ):
        yield load_schedule(cfg)


def enable(cfg, *, label, repo_id, ssid, receipt, source_sha256, restored_sha256):
    """Operator supplies rollback SSID, registration ID and both file digests, never argv."""
    with operator_lock(cfg) as existing, control_lock(cfg):
        now = int(time.time())
        schedule = validate_schedule({'schema': SCHEMA, 'label': label, 'repo_id': repo_id, 'ssid': ssid,
                                      'enabled_at': existing['enabled_at'] if existing else now, 'enabled': True}, now)
        if existing and schedule != {**existing, 'enabled': True}:
            raise ValueError('An existing offsite schedule cannot be retargeted')
        registered_schedule_control(cfg, schedule)
        load_intent(cfg, schedule)
        if not clock_synchronized():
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


def enable_tm_stage(cfg):
    """Opt in once, without touching a running worker, the schedule or its ledger."""
    if os.geteuid() != cfg.owner:
        raise RuntimeError('Run offsite scheduling as root')
    # This flag can only turn on. A direct worker already past mode selection
    # finishes normally. Only a job-locked reset can turn the flag back off.
    with control_lock(cfg):
        schedule = load_schedule(cfg)
        if not schedule or not schedule['enabled'] or not clock_synchronized():
            raise ValueError('Time Machine staging needs an enabled schedule and synchronized clock')
        registered_schedule_control(cfg, schedule)
        load_intent(cfg, schedule)
        if transport_config(cfg.state / REMOTE_CONFIG).get('kind') != TransportKind.SMB:
            raise ValueError('Only a registered SMB target can stage Time Machine')
        mode = staging.mode(cfg, schedule, load_progress(cfg, schedule))
        previous = staging.load_stage(cfg)
        if mode != staging.Mode.DIRECT or staging.capacity_warning(cfg, schedule) or (previous and (
                previous.phase != staging.StagePhase.DISABLED or previous.label != schedule['label']
                or previous.repo_id != schedule['repo_id'])):
            raise ValueError('Time Machine staging already configured or retained for another target')
        durable_json(cfg.state / staging.ENABLED, staging.binding(schedule))


def disable(cfg):
    with operator_lock(cfg) as schedule, control_lock(cfg):
        if schedule and schedule['enabled']:
            now = int(time.time())
            try:
                states = source_states(source_context(cfg, schedule), now)
            except STATE_ERRORS:
                # Broken intent must not strand the operator, nor be erased by disabling.
                states = {}
            if any(row['paused_until'] is not None or row['queued'] for row in states.values()):
                raise ControlConflict('Clear scheduled source holds and requests before disabling offsite scheduling')
            durable_json(cfg.state / SCHEDULE, {**schedule, 'enabled': False})


def grant_upload_window(cfg, *, until: int) -> UploadWindow:
    """Let scheduled uploads use verified Starlink until this epoch; revoke any live grant first."""
    if os.geteuid() != cfg.owner:
        raise RuntimeError('Run offsite scheduling as root')
    with control_lock(cfg):
        schedule = load_schedule(cfg)
        if not schedule or not schedule['enabled'] or not clock_synchronized():
            raise ValueError('An upload window needs an enabled schedule and synchronized clock')
        registered_schedule_control(cfg, schedule)
        now = int(time.time())
        if type(until) is not int or not now + UPLOAD_STOP_MARGIN < until <= now + UPLOAD_WINDOW_LIMIT:
            raise ValueError('Upload window expiry must be an epoch within the next 24 hours, '
                             'beyond the stop margin')
        previous = load_upload_window(cfg)
        if previous is not None and upload_window_remaining(previous):
            raise ControlConflict('An upload window is still live; revoke it first')
        window = UploadWindow(SCHEMA, schedule['label'], schedule['repo_id'], schedule['enabled_at'],
                              now, until, schedule_state.boot_id(), schedule_state.boottime())
        durable_json(cfg.state / UPLOAD_WINDOW, window._asdict())
        return window


def revoke_upload_window(cfg):
    """Needs neither a schedule nor a good clock; malformed content is replaced, unsafe files refuse."""
    if os.geteuid() != cfg.owner:
        raise RuntimeError('Run offsite scheduling as root')
    with control_lock(cfg):
        if private_record(cfg, UPLOAD_WINDOW, allow_malformed=True) is not MISSING:
            durable_json(cfg.state / UPLOAD_WINDOW, None)


def reset_tm_deadlines(cfg):
    """Clear the suspension without changing the retry floor or other retry evidence."""
    with operator_lock(cfg) as schedule:
        if not schedule:
            raise ValueError('No offsite schedule exists')
        progress = load_progress(cfg, schedule)
        progress['sources'][TIME_MACHINE]['tm_deadlines'] = 0
        save_progress(cfg, schedule, progress)
