"""Private, repository-bound opt-in and retry ledger. Ledger writes hold job-offsite; operator windows use control_lock."""
from enum import StrEnum
import os
from pathlib import Path
import re
import stat
import time
from typing import NamedTuple, TypedDict, cast

from backup_locks import TIME_MACHINE
from offsite_config import BORG_SOURCE, LABEL_PATTERN, REPO_ID_PATTERN, SCHEMA
from offsite_repository import durable_json
from protected_json import MISSING, read_protected_json

SCHEDULE = 'schedule.json'
PROGRESS = 'schedule-progress.json'
NETWORK = 'schedule-network.json'
SOURCE_INTENT = 'schedule-controls.json'
UPLOAD_WINDOW = 'upload-window.json'
UPLOAD_WINDOW_LIMIT = 86400
# Sampled guard polls plus probe and cleanup time; no paid pass starts or continues this close to expiry.
UPLOAD_STOP_MARGIN = 120
BOOT_ID = Path('/proc/sys/kernel/random/boot_id')
BOOT_ID_PATTERN = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
INDEFINITE = 'indefinite'
NO_RECEIPT = 'none'
MAX_INTENT_EPOCH = 253402300799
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


class SourceIntent(TypedDict):
    paused_until: int | str | None
    requested_after: str | None
    priority_attempt: int | None


class ScheduleIntent(TypedDict):
    schema: int
    repo_id: str
    label: str
    revision: str
    sources: dict[str, SourceIntent]


class UploadWindow(NamedTuple):
    """One operator grant; its fields are the saved record's exact keys."""
    schema: int
    label: str
    repo_id: str
    enabled_at: int
    issued_at: int
    until: int
    boot_id: str
    issued_boottime: int


def unrequested_source(hold: int | str | None = None) -> SourceIntent:
    return {'paused_until': hold, 'requested_after': None, 'priority_attempt': None}


def valid_source_intent(row):
    if not shape(row, SourceIntent):
        return False
    hold, receipt, attempt = row['paused_until'], row['requested_after'], row['priority_attempt']
    return ((hold is None or hold == INDEFINITE or epoch(hold, MAX_INTENT_EPOCH))
            and (receipt is None or receipt == NO_RECEIPT or valid_id(receipt))
            and (attempt is None or receipt is not None and epoch(attempt, MAX_INTENT_EPOCH)))


def active_hold(row: SourceIntent, now: int) -> int | str | None:
    hold = row['paused_until']
    return hold if hold == INDEFINITE or (type(hold) is int and hold > now) else None


def receipt_baseline(source: SourceProgress) -> str:
    return source['receipt'] or NO_RECEIPT


def queued(row: SourceIntent, source: SourceProgress) -> bool:
    return row['requested_after'] == receipt_baseline(source)


def private_record(cfg, name, *, allow_malformed=False, max_bytes=None):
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
    if row is not MISSING:
        info = path.lstat()
        if stat.S_IMODE(info.st_mode) != 0o600 or (max_bytes is not None and info.st_size >= max_bytes):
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


def valid_boot_id(value):
    return isinstance(value, str) and re.fullmatch(BOOT_ID_PATTERN, value) is not None


def boot_id() -> str:
    value = BOOT_ID.read_text(encoding='ascii').strip()
    if not valid_boot_id(value):
        raise ValueError('Invalid kernel boot identity')
    return value


def boottime() -> int:
    """Seconds since boot including suspend; AttributeError off Linux."""
    return int(time.clock_gettime(time.CLOCK_BOOTTIME))


def validate_upload_window(row) -> UploadWindow:
    error = 'Invalid offsite upload window'
    if not isinstance(row, dict) or row.keys() != set(UploadWindow._fields):
        raise ValueError(error)
    window = UploadWindow(**row)
    if (type(window.schema) is not int or window.schema != SCHEMA
            or not isinstance(window.label, str) or not re.fullmatch(LABEL_PATTERN, window.label)
            or not valid_id(window.repo_id) or not valid_boot_id(window.boot_id)
            or any(type(value) is not int for value in (window.enabled_at, window.issued_at, window.until,
                                                        window.issued_boottime))
            or not 0 < window.enabled_at <= window.issued_at or window.issued_boottime < 0
            or not 0 < window.until - window.issued_at <= UPLOAD_WINDOW_LIMIT):
        raise ValueError(error)
    return window


