"""Copy an already-sealed Time Machine snapshot and read back its exact receipt."""
from dataclasses import replace
from decimal import Decimal
import re
import time
from typing import TYPE_CHECKING

from backup_locks import TIME_MACHINE
from offsite_config import HOST, INCOMPLETE_TAG, Result, SourceOutcome, TmPhase, TmStageStatus
from offsite_receipts import complete, full_snapshot, read_receipt
from offsite_schedule_state import valid_id
from offsite_smb import COPY_STATS_INTERVAL
from offsite_tm_state import Stage, StagePhase, save_stage
from offsite_tm_store import repo_config
from offsite_unlimited import strict_json

if TYPE_CHECKING:
    from offsite_run import Backup
    from offsite_tm_store import Store

COPY_TAGS = frozenset((TIME_MACHINE, INCOMPLETE_TAG))
# restic 0.19.1 indents this rounded estimate, which is not a transfer counter.
COPY_PLAN = re.compile(r'[ \t]*copy [0-9]{1,16} blobs with disk size ([0-9]{1,16}(?:\.[0-9]{1,3})?) '
                       r'(B|KiB|MiB|GiB|TiB|PiB|EiB) in [0-9]{1,16} packfiles')
SIZE_UNITS = {unit: 1024**power for power, unit in enumerate(('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB', 'EiB'))}
RCLONE_LOG_PREFIX = 'rclone: '


def _snapshot_rows(text):
    try:
        rows = strict_json(text)
    except (ValueError, RecursionError):
        raise ValueError('Invalid staged snapshot listing') from None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError('Invalid staged snapshot listing')
    return rows


def _check_snapshot(row, stage, paths, *, remote):
    tags, snapshot = row.get('tags'), row.get('id')
    if (not valid_id(snapshot) or row.get('tree') != stage.tree or row.get('hostname') != HOST
            or row.get('paths') != paths or not isinstance(tags, list) or len(tags) != len(COPY_TAGS)
            or any(not isinstance(tag, str) or tag not in COPY_TAGS for tag in tags) or tags[0] == tags[1]):
        raise ValueError('Snapshot metadata does not match sealed Time Machine checkpoint')
    if remote:
        if row.get('original') != stage.snapshot or (stage.destination is not None and snapshot != stage.destination):
            raise ValueError('Destination does not match sealed Time Machine snapshot identity')
    elif snapshot != stage.snapshot or row.get('original') is not None or row.get('parent') != stage.parent:
        raise ValueError('Local snapshot does not match sealed Time Machine snapshot identity')
    return snapshot


def _reverify(repo, store, stage, paths, guard):
    rows = _snapshot_rows(store.local('snapshots', '--json', stage.snapshot))
    if len(rows) != 1:
        raise ValueError('Cannot resolve the sealed local Time Machine snapshot')
    _check_snapshot(rows[0], stage, paths, remote=False)
    local_id, chunker = repo_config(store.local('cat', 'config'))
    if local_id != stage.local_id or stage.local_id == stage.repo_id:
        raise ValueError('Local repository identity does not match Time Machine checkpoint')
    marker = repo.verify(guard=guard, expected_chunker=chunker)
    if repo.label != stage.label or marker['repo_id'] != stage.repo_id:
        raise ValueError('Remote repository identity does not match Time Machine checkpoint')


def _destination(repo, stage, paths, guard):
    if stage.destination is not None:
        row = full_snapshot(repo, stage.destination, guard=guard)
    else:
        rows = _snapshot_rows(repo.restic('snapshots', '--json', '--host', HOST, '--tag', TIME_MACHINE, guard=guard))
        matches = [row for row in rows if row.get('original') == stage.snapshot]
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError('Ambiguous destination for sealed Time Machine snapshot')
        row = matches[0]
    return _check_snapshot(row, stage, paths, remote=True)


def _stats_bytes(text):
    if len(text) > 16384 or not text.startswith(RCLONE_LOG_PREFIX):
        return None
    try:
        row = strict_json(text.removeprefix(RCLONE_LOG_PREFIX))
    except (ValueError, RecursionError):
        return None
    stats = row.get('stats') if isinstance(row, dict) else None
    count = stats.get('bytes') if isinstance(stats, dict) else None
    return count if type(count) is int and 0 <= count < 2**53 else None


def publish_phase(backup, stage):
    """Show the retained capture even during a long mount or repository inspection."""
    phase = TmPhase.CAPTURE
    if stage.snapshot is not None:
        phase = TmPhase.RECEIPT if stage.destination else TmPhase.COPY
        backup.state.update(bytes_done=stage.logical, bytes_total=stage.logical, percent=None,
                            rate=None, eta=None, packed_bytes_finished_items=None)
    status: TmStageStatus = {
        'phase': phase, 'captured_at': stage.captured_at, 'initial_missing_bytes': stage.initial_missing_bytes,
        'attempt_missing_bytes': None, 'transfer_bytes': None,
    }
    backup.state['tm_stage'] = status
    backup.save()
    return status


