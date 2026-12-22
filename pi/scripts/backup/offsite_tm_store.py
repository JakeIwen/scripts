"""Own, pin, and verify the private bigboi restic store for staged Time Machine."""
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import stat

from backup_locks import LockClass
from offsite_config import REPO_ID_PATTERN
from offsite_repository import CommandFailed, LocalRepository, block_device_number, password
from offsite_snapshot import mount_points
from offsite_tm_maintenance import (FILE_FLAGS, REPO_CONFIG_NAME, RepoWalk, Space, check_capture,
                                    clear_bootstrap, descriptor, identity, maintain, metadata_signature,
                                    require_entry)
from offsite_tm_state import STAGE_DIR, STAGE_LABEL, StagePhase, load_stage, save_stage

MARKER = 'owner.json'
REPO = 'repo'
ACTIVE_PHASES = (StagePhase.PREPARING, StagePhase.SEALED, StagePhase.RECEIPTED)


def marker_data(stage):
    return (json.dumps({'schema': stage.schema, 'label': stage.label, 'repo_id': stage.repo_id,
                        'nonce': stage.nonce}, sort_keys=True, separators=(',', ':')) + '\n').encode('ascii')


def names_within(fd, allowed):
    with os.scandir(fd) as entries:
        if any(entry.name not in allowed for entry in entries):
            raise RuntimeError('Unexpected entry in Time Machine staging root')


def repo_config(output):
    data = json.loads(output)
    if not isinstance(data, dict):
        raise RuntimeError('Invalid Time Machine staging repository config')
    repo_id, poly = data.get('id'), data.get('chunker_polynomial')
    if (not isinstance(repo_id, str) or not re.fullmatch(REPO_ID_PATTERN, repo_id)
            or not isinstance(poly, str) or not re.fullmatch(r'[0-9a-f]{1,16}', poly) or not int(poly, 16)):
        raise RuntimeError('Invalid Time Machine staging repository config')
    return repo_id, poly


def present(parent, name):
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


