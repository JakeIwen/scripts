"""Bounded space accounting and local-only retention for the pinned Time Machine store."""
from contextlib import contextmanager
import json
import os
import re
import stat
import sys
import time

from backup_locks import TIME_MACHINE
from offsite_config import GUARD_SECONDS, HOST, INCOMPLETE_TAG, REPO_ID_PATTERN
from offsite_tm_state import CAPACITY_MESSAGE, StageCapacity, StagePhase

GIB = 1024**3
LOGICAL_LIMIT = 900 * GIB
STORE_LIMIT = 980 * GIB
FREE_RESERVE = 200 * GIB
MARGIN = 2 * GIB
REPACK_GIB = 16
REPACK_HEADROOM = REPACK_GIB * GIB
# 980 GiB at restic's default pack size is about 63k packs. Bound an unexpected
# object population independently of the allocated-byte limit (e.g. tiny files).
WALK_LIMIT = 262_144
GUARD_EVERY = 128
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
OBJECT_ID = re.compile(REPO_ID_PATTERN)
REPO_CONFIG_NAME = 'config'
OBJECT_DIRS = frozenset({'index', 'keys', 'locks', 'snapshots'})
HEX_SHARD = re.compile(r'[0-9a-f]{2}')
BOOTSTRAP_BYTE_LIMIT = 64 * 1024
BOOTSTRAP_FILES_LIMIT = 4
# Restic's local backend publishes config and the initial key by atomic rename.
BOOTSTRAP_TEMP_SUFFIX = r'-tmp-[0-9]{1,20}'
CONFIG_TEMP = re.compile(REPO_CONFIG_NAME + BOOTSTRAP_TEMP_SUFFIX)
KEY_TEMP = re.compile(REPO_ID_PATTERN + BOOTSTRAP_TEMP_SUFFIX)


@contextmanager
def descriptor(name, flags=DIR_FLAGS, *, parent=None):
    fd = os.open(name, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def identity(fd):
    """A bind mount can preserve st_dev and st_ino, but not the opened mount ID."""
    info = os.fstat(fd)
    if sys.platform == 'linux':
        with open(f'/proc/self/fdinfo/{fd}', encoding='ascii') as stream:
            ids = [line.split()[1] for line in stream if line.startswith('mnt_id:')]
        if len(ids) != 1 or not ids[0].isdecimal():
            raise RuntimeError('Cannot prove Time Machine stage mount identity')
        mount = int(ids[0])
    else:
        mount = None  # Mac fixtures exercise st_dev and inode; production is Linux.
    return (info.st_dev, mount), info.st_ino


def require_entry(fd, boundary, owner, *, directory, private=False):
    info = os.fstat(fd)
    check_mode = stat.S_ISDIR if directory else stat.S_ISREG
    if (identity(fd)[0] != boundary or info.st_uid != owner or not check_mode(info.st_mode)
            or info.st_mode & 0o022 or (not directory and info.st_nlink != 1)
            or (private and stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600))):
        raise RuntimeError('Unsafe Time Machine staging entry')
    return info


def entry_kind(path, is_directory):
    # Restic 0.19.1 local default layout. A non-repository file is not ours to prune.
    if not path:
        return is_directory
    if len(path) == 1:
        return path[0] in OBJECT_DIRS | {'data'} if is_directory else path[0] == REPO_CONFIG_NAME
    if path[0] == 'data' and len(path) == 2:
        return is_directory and bool(HEX_SHARD.fullmatch(path[1]))
    if is_directory or not OBJECT_ID.fullmatch(path[-1]):
        return False
    return ((path[0] in OBJECT_DIRS and len(path) == 2)
            or (path[0] == 'data' and len(path) == 3 and path[-1].startswith(path[1])))


def bootstrap_kind(path, is_directory, *, incomplete):
    if is_directory:
        return entry_kind(path, True)
    if len(path) == 1:
        return path[0] == REPO_CONFIG_NAME or (incomplete and bool(CONFIG_TEMP.fullmatch(path[0])))
    return (len(path) == 2 and path[0] == 'keys'
            and (bool(OBJECT_ID.fullmatch(path[1])) or (incomplete and bool(KEY_TEMP.fullmatch(path[1])))))


