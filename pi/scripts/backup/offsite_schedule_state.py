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
NETWORK = 'schedule-network.json'
NETWORK_RETRY = 60
NETWORK_STICKY_LIMIT = 2
WEEK = 7 * 86400
TICK = 15 * 60
BACKOFF = (1800, 3600, 7200, 14400)
TM_LIMIT = 2
TM_DEADLINE_GAP = 2 * 3600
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


class NetworkProgress(TypedDict):
    schema: int
    repo_id: str
    source: str
    attempt: int
    count: int


def private_record(cfg, name, *, allow_malformed=False):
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
    try:
        row = read_protected_json(path, error)
    except (ValueError, RecursionError) as exc:
        # The protected reader uses our supplied error for metadata failures.
        # Other ValueErrors include decoding and integers over Python's digit limit.
        if not allow_malformed or exc.args == (error,):
            raise
        row = None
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


def load_network(cfg) -> NetworkProgress | None:
    row = private_record(cfg, NETWORK, allow_malformed=True)
    if (shape(row, NetworkProgress) and type(row['schema']) is int and row['schema'] == SCHEMA
            and valid_id(row['repo_id']) and row['source'] in ORDER and row['source'] != TIME_MACHINE
            and epoch(row['attempt'], int(time.time()))
            and type(row['count']) is int and 1 <= row['count'] <= NETWORK_STICKY_LIMIT + 1):
        return row
    return None


def network_matches(network, progress, source, attempt):
    return (network is not None and network['repo_id'] == progress['repo_id']
            and network['source'] == source and network['attempt'] == attempt)


def save_network(cfg, progress, name, previous_attempt, network):
    # Publish after the ledger: a crash in between leaves no matching sticky hint.
    path = cfg.state / NETWORK
    if progress['last_reason'] == Reason.NETWORK and name != TIME_MACHINE:
        prior = network['count'] if network_matches(network, progress, name, previous_attempt) else 0
        durable_json(path, {'schema': SCHEMA, 'repo_id': progress['repo_id'], 'source': name,
                            'attempt': progress['sources'][name]['attempt'],
                            'count': min(prior + 1, NETWORK_STICKY_LIMIT + 1)})
    elif path.exists():
        durable_json(path, None)


def latest_source(progress):
    # Do not guess which source ran last when timestamps tie.
    sources = progress['sources']
    latest_at = max(row['attempt'] or 0 for row in sources.values())
    latest = [name for name, row in sources.items() if row['attempt'] == latest_at]
    return latest[0] if len(latest) == 1 else None


def due_sources(progress, now, network=None):
    if now < progress['next_at']:
        return []
    sources = progress['sources']
    due = [name for name in ORDER if sources[name]['tm_deadlines'] < TM_LIMIT
           and now >= sources[name]['retry_at']
           and (sources[name]['last_ok'] is None or now >= sources[name]['last_ok'] + WEEK)]
    due.sort(key=lambda name: sources[name]['attempt'] or 0)
    reason = progress['last_reason']
    stalled_retry = reason == Reason.STALLED and progress['failures'] in (1, 2)
    network_retry = reason == Reason.NETWORK and network is not None and network['count'] <= NETWORK_STICKY_LIMIT
    if stalled_retry or network_retry:
        name = latest_source(progress)
        if name != TIME_MACHINE and name in due:
            if stalled_retry or network_matches(network, progress, name, sources[name]['attempt']):
                due.remove(name)
                due.insert(0, name)
    # The Mac backup takes priority even over another source's sticky retry.
    if TIME_MACHINE in due:
        due.remove(TIME_MACHINE)
        due.insert(0, TIME_MACHINE)
    return due


def begin(progress, name, now):
    # A crash, including one during identity verification, must not spin or starve peers.
    failures = min(len(BACKOFF), progress['failures'] + 1)
    progress.update(failures=failures, next_at=now + BACKOFF[failures - 1], last_reason=Reason.STARTED)
    progress['sources'][name]['attempt'] = now


def finish(progress, name, now, reason, receipt=None, *, prior_failures=None, made_progress=False):
    source = progress['sources'][name]
    if reason == Reason.OK:
        if not valid_id(receipt):
            raise ValueError('Missing verified offsite receipt')
        source.update(last_ok=now, receipt=receipt, tm_deadlines=0)
        progress.update(failures=0, next_at=now + TICK)
    elif reason in (Reason.NETWORK, Reason.IGNITION):
        if type(prior_failures) is not int or not 0 <= prior_failures <= len(BACKOFF):
            raise ValueError('Missing pre-attempt failure count')
        progress.update(failures=prior_failures, next_at=now + NETWORK_RETRY)
    else:
        progress['next_at'] = now + BACKOFF[progress['failures'] - 1]
    if name == TIME_MACHINE:
        if reason == Reason.DEADLINE:
            # Give the Mac a chance to use its reopened share before another capture.
            source['retry_at'] = now + TM_DEADLINE_GAP
            if not made_progress:
                source['tm_deadlines'] += 1
                if source['tm_deadlines'] == TM_LIMIT:
                    reason = Reason.EXHAUSTED
        elif reason not in (Reason.OK, Reason.EXHAUSTED):
            source['retry_at'] = 0
    progress['last_reason'] = reason
