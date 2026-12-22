"""Job-locked Time Machine checkpoint, separate from the rollback-compatible scheduler ledger."""
from dataclasses import asdict, dataclass, fields, replace
from enum import StrEnum
import re
import secrets

from backup_locks import TIME_MACHINE
from offsite_config import LABEL_PATTERN, SCHEMA
from offsite_repository import durable_json
from offsite_schedule_state import MAX_INTENT_EPOCH, epoch, private_record, valid_id
from protected_json import MISSING

STAGE_LABEL = 'bigboi'
STAGE_DIR = '.vanpi-tm-stage'
ENABLED = 'tm-stage-enabled.json'
STATE = 'tm-stage.json'
CAPACITY = 'tm-stage-capacity.json'
CAPACITY_ALERT = 'tm-stage-alert.json'
CAPACITY_MESSAGE = ('Time Machine staging space insufficient; next eligible scheduled attempt uses '
                    'direct backup until the staging store is reset.')


class StageCapacity(RuntimeError):
    """Only for a measured space refusal, never an inaccessible or untrusted store."""


class StagePhase(StrEnum):
    PREPARING = 'preparing'
    SEALED = 'sealed'
    RECEIPTED = 'receipted'
    RESETTING = 'resetting'
    DISABLED = 'disabled'


class Mode(StrEnum):
    DIRECT = 'direct'
    CAPTURE = 'capture'
    RESUME = 'resume'


@dataclass(frozen=True)
class Stage:
    schema: int
    label: str
    repo_id: str
    nonce: str
    phase: StagePhase
    local_id: str | None = None
    parent: str | None = None
    baseline: str | None = None
    snapshot: str | None = None
    tree: str | None = None
    logical: int | None = None
    captured_at: int | None = None
    initial_missing_bytes: int | None = None
    destination: str | None = None
    receipt: str | None = None


def binding(record):
    label = record['label']
    if (not isinstance(label, str) or not re.fullmatch(LABEL_PATTERN, label)
            or not valid_id(record['repo_id']) or type(record['schema']) is not int or record['schema'] != SCHEMA):
        raise ValueError('Invalid Time Machine staging identity')
    return {'schema': SCHEMA, 'label': label, 'repo_id': record['repo_id']}


def _decode(data):
    error = 'Invalid private Time Machine checkpoint'
    if not isinstance(data, dict) or set(data) != {f.name for f in fields(Stage)}:
        raise ValueError(error)
    binding(data)
    if (not isinstance(data['nonce'], str) or not re.fullmatch('[a-f0-9]{32}', data['nonce'])
            or not isinstance(data['phase'], str) or data['phase'] not in tuple(StagePhase)):
        raise ValueError(error)
    s = Stage(**{**data, 'phase': StagePhase(data['phase'])})
    for value in (s.local_id, s.parent, s.baseline, s.snapshot, s.tree, s.destination, s.receipt):
        if value is not None and not valid_id(value):
            raise ValueError(error)
    for value in (s.logical, s.initial_missing_bytes):
        if value is not None and not (type(value) is int and 0 <= value < 2**53):
            raise ValueError(error)
    if s.local_id == s.repo_id or (s.parent and not s.local_id):
        raise ValueError(error)
    sealed = (s.snapshot, s.tree, s.logical, s.captured_at)
    if any(value is not None for value in sealed):
        if (not s.local_id or not s.snapshot or not s.tree or not s.logical
                or not epoch(s.captured_at, MAX_INTENT_EPOCH) or s.snapshot == s.parent):
            raise ValueError(error)
    elif any(value is not None for value in (s.initial_missing_bytes, s.destination, s.receipt)):
        raise ValueError(error)
    if s.receipt and (not s.destination or s.receipt == s.baseline):
        raise ValueError(error)
    if s.phase != StagePhase.RESETTING:
        if bool(s.snapshot) != (s.phase in (StagePhase.SEALED, StagePhase.RECEIPTED)):
            raise ValueError(error)
        if bool(s.receipt) != (s.phase == StagePhase.RECEIPTED):
            raise ValueError(error)
        if s.phase == StagePhase.DISABLED and (s.parent or s.baseline):
            raise ValueError(error)
    return s


def load_stage(cfg):
    raw = private_record(cfg, STATE, max_bytes=4096)
    return None if raw is MISSING else _decode(raw)


def save_stage(cfg, stage):
    data = asdict(stage)
    checked = _decode(data)
    durable_json(cfg.state / STATE, data)
    return checked


def _matching_flag(cfg, name, schedule):
    record = private_record(cfg, name, max_bytes=1024)
    if record is MISSING:
        return False
    if (not isinstance(record, dict) or set(record) != {'schema', 'label', 'repo_id'}
            or binding(record) != binding(schedule)):
        raise ValueError('Time Machine staging flag does not match schedule')
    return True