class Store:
    def __init__(self, repo, stage, stack):
        self.repo, self.stage, self.stack = repo, stage, stack
        self.cfg, self.commands = repo.cfg, repo.commands
        self.heartbeat = None
        self.mount = self.cfg.mount_root / STAGE_LABEL
        self.root = self.mount / STAGE_DIR
        self.mount_fd = stack.enter_context(descriptor(self.mount))
        self.boundary = identity(self.mount_fd)[0]
        self.fd = self.repo_fd = self.path = self.space = self._config_signature = None
        self.bootstrap = f'bootstrap.{stage.nonce}'
        self._repo_name = None

    @property
    def is_bootstrap(self):
        return self._repo_name == self.bootstrap

    def _checkpoint(self):
        current = load_stage(self.cfg)
        if current == self.stage:
            return current.phase
        # The same open store is passed to copy after the capture worker seals it.
        if (current is not None and self.stage.phase in ACTIVE_PHASES and self.stage.local_id is not None
                and current.phase in (StagePhase.SEALED, StagePhase.RECEIPTED)
                and current.local_id == self.stage.local_id and marker_data(current) == marker_data(self.stage)
                and (self.stage.snapshot is None or current.snapshot == self.stage.snapshot)):
            return current.phase
        raise RuntimeError('Time Machine checkpoint changed while the store was open')

    def _mount_guard(self):
        self.commands.allowed()
        device = self.repo.exact_mount(STAGE_LABEL)
        self.commands.allowed()
        if self.cfg.block_devices and block_device_number(device) != self.boundary[0]:
            raise RuntimeError('Time Machine staging mount is on an unexpected device')
        with descriptor(self.mount) as current:
            if identity(current) != identity(self.mount_fd):
                raise RuntimeError('Time Machine staging mount changed')
        root = str(self.root)
        if any(path == root or path.startswith(root + '/') for path in mount_points()):
            raise RuntimeError('Nested mount in Time Machine staging store')

    def _open_root(self, *, create):
        self._mount_guard()
        try:
            self.fd = self.stack.enter_context(descriptor(STAGE_DIR, parent=self.mount_fd))
        except FileNotFoundError:
            if not create:
                return
            # mkdir does not adopt a directory raced into place. If killed before the
            # marker becomes durable, the next attempt refuses the unmarked directory.
            Space(self.mount_fd, 0).require()
            self.commands.allowed()
            os.mkdir(STAGE_DIR, mode=0o700, dir_fd=self.mount_fd)
            self.fd = self.stack.enter_context(descriptor(STAGE_DIR, parent=self.mount_fd))
            self._write_marker()
        self.guard()

    def _write_marker(self):
        # No cancellable probe between mkdir and marker durability. The held
        # mount descriptor still bounds both writes; the full guard follows.
        require_entry(self.fd, self.boundary, self.cfg.owner, directory=True, private=True)
        names_within(self.fd, ())
        fd = os.open(MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=self.fd)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(marker_data(self.stage))
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(self.fd)
        os.fsync(self.mount_fd)

    def _open_repo(self, *, create=False):
        if self.fd is None:
            return
        published = present(self.fd, REPO)
        if published and self.stage.local_id is None:
            raise RuntimeError('Refusing to adopt an unjournaled Time Machine repository')
        name = REPO if published else self.bootstrap
        try:
            self.repo_fd = self.stack.enter_context(descriptor(name, parent=self.fd))
        except FileNotFoundError:
            if not create:
                return
            if self.stage.local_id is not None:
                raise RuntimeError('Confirmed Time Machine staging repository is missing')
            self.guard()
            os.mkdir(name, mode=0o700, dir_fd=self.fd)
            os.fsync(self.fd)
            self.repo_fd = self.stack.enter_context(descriptor(name, parent=self.fd))
        self._set_repo_name(name)
        self.guard()

    def _set_repo_name(self, name):
        self._repo_name = name
        self.path = Path(f'/proc/self/fd/{self.fd}') / name

    def publish_bootstrap(self):
        if not self.is_bootstrap or self.stage.local_id is None:
            raise RuntimeError('Time Machine bootstrap identity is not journaled')
        self.guard()
        if present(self.fd, REPO):
            raise RuntimeError('Time Machine staging publication target already exists')
        # Both names are in the same private directory under the same job lock.
        # A crash leaves either name, and neither is trusted without the saved ID.
        os.rename(self.bootstrap, REPO, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        self._set_repo_name(REPO)
        os.fsync(self.fd)
        self.guard()

    def guard(self):
        self._mount_guard()
        phase = self._checkpoint()
        if self.fd is not None:
            self._guard_root()
        if self.repo_fd is not None:
            self._guard_repo()
        if self.space is not None and phase == StagePhase.PREPARING:
            self.space.require()
        self.commands.allowed()
        if self.heartbeat is not None:
            self.heartbeat()

    def _guard_root(self):
        with descriptor(STAGE_DIR, parent=self.mount_fd) as current:
            require_entry(current, self.boundary, self.cfg.owner, directory=True, private=True)
            if identity(current) != identity(self.fd):
                raise RuntimeError('Time Machine staging root changed')
        names_within(self.fd, (MARKER, REPO, self.bootstrap))
        if present(self.fd, REPO) and present(self.fd, self.bootstrap):
            raise RuntimeError('Both published and bootstrap Time Machine repositories exist')
        wanted = marker_data(self.stage)
        info = os.stat(MARKER, dir_fd=self.fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError('Unsafe Time Machine staging marker')
        with descriptor(MARKER, FILE_FLAGS, parent=self.fd) as fd:
            entry = require_entry(fd, self.boundary, self.cfg.owner, directory=False, private=True)
            if (entry.st_ino != info.st_ino or entry.st_size != len(wanted)
                    or os.read(fd, len(wanted) + 1) != wanted):
                raise RuntimeError('Time Machine staging marker does not match checkpoint')

    def _guard_repo(self):
        with descriptor(self._repo_name, parent=self.fd) as current:
            require_entry(current, self.boundary, self.cfg.owner, directory=True, private=True)
            if identity(current) != identity(self.repo_fd):
                raise RuntimeError('Time Machine staging repository directory changed')
            if self._config_signature is not None and self._stat_config(current) != self._config_signature:
                raise RuntimeError('Time Machine staging repository config changed')

    @staticmethod
    def _stat_config(fd):
        return metadata_signature(os.stat(REPO_CONFIG_NAME, dir_fd=fd, follow_symlinks=False))

    def _read_local_config(self):
        # The tree walk established ownership and the config is immutable once
        # restic has initialized it. Detect replacement between destructive calls.
        self._config_signature = self._stat_config(self.repo_fd)
        return repo_config(self.local('cat', 'config', '--no-lock'))

    def local(self, *args, guard=None, **kwargs):
        """Run restic on the pinned local directory; no transport credentials enter its environment."""
        if self.repo_fd is None:
            raise RuntimeError('Time Machine staging repository has not been opened')

        def allowed():
            self.guard()
            if guard is not None:
                guard()

        allowed()
        try:
            output = self.commands.run('restic', '--repo', self.path, '--password-file', self.cfg.password,
                                       '--no-cache', *args, stage_fd=self.fd, guard=allowed, **kwargs)
        except CommandFailed as exc:
            if exc.category == 'no-space':
                self.guard()  # Only an independent numeric refusal can enable fallback.
            raise
        allowed()
        return output

    def _init(self, remote_polynomial):
        # No arbitrary from-repo path: only the parent-verified transport, using the
        # same options/auth/environment/redaction as ordinary remote restic commands.
        def allowed():
            self.repo.network_guard()
            self.guard()

        allowed()
        self.commands.run('restic', '--repo', self.path, '--password-file', self.cfg.password,
                          '--no-cache', *self.repo.options, 'init', '--copy-chunker-params',
                          '--from-repo', self.repo.path, '--from-password-file', self.cfg.password,
                          rest_auth=self.repo.auth, rclone_env=self.repo.rclone_env, redact=self.repo.secrets,
                          stage_fd=self.fd, guard=allowed)
        allowed()
        self._check_bootstrap(sync=True)
        actual_id, actual_poly = self._read_local_config()
        if actual_id == self.stage.repo_id or actual_poly != remote_polynomial:
            raise RuntimeError('Initialized Time Machine store does not match its intended identity')
        self.stage = save_stage(self.cfg, replace(self.stage, local_id=actual_id))
        self.publish_bootstrap()

    def _check_bootstrap(self, *, sync=False):
        checked = RepoWalk(self, bootstrap=True, sync=sync).run()
        if len(checked.bootstrap_files) != 2 or (REPO_CONFIG_NAME,) not in checked.bootstrap_files:
            raise RuntimeError('Incomplete journaled Time Machine bootstrap repository')
        if sync:
            os.fsync(self.fd)
            os.fsync(self.mount_fd)

    def verify_local(self):
        if self.stage.local_id is None:
            raise RuntimeError('Time Machine staging repository identity has not been journaled')
        if self.is_bootstrap:
            self._check_bootstrap()
        else:
            RepoWalk(self).run()
        password(self.cfg)
        actual_id, actual_poly = self._read_local_config()
        if actual_id != self.stage.local_id or actual_id == self.stage.repo_id:
            raise RuntimeError('Time Machine staging repository ID does not match checkpoint')
        return actual_poly

    def prepare(self):
        maintain(self)

    def check_capture(self, size):
        check_capture(self, size)

    def sync(self):
        checked = RepoWalk(self, sync=True).run()
        os.fsync(self.fd)
        os.fsync(self.mount_fd)
        # Re-measure actual allocations, including any writes hidden by allocations
        # reclaimed by another job. Pending copies/reset never refuse on capacity.
        if self._checkpoint() == StagePhase.PREPARING and self.stage.local_id is not None:
            self.space = Space(self.repo_fd, checked.bytes)
        self.guard()


def require_checkpoint(cfg, stage, phases):
    if stage.phase not in phases or load_stage(cfg) != stage:
        raise RuntimeError('Time Machine staging checkpoint is not admitted')


@contextmanager
def open_store(repo, stage, *, heartbeat=None):
    """Caller holds the stage disk lock and has verified the scheduled remote target."""
    require_checkpoint(repo.cfg, stage, ACTIVE_PHASES)
    if not repo.verified or repo.label != stage.label or repo.marker['repo_id'] != stage.repo_id:
        raise RuntimeError('Remote repository has not been verified for the Time Machine stage')
    with ExitStack() as stack:
        store = Store(repo, stage, stack)
        store.heartbeat = heartbeat
        new = stage.local_id is None
        store._open_root(create=new)
        store._open_repo()
        if store.repo_fd is None and not new:
            raise RuntimeError('Time Machine staging repository is missing')
        if new and store.repo_fd is not None:
            clear_bootstrap(store)
        local_poly = None if new else store.verify_local()
        remote_id, remote_poly = repo_config(repo.restic('cat', 'config', guard=store.guard))
        if remote_id != stage.repo_id:
            raise RuntimeError('Remote chunker config does not match the verified Time Machine stage target')
        if new:
            Space(store.fd, 0).require()
            if store.repo_fd is None:
                store._open_repo(create=True)
            store._init(remote_poly)
        elif local_poly != remote_poly:
            raise RuntimeError('Time Machine staging chunker does not match the remote repository')
        elif store.is_bootstrap:
            store.publish_bootstrap()
        yield store


def reset_stage(cfg, commands, stage):
    """Prune only the confirmed local store; the caller owns parking, policy and RESETTING."""
    require_checkpoint(cfg, stage, (StagePhase.RESETTING,))
    repo = LocalRepository(cfg, commands, STAGE_LABEL)
    commands.allowed()
    commands.locks.take(LockClass.DISK, STAGE_LABEL, exclusive=False)
    mounted = []
    try:
        commands.allowed()
        repo.mount_source(STAGE_LABEL, on_mount=mounted.append)
        with ExitStack() as stack:
            store = Store(repo, stage, stack)
            store._open_root(create=False)
            store._open_repo()
            store.guard()
            if store.repo_fd is None:
                if stage.local_id is not None:
                    raise RuntimeError('Confirmed Time Machine staging repository is missing')
                return  # Numeric refusal before init can leave no root or only the marker.
            if stage.local_id is None:
                clear_bootstrap(store)
            else:
                store.verify_local()
                if store.is_bootstrap:
                    # The ID was durable, and the checked bootstrap has no payload.
                    # Keep the verified empty shell at its normal name for re-enable.
                    store.publish_bootstrap()
                else:
                    maintain(store, reset=True)
                    store.sync()
    finally:
        commands.locks.close(LockClass.DISK, STAGE_LABEL)
        if mounted:
            repo.release(STAGE_LABEL)
