"""Manual remote-backup holds; cooperative cancellation never signals a saved PID."""
from contextlib import contextmanager
from enum import StrEnum
import fcntl
import os
import re
import secrets
import stat
import subprocess
import time
from typing import NamedTuple, TypedDict, cast

from offsite_config import LABEL_PATTERN, LIVE_ROOT, REMOTE_CONFIG, REPO_ID_PATTERN, SCHEMA
from offsite_config import RemoteControlGuard, RemoteControlRecord, TargetKind
from offsite_repository import durable_json, private_directory, records
from protected_json import MISSING, read_protected_json, validate_metadata
from offsite_schedule_state import INDEFINITE, MAX_INTENT_EPOCH, ORDER, SOURCE_INTENT, TM_LIMIT
from offsite_schedule_state import Progress, ScheduleIntent, SourceIntent, active_hold, load_progress, load_schedule
from offsite_schedule_state import private_record, queued, receipt_baseline, retry_floor, shape
from offsite_schedule_state import unrequested_source, valid_source_intent

CONTROL_PREFIX = 'remote-control-'
REVISION_PATTERN = r'[0-9a-f]{32}'
RESUME_UNIT = 'vanpi-offsite-resume'
EMPTY_SOURCE_REVISION = '0' * 32
PAUSE_MINUTES = (15, 30, 60, 240, 720, 1440, 10080)
SOURCE_PAUSE_CAUSE = 'Remote offsite source paused; target-wide hold unchanged'
STATE_ERRORS = (OSError, ValueError, RuntimeError, KeyError)


class SourceAction(StrEnum):
    PAUSE = 'pause'
    RESUME = 'resume'
    RUN_NOW = 'run-now'


class SourceContext(NamedTuple):
    control: RemoteControlRecord
    intent: ScheduleIntent
    progress: Progress


class SourceState(TypedDict):
    paused_until: int | str | None
    queued: bool
    not_before: int | None
    suspended: bool


class ControlConflict(RuntimeError):
    """The displayed intent is obsolete or another control is in progress."""


def validate_request(label, revision=None):
    if not isinstance(label, str) or not re.fullmatch(LABEL_PATTERN, label):
        raise ValueError('Invalid offsite label')
    if revision is not None and (not isinstance(revision, str) or not re.fullmatch(REVISION_PATTERN, revision)):
        raise ValueError('Invalid offsite control revision')


def control_path(cfg, label):
    validate_request(label)
    return cfg.state / (CONTROL_PREFIX + label + '.json')


def read_control(cfg, label) -> RemoteControlRecord | None:
    value = read_protected_json(control_path(cfg, label), 'Unsafe offsite control record')
    if value is MISSING:
        return None
    if (not isinstance(value, dict) or set(value) != {'schema', 'revision', 'paused', 'label', 'repo_id', 'sources'}
            or type(value['schema']) is not int or value['schema'] != SCHEMA
            or value['label'] != label or type(value['paused']) is not bool
            or not isinstance(value['repo_id'], str) or not re.fullmatch(REPO_ID_PATTERN, value['repo_id'])
            or not isinstance(value['sources'], list) or not value['sources']
            or any(not isinstance(name, str) or name not in cfg.sources() for name in value['sources'])
            or len(set(value['sources'])) != len(value['sources'])):
        raise ValueError('Invalid offsite control record')
    if value['revision'] is None:
        raise ValueError('Invalid offsite control revision')
    validate_request(label, value['revision'])
    return cast(RemoteControlRecord, value)


def check_schedule_identity(cfg, schedule):
    marker = records(cfg)['repos'].get(schedule['label'])
    if marker is None or marker['repo_id'] != schedule['repo_id']:
        raise ValueError('Offsite schedule registration changed')


def registered_schedule_control(cfg, schedule):
    check_schedule_identity(cfg, schedule)
    control = read_control(cfg, schedule['label'])
    if not control or control['repo_id'] != schedule['repo_id']:
        raise ValueError('Missing or mismatched scheduled remote control')
    return control


