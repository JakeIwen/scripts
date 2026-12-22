"""Append-only completion records: encrypted snapshots, never retagging source data."""
import json
import re
import time
from math import isfinite
from pathlib import Path

from backup_locks import DISK_LABELS, LockClass, TIME_MACHINE
from offsite_config import (CompletionReceipt, HOST, INCOMPLETE_TAG, RECEIPT_FILE, RECEIPT_TAG,
                            REPO_ID_PATTERN, REPO_PATH, SCHEMA)
from offsite_repository import durable_json, persisted_cause, private_directory


def full_snapshot(repo, snapshot, *, guard=None):
    options = {'guard': guard} if guard is not None else {}
    rows = json.loads(repo.restic('snapshots', '--json', snapshot, **options))
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise RuntimeError('Cannot resolve exact snapshot identity')
    actual = rows[0].get('id')
    if (not isinstance(actual, str) or not re.fullmatch(REPO_ID_PATTERN, actual)
            or (re.fullmatch(r'[0-9a-f]{8,64}', snapshot) and not actual.startswith(snapshot))):
        raise RuntimeError('Cannot resolve exact snapshot identity')
    return rows[0]


def _check_capture_time(record):
    if 'captured_at' not in record:
        return
    captured, completed = record['captured_at'], record['completed']
    if (record['source'] != TIME_MACHINE or type(captured) is not int or not 0 < captured <= completed
            or (type(completed) is float and not isfinite(completed))):
        raise ValueError('Invalid Time Machine capture timestamp in completion receipt')


def _has_tags(row, *required):
    tags = row.get('tags')
    return row.get('hostname') == HOST and isinstance(tags, list) and all(tag in tags for tag in required)


def complete(repo, source, snapshot, summary, *, captured_at=None, guard=None):
    options = {'guard': guard} if guard is not None else {}
    row = full_snapshot(repo, snapshot, **options)
    if not _has_tags(row, source, INCOMPLETE_TAG):
        raise RuntimeError('Unexpected source snapshot metadata')
    receipt: CompletionReceipt = {'schema': SCHEMA, 'repo_id': repo.marker['repo_id'], 'source': source,
               'snapshot': row['id'], 'completed': time.time(),
               'logical_bytes_processed': summary.get('total_bytes_processed'),
               'newly_added_packed_bytes': summary.get('data_added_packed')}
    if captured_at is not None:
        receipt['captured_at'] = captured_at
        _check_capture_time(receipt)
    text = repo.restic('backup', '--json', '--host', HOST, '--tag', RECEIPT_TAG,
                       '--stdin', '--stdin-filename', RECEIPT_FILE,
                       input_text=json.dumps(receipt), timeout=None, **options)
    summaries = [value for value in map(json.loads, text.splitlines())
                 if isinstance(value, dict) and value.get('message_type') == 'summary']
    if len(summaries) != 1:
        raise RuntimeError('Completion receipt did not finish')
    snapshot_id = summaries[0].get('snapshot_id')
    if not isinstance(snapshot_id, str) or not re.fullmatch(r'[0-9a-f]{8,64}', snapshot_id):
        raise RuntimeError('Completion receipt did not identify its snapshot')
    saved = full_snapshot(repo, snapshot_id, **options)
    actual = read_receipt(repo, saved['id'], **options)
    if actual != receipt:
        raise RuntimeError('Completion receipt readback differs')
    return {'snapshot': row['id'], 'receipt': saved['id']}


def read_receipt(repo, receipt_id, *, guard=None):
    options = {'guard': guard} if guard is not None else {}
    if not re.fullmatch(REPO_ID_PATTERN, receipt_id):
        raise ValueError('Receipt must be a full snapshot ID')
    row = full_snapshot(repo, receipt_id, **options)
    if not _has_tags(row, RECEIPT_TAG):
        raise ValueError('Not an offsite completion receipt')
    record = json.loads(repo.restic('dump', receipt_id, '/' + RECEIPT_FILE, timeout=None, **options))
    if (not isinstance(record, dict) or type(record.get('schema')) is not int or record['schema'] != SCHEMA
            or record.get('repo_id') != repo.marker['repo_id'] or not isinstance(record.get('source'), str)
            or record['source'] not in repo.cfg.sources() or not isinstance(record.get('snapshot'), str)
            or not re.fullmatch(REPO_ID_PATTERN, record['snapshot'])
            or type(record.get('completed')) not in (int, float)):
        raise ValueError('Invalid completion receipt')
    _check_capture_time(record)
    source = full_snapshot(repo, record['snapshot'], **options)
    if not _has_tags(source, record['source'], INCOMPLETE_TAG):
        raise ValueError('Receipt references an unexpected source snapshot')
    return record