class CopyProgress:
    """Logical capture counters stay frozen; only fresh rclone activity moves the copy watchdog."""

    def __init__(self, backup, store, stage):
        self.backup, self.store, self.stage = backup, store, stage
        self.status = publish_phase(backup, stage)
        self.last_save = time.monotonic()

    def save(self):
        self.backup.save()
        self.last_save = time.monotonic()

    def guard(self):
        self.store.guard()
        if time.monotonic() - self.last_save >= COPY_STATS_INTERVAL:
            self.save()

    def line(self, text, event):
        self.observe(text)
        return True  # Only validated counters leave this stream; keep no raw diagnostic tail.

    def observe(self, text):
        if self.status['attempt_missing_bytes'] is None:
            plan = COPY_PLAN.fullmatch(text)
            if plan:
                estimate = int(Decimal(plan[1]) * SIZE_UNITS[plan[2]])
                if 0 <= estimate < 2**53:
                    self.record_plan(estimate)
            return  # Before the plan, stats include repository discovery rather than copy activity.
        count = _stats_bytes(text)
        if count is None or count <= (self.status['transfer_bytes'] or 0):
            return
        self.backup.commands.allowed()
        self.backup.schedule_guard.copy_progress(count)
        self.status['transfer_bytes'] = count
        self.save()

    def record_plan(self, estimate):
        self.guard()
        if self.stage.initial_missing_bytes is None:
            self.stage = save_stage(self.backup.cfg, replace(self.stage, initial_missing_bytes=estimate))
            self.status['initial_missing_bytes'] = estimate
        self.status['attempt_missing_bytes'] = estimate
        self.save()


def _complete(backup, progress, destination):
    stage, repo = progress.stage, backup.repo
    progress.status['phase'] = TmPhase.RECEIPT
    progress.guard()
    progress.save()
    if stage.phase == StagePhase.RECEIPTED:
        receipt = read_receipt(repo, stage.receipt, guard=progress.guard)
        if not (receipt['snapshot'] == destination and receipt['source'] == TIME_MACHINE
                and receipt.get('captured_at') == stage.captured_at
                and type(receipt.get('logical_bytes_processed')) is int
                and receipt['logical_bytes_processed'] == stage.logical
                and 'newly_added_packed_bytes' in receipt and receipt['newly_added_packed_bytes'] is None):
            raise ValueError('Completion receipt does not match sealed Time Machine checkpoint')
    else:
        # Pin the full destination ID across an interruption in receipt publication.
        if stage.destination is None:
            stage = save_stage(backup.cfg, replace(stage, destination=destination))
        completion = complete(repo, TIME_MACHINE, destination, {'total_bytes_processed': stage.logical},
                              captured_at=stage.captured_at, guard=progress.guard)
        progress.guard()
        stage = save_stage(backup.cfg, replace(stage, phase=StagePhase.RECEIPTED, destination=destination,
                                               receipt=completion['receipt']))
    progress.guard()
    backup.state.update(percent=100)
    return {'result': Result.OK, 'snapshot': destination, 'receipt': stage.receipt,
            'logical_bytes_processed': stage.logical, 'captured_at': stage.captured_at,
            'newly_added_packed_bytes': None}


def copy_stage(backup: 'Backup', store: 'Store', stage: Stage) -> SourceOutcome:
    """A copy attempt never revisits the live image or advances the scheduler ledger."""
    backup.commands.allowed()
    if (stage.phase not in (StagePhase.SEALED, StagePhase.RECEIPTED)
            or not all(valid_id(value) for value in (stage.snapshot, stage.tree, stage.local_id, stage.repo_id))
            or type(stage.captured_at) is not int or not 0 < stage.captured_at <= time.time()):
        raise ValueError('Time Machine copy needs a sealed checkpoint')
    repo = backup.repo
    paths = [str(path) for path in backup.cfg.sources()[TIME_MACHINE].paths]
    progress = CopyProgress(backup, store, stage)
    _reverify(repo, store, stage, paths, progress.guard)
    destination = _destination(repo, stage, paths, progress.guard)
    if destination is None:
        if stage.phase != StagePhase.SEALED:
            raise ValueError('Recorded Time Machine copy is missing')
        repo.restic('copy', '-v', '--from-repo', store.path, '--from-password-file', backup.cfg.password,
                    '--compression', 'off', stage.snapshot, copy_stats=True, stage_fd=store.fd, timeout=None,
                    line=progress.line, guard=progress.guard)
        destination = _destination(repo, stage, paths, progress.guard)
        if destination is None:
            raise ValueError('Restic copy did not publish the sealed Time Machine snapshot')
    return _complete(backup, progress, destination)