def load_intent(cfg, schedule=None) -> ScheduleIntent | None:
    row = private_record(cfg, SOURCE_INTENT, max_bytes=8192)
    if row is MISSING:
        if schedule is None:
            return None
        return {'schema': SCHEMA, 'repo_id': schedule['repo_id'], 'label': schedule['label'],
                'revision': EMPTY_SOURCE_REVISION,
                'sources': {name: unrequested_source() for name in ORDER}}
    if schedule is None:
        schedule = load_schedule(cfg)
        if schedule is None:
            raise ValueError('Offsite source intent has no matching schedule')
    if (not isinstance(row, dict) or not shape(row, ScheduleIntent)
            or type(row['schema']) is not int or row['schema'] != SCHEMA
            or row['repo_id'] != schedule['repo_id'] or row['label'] != schedule['label']
            or not isinstance(row['revision'], str) or not re.fullmatch(REVISION_PATTERN, row['revision'])
            or not isinstance(row['sources'], dict) or row['sources'].keys() != set(ORDER)
            or not all(valid_source_intent(source) for source in row['sources'].values())):
        raise ValueError('Invalid or mismatched offsite source intent')
    return cast(ScheduleIntent, row)


def source_context(cfg, schedule) -> SourceContext:
    control = registered_schedule_control(cfg, schedule)
    intent = load_intent(cfg, schedule)
    assert intent is not None  # A valid schedule supplies empty intent on first use.
    return SourceContext(control, intent, load_progress(cfg, schedule))


def source_states(context: SourceContext, now: int) -> dict[str, SourceState]:
    result: dict[str, SourceState] = {}
    for name, row in context.intent['sources'].items():
        source = context.progress['sources'][name]
        requested = queued(row, source)
        floor = retry_floor(context.progress, name, requested=requested)
        result[name] = {'paused_until': active_hold(row, now), 'queued': requested,
                        'not_before': floor if floor > now else None,
                        'suspended': source['tm_deadlines'] >= TM_LIMIT}
    return result


def source_status(cfg):
    try:
        schedule = load_schedule(cfg)
        if schedule is None or not schedule['enabled']:
            return None
        context = source_context(cfg, schedule)
        plan = context.control
        return {'label': plan['label'], 'control_revision': plan['revision'],
                'revision': context.intent['revision'], 'paused': plan['paused'], 'plan': plan['sources'],
                'sources': source_states(context, int(time.time()))}
    except STATE_ERRORS:
        return None


def check_source_holds(intent, label, repo_id, selected):
    if intent is not None and intent['label'] == label:
        if intent['repo_id'] != repo_id:
            raise ValueError('Offsite source intent repository identity changed')
        now = int(time.time())
        if any(active_hold(intent['sources'][name], now) is not None for name in selected):
            raise ControlConflict('Selected offsite source is held; resume its schedule first')