def mode(cfg, schedule, progress):
    stage = load_stage(cfg)
    enabled = _matching_flag(cfg, ENABLED, schedule)
    fallback = _matching_flag(cfg, CAPACITY, schedule)
    if not stage:
        if fallback:
            raise ValueError('Capacity refusal without a stage')
        return Mode.CAPTURE if enabled else Mode.DIRECT
    if stage.phase == StagePhase.RESETTING:
        raise ValueError('Time Machine staging reset unfinished')
    if not enabled and stage.phase == StagePhase.DISABLED and not fallback:
        return Mode.DIRECT
    if not enabled or binding(asdict(stage)) != binding(schedule):
        raise ValueError('Time Machine checkpoint does not match staging opt-in')
    if fallback:
        if stage.phase != StagePhase.PREPARING:
            raise ValueError('Cannot bypass a sealed Time Machine checkpoint')
        return Mode.DIRECT
    receipt = progress['sources'][TIME_MACHINE]['receipt']
    if stage.phase == StagePhase.DISABLED or (stage.receipt and stage.receipt == receipt):
        return Mode.CAPTURE
    if stage.baseline != receipt:
        raise ValueError('Scheduled receipt changed under Time Machine checkpoint')
    return Mode.RESUME if stage.snapshot else Mode.CAPTURE


def begin_stage(cfg, schedule, progress):
    """Retire only on agreement with the separately committed scheduler success."""
    selected = mode(cfg, schedule, progress)
    if selected == Mode.DIRECT:
        raise ValueError('Time Machine staging is not enabled')
    prior = load_stage(cfg)
    if prior and (selected == Mode.RESUME or prior.phase == StagePhase.PREPARING):
        return prior
    return save_stage(cfg, Stage(**binding(schedule), nonce=prior.nonce if prior else secrets.token_hex(16),
                                 phase=StagePhase.PREPARING, local_id=prior.local_id if prior else None,
                                 parent=prior.snapshot if prior else None,
                                 baseline=progress['sources'][TIME_MACHINE]['receipt']))


def credit_capture(cfg, schedule, progress, outcome, now):
    # A receipt can arrive days later. It proves completion, not the age of the Mac data.
    stage = load_stage(cfg)
    if (not stage or stage.phase != StagePhase.RECEIPTED or binding(asdict(stage)) != binding(schedule)
            or stage.receipt != outcome.get('receipt') or stage.destination != outcome.get('snapshot')
            or not epoch(stage.captured_at, now) or stage.captured_at != outcome.get('captured_at')):
        raise ValueError('Time Machine receipt does not match the sealed capture')
    progress['sources'][TIME_MACHINE].update(last_ok=stage.captured_at, retry_at=0)


def capacity_fallback(cfg, stage):
    if stage.phase != StagePhase.PREPARING or load_stage(cfg) != stage:
        raise ValueError('Refusing capacity fallback outside staging preparation')
    durable_json(cfg.state / CAPACITY, binding(asdict(stage)))


def capacity_warning(cfg, schedule):
    return _matching_flag(cfg, CAPACITY, schedule)


def pending_for(cfg, label):
    from offsite_schedule_state import load_progress, load_schedule
    stage = load_stage(cfg)
    if not stage or stage.label != label or stage.phase == StagePhase.DISABLED:
        return False
    schedule = load_schedule(cfg)
    if not schedule or not schedule['enabled'] or schedule['label'] != label:
        raise ValueError('Resolve the retained Time Machine stage before a manual backup')
    return mode(cfg, schedule, load_progress(cfg, schedule)) == Mode.RESUME


def reset(cfg, commands, confirm):
    from offsite_control import read_control
    from offsite_repository import sync_directory
    from offsite_schedule_state import load_schedule
    from offsite_tm_store import reset_stage
    stage = load_stage(cfg)
    if (not stage or stage.phase == StagePhase.DISABLED or not isinstance(confirm, str)
            or not confirm.isascii() or not secrets.compare_digest(stage.nonce, confirm)):
        raise ValueError('Explicit current Time Machine stage nonce required')
    schedule = load_schedule(cfg)
    if schedule and schedule['enabled']:
        control = read_control(cfg, stage.label)
        if not control or not control['paused'] or control['repo_id'] != stage.repo_id:
            raise ValueError('Pause the staging target before reset')
    commands.allowed()
    stage = save_stage(cfg, replace(stage, phase=StagePhase.RESETTING))
    reset_stage(cfg, commands, stage)
    commands.allowed()
    for name in (ENABLED, CAPACITY_ALERT, CAPACITY):
        (cfg.state / name).unlink(missing_ok=True)
    sync_directory(cfg.state)
    save_stage(cfg, Stage(**binding(asdict(stage)), nonce=stage.nonce, phase=StagePhase.DISABLED,
                          local_id=stage.local_id))