def metadata_signature(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink, info.st_size, info.st_ctime_ns


class RepoWalk:
    """Prove ownership and layout without letting a mounted child or symlink redirect I/O."""

    def __init__(self, store, *, sync=False, bootstrap=False, incomplete=False):
        self.store = store
        self.sync, self.bootstrap, self.incomplete = sync, bootstrap, incomplete
        self.bytes = self.count = self.packs = 0
        self.snapshots = set()
        self.bootstrap_files = {}

    def run(self):
        self.store.guard()
        self.next_guard = time.monotonic() + GUARD_SECONDS
        self.directory(self.store.repo_fd, ())
        self.store.guard()
        return self

    def directory(self, fd, path):
        self.record(fd, path, directory=True)
        with os.scandir(fd) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                is_dir = stat.S_ISDIR(info.st_mode)
                child = (*path, entry.name)
                accepted = (bootstrap_kind(child, is_dir, incomplete=self.incomplete) if self.bootstrap
                            else entry_kind(child, is_dir))
                if (not is_dir and not stat.S_ISREG(info.st_mode)) or not accepted:
                    raise RuntimeError('Unexpected entry in Time Machine staging repository')
                with descriptor(entry.name, DIR_FLAGS if is_dir else FILE_FLAGS, parent=fd) as opened:
                    opened_info = os.fstat(opened)
                    if (opened_info.st_dev, opened_info.st_ino) != (info.st_dev, info.st_ino):
                        raise RuntimeError('Time Machine staging entry changed during inspection')
                    if is_dir:
                        self.directory(opened, child)
                    else:
                        self.record(opened, child, directory=False)
        if self.sync:
            os.fsync(fd)

    def record(self, fd, path, *, directory):
        self.count += 1
        if self.count > WALK_LIMIT:
            raise RuntimeError('Time Machine staging repository exceeds object inspection limit')
        if self.count % GUARD_EVERY == 0:
            # Retain per-object mount-ID checks and frequent stop checks without
            # starting three mount probes per 128 packs on a warm directory walk.
            self.store.commands.allowed()
            if time.monotonic() >= self.next_guard:
                self.store.guard()
                self.next_guard = time.monotonic() + GUARD_SECONDS
        info = require_entry(fd, self.store.boundary, self.store.cfg.owner, directory=directory)
        self.bytes += info.st_blocks * 512
        if self.bootstrap and not directory:
            if info.st_size > BOOTSTRAP_BYTE_LIMIT or len(self.bootstrap_files) >= BOOTSTRAP_FILES_LIMIT:
                raise RuntimeError('Unexpected Time Machine bootstrap metadata size or count')
            self.bootstrap_files[path] = metadata_signature(info)
        if len(path) == 2 and path[0] == 'snapshots':
            self.snapshots.add(path[1])
        if len(path) == 3 and path[0] == 'data':
            self.packs += 1
        if self.sync and not directory:
            os.fsync(fd)


def clear_bootstrap(store):
    """Erase only uncommitted init metadata after checking the entire nonce-owned tree."""
    if not store.is_bootstrap or store.stage.local_id is not None:
        raise RuntimeError('Refusing to clear a published Time Machine staging repository')
    checked = RepoWalk(store, bootstrap=True, incomplete=True).run()
    # No directory (or pack/index/snapshot) is deleted. Restic init accepts its
    # pre-existing empty layout directories, including after interrupted cleanup.
    for path, expected in sorted(checked.bootstrap_files.items()):
        store.guard()
        if len(path) == 1:
            remove_bootstrap_file(store, store.repo_fd, path[0], expected)
        else:
            with descriptor('keys', parent=store.repo_fd) as fd:
                require_entry(fd, store.boundary, store.cfg.owner, directory=True)
                remove_bootstrap_file(store, fd, path[1], expected)
    store.guard()
    if RepoWalk(store, bootstrap=True, incomplete=True).run().bootstrap_files:
        raise RuntimeError('Unexpected metadata appeared during Time Machine bootstrap cleanup')


def remove_bootstrap_file(store, parent, name, expected):
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or metadata_signature(info) != expected:
        raise RuntimeError('Time Machine bootstrap entry changed before removal')
    with descriptor(name, FILE_FLAGS, parent=parent) as fd:
        opened = require_entry(fd, store.boundary, store.cfg.owner, directory=False)
        if metadata_signature(opened) != expected:
            raise RuntimeError('Time Machine bootstrap entry changed before removal')
        store.commands.allowed()
        os.unlink(name, dir_fd=parent)
    os.fsync(parent)


class Space:
    def __init__(self, fd, allocated):
        self.fd, self.allocated = fd, allocated
        _, self.start_free = self.free_bytes()
        self.peak_delta = 0

    def free_bytes(self):
        stats = os.fstatvfs(self.fd)
        if not (0 <= stats.f_bavail <= stats.f_bfree <= stats.f_blocks) or stats.f_frsize <= 0:
            raise RuntimeError('Cannot measure Time Machine staging space')
        # bavail leaves the filesystem's reserved blocks alone even for this root worker.
        return stats.f_bavail * stats.f_frsize, stats.f_bfree * stats.f_frsize

    def require(self, growth=0):
        available, free = self.free_bytes()
        # Mirror activity counts conservatively against us until the next actual walk.
        self.peak_delta = max(self.peak_delta, self.start_free - free)
        need = growth + MARGIN
        if available < FREE_RESERVE + need or self.allocated + self.peak_delta + need > STORE_LIMIT:
            raise StageCapacity(CAPACITY_MESSAGE)


def snapshots(store, expected):
    """Match the unfiltered CLI listing to the checked physical snapshot ID set."""
    rows = json.loads(store.local('snapshots', '--json'))
    paths = list(map(str, store.cfg.sources()[TIME_MACHINE].paths))
    result = set()
    if not isinstance(rows, list) or len(rows) > 2:
        raise RuntimeError('Invalid Time Machine stage snapshot inventory')
    for row in rows:
        if not _valid_snapshot(row, paths) or row['id'] in result:
            raise RuntimeError('Invalid Time Machine stage snapshot metadata')
        result.add(row['id'])
    if result != expected:
        raise RuntimeError('Time Machine stage snapshot inventory disagrees with the store')
    return result


def _valid_snapshot(row, paths):
    if not isinstance(row, dict):
        return False
    tags = row.get('tags')
    return (row.get('hostname') == HOST and row.get('paths') == paths
            and isinstance(tags, list) and len(tags) == 2 and TIME_MACHINE in tags and INCOMPLETE_TAG in tags
            and all(isinstance(row.get(key), str) and OBJECT_ID.fullmatch(row[key]) for key in ('id', 'tree')))


def maintain(store, *, reset=False):
    stage = store.stage
    if stage.phase != (StagePhase.RESETTING if reset else StagePhase.PREPARING):
        raise RuntimeError('Time Machine stage maintenance is not admitted in this phase')
    checked = RepoWalk(store).run()
    ids = snapshots(store, checked.snapshots)
    keep = None if reset else stage.parent
    if keep is not None and keep not in ids:
        raise RuntimeError('Retained Time Machine stage parent is absent')
    if not reset:
        # Prune may need both its old packs and up to 16 GiB of replacement packs.
        store.space = Space(store.repo_fd, checked.bytes)
        store.space.require(REPACK_HEADROOM)
    obsolete = sorted(ids - {keep})
    if obsolete:
        store.local('forget', *obsolete, timeout=None)
    remaining = set() if keep is None else {keep}
    snapshots(store, remaining)
    store.local('prune', '--max-repack-size', '0' if reset else f'{REPACK_GIB}G',
                '--max-unused', 'unlimited' if reset else '5%', timeout=None)
    verified = RepoWalk(store).run()
    snapshots(store, verified.snapshots)
    if verified.snapshots != remaining:
        raise RuntimeError('Time Machine stage retention did not keep the exact requested snapshots')
    if reset and verified.packs:
        raise RuntimeError('Time Machine staging reset did not empty the local payload')
    if not reset:
        store.space = Space(store.repo_fd, verified.bytes)
        store.space.require()


def check_capture(store, size):
    if store.stage.phase != StagePhase.PREPARING or store.space is None:
        raise RuntimeError('Time Machine staging store was not prepared for capture')
    if type(size) is not int or size < 0:
        raise RuntimeError('Cannot measure Time Machine capture size')
    store.guard()
    if size > LOGICAL_LIMIT:
        raise StageCapacity(CAPACITY_MESSAGE)
    # No parent means this capture must fit in full, including for restarted attempts.
    growth = size if store.stage.parent is None else min(size, REPACK_HEADROOM)
    store.space.require(growth)