@contextmanager
def control_lock(cfg):
    private_directory(cfg.state, cfg.owner)
    path = cfg.state / 'remote-control.lock'
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        validate_metadata(info, 'Unsafe offsite control lock')
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('Unsafe offsite control lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ControlConflict('Another offsite control is in progress; refresh before retrying') from None
        yield
    finally:
        os.close(fd)


def checked_plan(cfg, label, revision):
    validate_request(label, revision)
    value = read_control(cfg, label)
    if value is None or value['revision'] != revision:
        raise ControlConflict('Offsite control changed; refresh before retrying')
    marker = records(cfg)['repos'].get(label)
    if marker is None or marker['repo_id'] != value['repo_id']:
        raise ControlConflict('The recorded remote repository identity changed')
    return value


def save_control(cfg, value, **changes):
    updated = {**value, **changes, 'revision': secrets.token_hex(16)}
    durable_json(control_path(cfg, updated['label']), updated)
    return updated


def admit_backup(repo, selected, *, expected=None, expected_source_revision=None):
    """Called with job-offsite held, before any source work, never for a local seed."""
    with control_lock(repo.cfg):
        previous = read_control(repo.cfg, repo.label)
        if expected is not None and previous != expected:
            raise ControlConflict('Remote offsite control changed during scheduled admission')
        if previous is not None and previous['paused']:
            raise ControlConflict('Remote offsite backup is paused; use explicit resume')
        marker = records(repo.cfg)['repos'].get(repo.label)
        if marker is None:
            raise ValueError('Remote target is not a registered seeded repository')
        if expected is not None and marker['repo_id'] != expected['repo_id']:
            raise ValueError('The scheduled repository identity changed')
        intent = load_intent(repo.cfg)
        if expected_source_revision is not None:
            current_revision = intent['revision'] if intent else EMPTY_SOURCE_REVISION
            if current_revision != expected_source_revision:
                raise ControlConflict('Offsite source intent changed during scheduled admission')
        check_source_holds(intent, repo.label, marker['repo_id'], selected)
        value = save_control(repo.cfg, {'schema': SCHEMA, 'label': repo.label,
                             'repo_id': marker['repo_id'], 'sources': selected, 'paused': False})
    repo.commands.remote_control = RemoteControlGuard(repo.label, value['revision'])


def stop_cause(cfg, guard: RemoteControlGuard):
    try:
        value = read_control(cfg, guard.label)
        if value is not None:
            if value['paused'] == guard.expected_paused and value['revision'] == guard.revision:
                return None
            if not value['paused'] and not guard.expected_paused and value['revision'] != guard.revision:
                return SOURCE_PAUSE_CAUSE
    except (OSError, ValueError, RuntimeError):
        return 'Remote offsite hold is unreadable; stopped safely; retry explicitly'
    return 'Remote offsite backup paused; resume explicitly to reread unfinished sources'


def check_resume_holds(cfg, plan):
    check_source_holds(load_intent(cfg), plan['label'], plan['repo_id'], plan['sources'])


def resume_backup(repo, revision):
    """Only the frozen, job-admitted worker clears a hold, after fresh remote checks."""
    with control_lock(repo.cfg):
        plan = checked_plan(repo.cfg, repo.label, revision)
        if not plan['paused']:
            raise ControlConflict('Remote offsite backup is not paused')
        check_resume_holds(repo.cfg, plan)
    # No control lock across network calls: a fresh pause cancels even the
    # preflight. Only this exact held revision permits its read-only checks.
    repo.commands.remote_control = RemoteControlGuard(repo.label, revision, expected_paused=True)
    repo.verify()
    with control_lock(repo.cfg):
        plan = checked_plan(repo.cfg, repo.label, revision)
        check_resume_holds(repo.cfg, plan)
        accepted = save_control(repo.cfg, plan, paused=False)
    repo.commands.remote_control = RemoteControlGuard(repo.label, accepted['revision'])
    return plan['sources']


def request_control(cfg, action, label, revision, *, command=subprocess.run):
    """Pause is durable immediately; resume starts one guarded attempt, with no retry timer."""
    if os.geteuid() != cfg.owner:
        raise RuntimeError('Run offsite_backup.sh as root')
    if action not in ('pause', 'resume'):
        raise ValueError('Unknown offsite control')
    with control_lock(cfg):
        plan = checked_plan(cfg, label, revision)
        if action == 'pause':
            # Change the revision even if held already: invalidates a pending resume.
            save_control(cfg, plan, paused=True)
        else:
            if not plan['paused']:
                raise ControlConflict('Remote offsite backup is not paused')
            check_resume_holds(cfg, plan)
            from offsite_remote import transport_config
            transport_config(cfg.state / REMOTE_CONFIG)
            if cfg.ignition.exists() or cfg.ignition.is_symlink():
                raise ControlConflict('Ignition is on; park before resuming')
    if action == 'resume':
        # Release the intent mutex before the worker can acquire it. A pause in
        # this gap changes revision, so the frozen worker refuses this request.
        argv = [cfg.commands.get('systemd-run', '/usr/bin/systemd-run'),
                '--unit=' + RESUME_UNIT, '--collect', '--service-type=exec',
                '--property=KillMode=mixed', '--property=TimeoutStopSec=120',
                str(LIVE_ROOT / 'backup/offsite_backup.sh'), 'resume-run', '--remote',
                '--label', label, '--revision', revision]
        try:
            result = command(argv, capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            raise ControlConflict('Resume launch unconfirmed; refresh before retrying') from None
        if result.returncode:
            raise ControlConflict('Resume could not start; hold retained; refresh before retrying')
    return {'ok': True, 'action': action}


def pause_until(minutes, now):
    if minutes == INDEFINITE:
        return INDEFINITE
    if minutes not in tuple(map(str, PAUSE_MINUTES)):
        raise ValueError('Invalid offsite source pause duration')
    from offsite_schedule import clock_synchronized
    if not clock_synchronized():
        raise ControlConflict('Offsite clock not synchronized; timed pause refused')
    until = now + int(minutes) * 60
    if not 0 < until <= MAX_INTENT_EPOCH:
        raise ValueError('Invalid offsite clock for timed pause')
    return until


def source_change(cfg, context: SourceContext, name: str, action: SourceAction, minutes, now: int) -> SourceIntent:
    plan = context.control
    if action == SourceAction.PAUSE:
        if name in plan['sources'] and len(plan['sources']) > 1:
            raise ControlConflict('Cannot pause one selected source in a multi-source plan; use the target-wide pause')
        hold = pause_until(minutes, now)
        if plan['sources'] == [name]:
            # The old worker sees the usual cancellation revision before the new
            # hold is published; if publication fails, it may still stop safely.
            save_control(cfg, plan)
        return unrequested_source(hold)
    if action == SourceAction.RUN_NOW:
        if plan['paused']:
            raise ControlConflict('Remote offsite backup is paused; resume the target before requesting work')
        source, row = context.progress['sources'][name], context.intent['sources'][name]
        attempt = row['priority_attempt'] if queued(row, source) else source['attempt']
        return {'paused_until': None, 'requested_after': receipt_baseline(source), 'priority_attempt': attempt}
    return unrequested_source()


def request_source_control(cfg, label, revision, source_revision, name, action, minutes=None):
    if os.geteuid() != cfg.owner:
        raise RuntimeError('Run offsite_backup.sh as root')
    validate_request(label, revision)
    validate_request(label, source_revision)
    action = SourceAction(action)
    if name not in ORDER or (action == SourceAction.PAUSE) != (minutes is not None):
        raise ValueError('A valid source is required; --minutes is required only for pause')
    with control_lock(cfg):
        schedule = load_schedule(cfg)
        if schedule is None or not schedule['enabled'] or schedule['label'] != label:
            raise ControlConflict('No enabled offsite schedule for this label')
        context = source_context(cfg, schedule)
        if context.control['revision'] != revision or context.intent['revision'] != source_revision:
            raise ControlConflict('Offsite control changed; refresh before retrying')
        row = source_change(cfg, context, name, action, minutes, int(time.time()))
        intent = {**context.intent, 'revision': secrets.token_hex(16),
                  'sources': {**context.intent['sources'], name: row}}
        durable_json(cfg.state / SOURCE_INTENT, intent)
    from offsite_schedule import stamp_next_check
    stamp_next_check()
    return {'ok': True, 'action': action, 'source': name}


def control_status(cfg, current):
    """No probes, credentials or PID signalling; only local private intent is read."""
    if current.get('target_kind') != TargetKind.REMOTE:
        return {'supported': False, 'reason': 'local-target'}
    label = current.get('label')
    try:
        validate_request(label)
        value = read_control(cfg, label)
        run_revision = current.get('control_revision')
        if value is None or not isinstance(run_revision, str) or not re.fullmatch(REVISION_PATTERN, run_revision):
            return {'supported': False, 'reason': 'older-run'}
        checked_plan(cfg, label, value['revision'])
        return {'supported': True, 'label': label, 'revision': value['revision'], 'paused': value['paused']}
    except (OSError, ValueError, RuntimeError):
        return {'supported': False, 'reason': 'unknown'}