def load_upload_window(cfg) -> UploadWindow | None:
    """None means never granted or revoked; unsafe or malformed records raise."""
    row = private_record(cfg, UPLOAD_WINDOW, max_bytes=4096)
    return None if row is MISSING or row is None else validate_upload_window(row)


def upload_window_remaining(window: UploadWindow) -> int:
    """Seconds left by the tighter of the wall and boot clocks; never carries across a reboot."""
    if window.boot_id != boot_id():
        return 0
    elapsed = boottime() - window.issued_boottime
    if elapsed < 0:
        return 0
    return max(0, min(window.until - int(time.time()), window.until - window.issued_at - elapsed))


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
    if (isinstance(row, dict) and shape(row, NetworkProgress)
            and type(row['schema']) is int and row['schema'] == SCHEMA
            and valid_id(row['repo_id']) and row['source'] in ORDER and row['source'] != TIME_MACHINE
            and epoch(row['attempt'], int(time.time()))
            and type(row['count']) is int and 1 <= row['count'] <= NETWORK_STICKY_LIMIT + 1):
        return cast(NetworkProgress, row)
    return None


def network_matches(network, progress, source, attempt):
    return (network is not None and network['repo_id'] == progress['repo_id']
            and network['source'] == source and network['attempt'] == attempt)


def save_network(cfg, progress: Progress, name, previous_attempt, network: NetworkProgress | None):
    # Publish after the ledger: a crash in between leaves no matching sticky hint.
    path = cfg.state / NETWORK
    if progress['last_reason'] == Reason.NETWORK and name != TIME_MACHINE:
        prior = (network['count'] if network is not None and
                 network_matches(network, progress, name, previous_attempt) else 0)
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


def retry_floor(progress: Progress, name: str, *, requested: bool) -> int:
    row = progress['sources'][name]
    last_ok, attempt, retry_at = row['last_ok'], row['attempt'], row['retry_at']
    if (requested and name == TIME_MACHINE and last_ok is not None and attempt is not None
            and attempt <= last_ok and row['tm_deadlines'] == 0 and retry_at <= last_ok + WEEK):
        # When the attempt ends in its starting second, require either its recorded
        # success or a strictly newer attempt; don't guess about a tied crash.
        if (attempt < last_ok or progress['last_reason'] == Reason.OK and latest_source(progress) == name
                or any((peer['attempt'] or 0) > attempt for peer in progress['sources'].values())):
            retry_at = 0
    weekly = last_ok + WEEK if last_ok is not None and not requested else 0
    return max(progress['next_at'], retry_at, weekly)


def due_sources(progress: Progress, now: int, network: NetworkProgress | None = None, *,
                intent: dict[str, SourceIntent] | None = None):
    if now < progress['next_at']:
        return []
    sources = progress['sources']
    requested = {name for name in ORDER if intent and queued(intent[name], sources[name])}
    due = [name for name in ORDER if sources[name]['tm_deadlines'] < TM_LIMIT
           and (not intent or active_hold(intent[name], now) is None)
           and now >= retry_floor(progress, name, requested=name in requested)]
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
    # A request skips cadence until receipt, but gets only one turn at the front
    # of the queue. Later attempts compete in the ordinary (including sticky) order.
    priority = {name for name, row in (intent or {}).items()
                if name in requested and row['priority_attempt'] == sources[name]['attempt']}
    # The Mac backup takes priority even over a request or another source's sticky retry.
    due.sort(key=lambda name: (name != TIME_MACHINE, name not in priority))
    return due


def begin(progress, name, now):
    # A crash, including one during identity verification, must not spin or starve peers.
    failures = min(len(BACKOFF), progress['failures'] + 1)
    progress.update(failures=failures, next_at=now + BACKOFF[failures - 1], last_reason=Reason.STARTED)
    progress['sources'][name]['attempt'] = now


def finish(progress, name, now, reason, receipt=None, *, prior_failures=None, made_progress=False,
           source_paused=False):
    source = progress['sources'][name]
    if reason == Reason.OK:
        if not valid_id(receipt):
            raise ValueError('Missing verified offsite receipt')
        source.update(last_ok=now, receipt=receipt, tm_deadlines=0)
        progress.update(failures=0, next_at=now + TICK)
    elif reason in (Reason.NETWORK, Reason.IGNITION) or (reason == Reason.PAUSE and source_paused):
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