def list_receipts(repo):
    repo.verify()
    rows = json.loads(repo.restic('snapshots', '--json', '--host', HOST, '--tag', RECEIPT_TAG))
    return [{'receipt': row['id'], **read_receipt(repo, row['id'])} for row in rows]


def evidence_operation(repo, operation, callback, **details):
    private_directory(repo.cfg.state, repo.cfg.owner)
    started_monotonic = time.monotonic()
    record = {'schema': SCHEMA, 'operation': operation, 'label': repo.label,
              'repo_id': repo.marker['repo_id'] if repo.marker else None, 'started': time.time(), **details}
    try:
        result = callback()
        record['result'] = 'ok'
        return result
    except (OSError, ValueError, RuntimeError) as exc:
        record.update(result='failed', cause=persisted_cause(exc))
        raise
    finally:
        record['repo_id'] = repo.marker['repo_id'] if repo.marker else None
        record['finished'] = time.time()
        record['duration_seconds'] = time.monotonic() - started_monotonic
        # Separate check/readback evidence does not overwrite the last backup.
        durable_json(repo.cfg.state / ('remote-' + operation + '.json'), record)


def restore_disk(repo, target):
    """The managed backup disk whose mounted filesystem holds target; None for the root filesystem."""
    mount = Path(repo.commands.run('findmnt', '-rn', '-T', target, '-o', 'TARGET').strip())
    if mount == Path('/'):
        # A disk mounted over its mount point later would cover this directory,
        # and restic would then write onto that disk without its lock.
        if target.is_relative_to(repo.cfg.mount_root):
            raise ValueError(f'Restore test target is inside {repo.cfg.mount_root} but on the root filesystem '
                             '(its disk is not mounted); mount that disk first or choose a target elsewhere')
        return None
    if mount.parent == repo.cfg.mount_root and mount.name in DISK_LABELS:
        return mount.name
    raise ValueError('Restore test target must be on the root filesystem or a managed backup disk')


def restore_destination(cfg, target):
    # Shared disk locks prevent unmount, not a concurrent backup of our own output.
    if not target.is_absolute() or not target.is_dir() or target.resolve(strict=True) != target:
        raise ValueError('Restore test needs a separate empty real directory')
    from offsite_tm_state import STAGE_DIR, STAGE_LABEL
    protected = [cfg.state, cfg.mount_root / STAGE_LABEL / STAGE_DIR,
                 *(cfg.mount_root / label / REPO_PATH for label in DISK_LABELS)]
    for source in cfg.sources().values():
        protected.extend(source.paths)
    if any(target.is_relative_to(path) or path.is_relative_to(target) for path in protected):
        raise ValueError('Restore test target overlaps a backup source, repository or state directory')
    if any(target.iterdir()):
        raise ValueError('Restore test needs a separate empty real directory')
    info = target.stat()
    return info.st_dev, info.st_ino


def restore_test(repo, receipt_id, include, target):
    target = Path(target)
    if not include.startswith('/') or '..' in include.split('/'):
        raise ValueError('Restore test needs an absolute snapshot path')
    original = restore_destination(repo.cfg, target)
    label = restore_disk(repo, target)

    def operation():
        if label:
            # Held from before the mount is re-verified until the restore ends,
            # so a drain of that disk stops this command first.
            repo.commands.locks.take(LockClass.DISK, label, exclusive=False)
        try:
            if label:
                if restore_disk(repo, target) != label:
                    raise RuntimeError('Restore test target moved to another filesystem')
                repo.exact_mount(label)
            repo.verify()
            receipt = read_receipt(repo, receipt_id)
            # Receipt reads can take minutes. Recheck after the round trips, even on root.
            if restore_disk(repo, target) != label or restore_destination(repo.cfg, target) != original:
                raise RuntimeError('Restore test target changed during verification')
            result = repo.restic('restore', receipt['snapshot'], '--target', target,
                                 '--include', include, '--verify', timeout=None)
            if not any(path.is_file() and not path.is_symlink() for path in target.rglob('*')):
                raise RuntimeError('Restore test produced no regular file; check the include path')
            return repo.redact(result)  # printed by the CLI, never parsed
        finally:
            if label:
                repo.commands.locks.close(LockClass.DISK, label)
    return evidence_operation(repo, 'restore-test', operation, receipt=receipt_id, include=include)
