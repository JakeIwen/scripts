"""Private, repository-bound opt-in and retry ledger. Writers hold job-offsite."""
from enum import StrEnum
import os
import re
import stat
import time
from typing import TypedDict

from backup_locks import TIME_MACHINE
from offsite_config import BORG_SOURCE, LABEL_PATTERN, REPO_ID_PATTERN, SCHEMA
from offsite_repository import durable_json
from protected_json import MISSING, read_protected_json

SCHEDULE = 'schedule.json'
PROGRESS = 'schedule-progress.json'
WEEK = 7 * 86400
TICK = 15 * 60
BACKOFF = (1800, 3600, 7200, 14400)
TM_LIMIT = 2
ORDER = ('exfat512', BORG_SOURCE, TIME_MACHINE, 'movingparts')


class Reason(StrEnum):
    STARTED = 'attempt-started'
    FAILED = 'backup-failed'
    INTERRUPTED = 'interrupted'
    NETWORK = 'network-refused'
    PAUSE = 'paused'
    IGNITION = 'ignition'
    SIGNAL = 'signal'
    CLOCK = 'clock-unsynchronized'
    PRIORITY = 'cloud-priority'
    POLICY = 'policy-unreadable'
    WINDOW = 'borg-window'
    HANDLES = 'tm-handles'
    DEADLINE = 'tm-deadline'
    EXHAUSTED = 'tm-deadline-exhausted'
    STALLED = 'no-progress'
    OK = 'ok'


STICKY_RETRY_REASONS = frozenset({Reason.NETWORK, Reason.STALLED})


class Schedule(TypedDict):
    schema: int
    label: str
    repo_id: str
    ssid: str
    enabled_at: int
    enabled: bool


class SourceProgress(TypedDict):
    last_ok: int | None
    receipt: str | None
    attempt: int | None
    retry_at: int
    tm_deadlines: int


class Progress(TypedDict):
    schema: int
    repo_id: str
    failures: int
    next_at: int
    last_reason: str | None
    sources: dict[str, SourceProgress]


def private_record(cfg, name):
    """Unlike private_directory, never create the namespace during an advisory read."""
    error = 'Unsafe private offsite schedule state'
    if os.geteuid() != cfg.owner:
        raise RuntimeError('Run offsite scheduling as root')
    try:
        directory = cfg.state.lstat()
    except FileNotFoundError:
        return MISSING
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != cfg.owner
            or stat.S_IMODE(directory.st_mode) != 0o700):
        raise ValueError(error)
    path = cfg.state / name
    row = read_protected_json(path, error)
    if row is not MISSING and stat.S_IMODE(path.lstat().st_mode) != 0o600:
        raise ValueError(error)
    return row


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(REPO_ID_PATTERN, value) is not None


def epoch(value, now):
    return type(value) is int and 0 < value <= now


def shape(row, record):
    return isinstance(row, dict) and row.keys() == record.__required_keys__


def validate_schedule(row, now) -> Schedule:
    if (not shape(row, Schedule) or type(row['schema']) is not int or row['schema'] != SCHEMA
            or not isinstance(row['label'], str) or not re.fullmatch(LABEL_PATTERN, row['label'])
            or not valid_id(row['repo_id']) or type(row['enabled']) is not bool
            or not epoch(row['enabled_at'], now) or not isinstance(row['ssid'], str)
            or not row['ssid'].isprintable() or not row['ssid'].strip()
            or len(row['ssid'].encode('utf-8')) > 32):
        raise ValueError('Invalid offsite schedule or clock')
    return row


def load_schedule(cfg) -> Schedule | None:
    row = private_record(cfg, SCHEDULE)
    return None if row is MISSING else validate_schedule(row, int(time.time()))


def source_valid(row, name, now):
    if not shape(row, SourceProgress):
        return False
    success, attempt, retry = row['last_ok'], row['attempt'], row['retry_at']
    if success is None:
        if row['receipt'] is not None:
            return False
    elif not epoch(success, now) or not valid_id(row['receipt']):
        return False
    if attempt is not None and not epoch(attempt, now):
        return False
    count = row['tm_deadlines']
    if type(count) is not int or type(retry) is not int or not 0 <= retry <= now + WEEK:
        return False
    if name != TIME_MACHINE:
        return count == 0 and retry == 0
    return 0 <= count <= TM_LIMIT and (retry == 0 or attempt is not None)


def validate_progress(row, schedule, now) -> Progress:
    if (not shape(row, Progress) or type(row['schema']) is not int or row['schema'] != SCHEMA
            or row['repo_id'] != schedule['repo_id'] or type(row['failures']) is not int
            or not 0 <= row['failures'] <= len(BACKOFF) or type(row['next_at']) is not int
            or not 0 <= row['next_at'] <= now + max(BACKOFF)
            or row['last_reason'] not in (None, *Reason)
            or not isinstance(row['sources'], dict) or set(row['sources']) != set(ORDER)
            or not all(source_valid(source, name, now) for name, source in row['sources'].items())):
        raise ValueError('Invalid offsite schedule progress or clock')
    return row


def load_progress(cfg, schedule) -> Progress:
    row = private_record(cfg, PROGRESS)
    if row is MISSING:
        return {'schema': SCHEMA, 'repo_id': schedule['repo_id'], 'failures': 0, 'next_at': 0,
                'last_reason': None, 'sources': {name: {'last_ok': None, 'receipt': None,
                'attempt': None, 'retry_at': 0, 'tm_deadlines': 0} for name in ORDER}}
    return validate_progress(row, schedule, int(time.time()))


def save_progress(cfg, schedule, progress):
    now = int(time.time())
    validate_schedule(schedule, now)
    durable_json(cfg.state / PROGRESS, validate_progress(progress, schedule, now))


def due_sources(progress, now):
    if now < progress['next_at']:
        return []
    sources = progress['sources']
    due = [name for name in ORDER if sources[name]['tm_deadlines'] < TM_LIMIT
           and now >= sources[name]['retry_at']
           and (sources[name]['last_ok'] is None or now >= sources[name]['last_ok'] + WEEK)]
    due.sort(key=lambda name: sources[name]['attempt'] or 0)
    if progress['failures'] not in (1, 2) or progress['last_reason'] not in STICKY_RETRY_REASONS:
        return due

    # Reuse the ledger without guessing which source failed when timestamps tie.
    latest_at = max(row['attempt'] or 0 for row in sources.values())
    latest = [name for name, row in sources.items() if row['attempt'] == latest_at]
    if len(latest) == 1 and latest[0] != TIME_MACHINE and latest[0] in due:
        due.remove(latest[0])
        due.insert(0, latest[0])
    return due


def begin(progress, name, now):
    # A crash, including one during identity verification, must not spin or starve peers.
    failures = min(len(BACKOFF), progress['failures'] + 1)
    progress.update(failures=failures, next_at=now + BACKOFF[failures - 1], last_reason=Reason.STARTED)
    progress['sources'][name]['attempt'] = now


def finish(progress, name, now, reason, receipt=None):
    source = progress['sources'][name]
    if reason == Reason.OK:
        if not valid_id(receipt):
            raise ValueError('Missing verified offsite receipt')
        source.update(last_ok=now, receipt=receipt, tm_deadlines=0)
        progress.update(failures=0, next_at=now + TICK)
    else:
        progress['next_at'] = now + BACKOFF[progress['failures'] - 1]
        if reason == Reason.DEADLINE:
            source['tm_deadlines'] += 1
            if source['tm_deadlines'] == TM_LIMIT:
                reason = Reason.EXHAUSTED
    progress['last_reason'] = reason
