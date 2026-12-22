"""Capture one gated Time Machine image, then copy without its gate or disk hold."""
from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
import re
import stat
import time

from backup_locks import LockClass, TIME_MACHINE
from offsite_config import HOST, INCOMPLETE_TAG, REPO_ID_PATTERN, TargetKind, TransportKind
from offsite_smb import COPY_STATS_INTERVAL
from offsite_repository import Interrupted
from offsite_run import backup_arguments
from offsite_samba import quiesced
from offsite_snapshot import mount_points
from offsite_tm_state import (CAPACITY_MESSAGE, STAGE_LABEL, StageCapacity, StagePhase, begin_stage,
                              capacity_fallback, load_stage, save_stage)
from time_machine_store import inventory


@contextmanager
def mounted_disk(backup, label):
    mounted = []
    backup.commands.allowed()
    backup.locks.take(LockClass.DISK, label, exclusive=False)
    stopping = False
    try:
        backup.commands.allowed()  # A drain can start between admission and the disk hold.
        backup.repo.mount_source(label, on_mount=mounted.append)
        yield
    except Interrupted:
        stopping = True
        raise
    finally:
        backup.locks.close(LockClass.DISK, label)
        if stopping or backup.commands.stop_cause():
            backup.deferred_releases.extend(mounted)
        else:
            for owned in mounted:
                backup.release(owned)


def bundle_identity(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or path.resolve(strict=True) != path:
        raise RuntimeError('Missing or unsafe Time Machine image directory')
    if any(Path(mount).is_relative_to(path) for mount in mount_points()):
        raise RuntimeError('Unexpected mount inside the Time Machine image')
    return info.st_dev, info.st_ino


def measured_bytes(path, device):
    files, _ = inventory(path)
    if any(row[0] != device for row in files.values()):
        raise RuntimeError('Unexpected filesystem in the Time Machine inventory')
    return sum(row[2] for row in files.values())


def capture_snapshot(backup, store, source):
    path = source.paths[0]
    identity = bundle_identity(path)
    mount = backup.cfg.mount_root / source.label
    if mount.stat().st_dev != identity[0]:
        raise RuntimeError('Time Machine image is outside its verified filesystem')
    attempt = backup.schedule_guard
    attempt.reserve_capture(backup.commands, path)
    captured_at = int(time.time())
    with quiesced(backup.repo, path) as source_guard:
        def guard():
            source_guard()
            if bundle_identity(path) != identity:
                raise RuntimeError('Time Machine image directory changed during capture')

        guard()
        logical = measured_bytes(path, identity[0])
        guard()
        try:
            store.check_capture(logical)
            args = backup_arguments(TIME_MACHINE, source, verbose=False)
            if store.stage.parent is not None:
                args.extend(('--parent', store.stage.parent))
            store.local(*args, '--', path, line=backup.progress, guard=guard, timeout=None)
            snapshot, tree = checked_snapshot(backup, store, path, logical, guard)
        except StageCapacity:
            # Refuse to classify a lost image/mount/handle guard as a space-only failure.
            guard()
            raise
        # quiesced checks the final inventory after this block. Do not seal on an
        # error from the check or from removing the gate.
    return replace(store.stage, phase=StagePhase.SEALED, snapshot=snapshot, tree=tree,
                   logical=logical, captured_at=captured_at)


def checked_snapshot(backup, store, path, logical, guard):
    summary = backup.summary
    short = summary.get('snapshot_id') if summary else None
    total = summary.get('total_bytes_processed') if summary else None
    if (backup.errors or not isinstance(short, str) or not re.fullmatch(r'[0-9a-f]{8,64}', short)
            or type(total) is not int or total <= 0 or logical != total):
        raise RuntimeError('Restic did not report a complete error-free Time Machine snapshot')
    rows = json.loads(store.local('snapshots', '--json', short, guard=guard))
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise RuntimeError('Cannot resolve exact local Time Machine snapshot')
    row = rows[0]
    snapshot, tree = row.get('id'), row.get('tree')
    tags = row.get('tags')
    if (not isinstance(snapshot, str) or not re.fullmatch(REPO_ID_PATTERN, snapshot)
            or not snapshot.startswith(short) or not isinstance(tree, str)
            or not re.fullmatch(REPO_ID_PATTERN, tree) or row.get('hostname') != HOST
            or row.get('paths') != [str(path)] or row.get('parent') != store.stage.parent
            or not isinstance(tags, list) or len(tags) != 2 or TIME_MACHINE not in tags
            or INCOMPLETE_TAG not in tags):
        raise RuntimeError('Unexpected local Time Machine snapshot metadata')
    return snapshot, tree


def staged_snapshot(backup, source):
    from offsite_tm_copy import copy_stage, publish_phase
    from offsite_tm_store import open_store

    repo, cfg, attempt = backup.repo, backup.cfg, backup.schedule_guard
    if (backup.state['target_kind'] != TargetKind.REMOTE or repo.transport_kind != TransportKind.SMB
            or source != cfg.sources()[TIME_MACHINE] or source.label == STAGE_LABEL):
        raise ValueError('Staging requires the scheduled SMB Time Machine source')
    backup.commands.allowed()
    stage = begin_stage(cfg, attempt.schedule, attempt.progress)
    if repo.label != stage.label or repo.marker['repo_id'] != stage.repo_id:
        raise ValueError('Time Machine checkpoint does not match the verified target')
    publish_phase(backup, stage)

    def heartbeat():
        # Inspecting or syncing thousands of packs can outlast a dashboard poll.
        # This is liveness, not evidence for the no-progress watchdog.
        if time.time() - backup.state['updated'] >= COPY_STATS_INTERVAL:
            backup.save()

    try:
        with mounted_disk(backup, STAGE_LABEL), open_store(repo, stage, heartbeat=heartbeat) as store:
            stage = store.stage
            if stage.phase == StagePhase.PREPARING:
                store.prepare()  # Maintenance must not hold the image or the gate.
                with mounted_disk(backup, source.label):
                    captured = capture_snapshot(backup, store, source)
                if backup.state.get('cleanup_errors'):
                    raise RuntimeError('Time Machine source release failed before sealing')
                # A repository-wide sync must not delay releasing the live image.
                store.sync()
                store.guard()
                stage = save_stage(cfg, captured)
                attempt.sealed()
            if stage.phase not in (StagePhase.SEALED, StagePhase.RECEIPTED):
                raise ValueError('Time Machine checkpoint is not ready to copy')
            backup.commands.allowed()
            store.heartbeat = None  # CopyProgress owns status updates from here.
            return copy_stage(backup, store, stage)
    except StageCapacity:
        backup.commands.allowed()
        # Initialization may already have durably published the local repository ID.
        # The copy path must never convert a sealed generation to legacy direct backup.
        current = load_stage(cfg)
        if (stage.phase != StagePhase.PREPARING or current is None or current.nonce != stage.nonce
                or backup.state.get('cleanup_errors')):
            raise
        capacity_fallback(cfg, current)
        raise StageCapacity(CAPACITY_MESSAGE) from None
