"""Disposable filesystem and PATH commands; reuse the existing lock registry.

Mutating commands run as production does: a real `offsite_snapshot.py create`
copies the closure from a fixture live tree, and the worker then imports only
from its lane's snapshot while it holds the job lock (prepare-disk: the legacy lock on
fd 9). The fake commands stand in for devices, restic and the mount helper.
"""
import atexit
from contextlib import ExitStack
from dataclasses import asdict, replace
import fcntl
import functools
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import subprocess
import sys
import tempfile
import unittest

from backup_admission import HeldDescriptor
import backup_locks
from offsite_config import COMMANDS, FROZEN_IMPLEMENTATION, JOB_KIND, RESTIC_INSTALLER, Config, MARKER
from pi.tests.backup.backup_lock_fixtures import temporary_registry


REPO_SCRIPTS = Path(__file__).resolve().parents[2] / 'scripts'
# Command doubles skip site (-S): none needs it, and a test starts dozens of them.
FAKE_SHEBANG = '#!' + sys.executable + ' -S\n'
LIVE_COMMANDS = ('status', 'dashboard', 'rates', 'pause', 'resume', 'configure-smb',
                 'schedule-ready', 'schedule-condition')
READER_COMMANDS = ('receipts', 'restore-test')
# offsite_backup.sh freezes the remote transport only for the exact --remote flag or a remote-only command.
REMOTE_COMMANDS = (*READER_COMMANDS, 'init-remote', 'resume-run', 'scheduled')
PROLOGUE = '''
import os, sys
from contextlib import nullcontext
from unittest.mock import patch
# Production descriptor numbers: prepare-disk's legacy lock is fd 9.
for pair in filter(None, os.environ.pop('OFFSITE_FIXTURE_FDS', '').split(',')):
    source, target = map(int, pair.split(':'))
    os.dup2(source, target)
    os.close(source)
# Darwin has no /proc fdinfo. All command/record behavior remains real; the
# Linux-only tests separately exercise the unchanged kernel admission check.
context = patch('backup_locks.require_held') if sys.platform != 'linux' else nullcontext()
'''
SNAPSHOT_BOOTSTRAP = PROLOGUE + '''
import json
from pathlib import Path
import offsite_snapshot
fixture = Path(os.environ.get('OFFSITE_FIXTURE', '/nonexistent'))
installed = json.loads(fixture.read_text()).get('installed_rclone') if fixture.is_file() else None
# Shared-folder fixtures freeze the rclone double instead of /usr/local/bin/rclone.
rclone = patch('offsite_snapshot.INSTALLED_RCLONE', installed) if installed else nullcontext()
with context, rclone:
    raise SystemExit(offsite_snapshot.main(sys.argv[1:]))
'''
BOOTSTRAP = PROLOGUE + '''
import json
from pathlib import Path
from types import SimpleNamespace
from offsite_config import Config
from offsite_backup import main
v=json.loads(Path(os.environ['OFFSITE_CONFIG']).read_text())
for k in ('state','password','mount_root','by_id','drain','ignition','borg'):
    v[k]=Path(v[k])
v['code_root']=Path(os.environ['OFFSITE_CODE_ROOT']) if os.environ.get('OFFSITE_CODE_ROOT') else None
cfg=Config(**v)
fixture=json.loads(Path(os.environ['OFFSITE_FIXTURE']).read_text())
if fixture.get('snapshot_commands') and cfg.code_root:
    # Run these helpers from the snapshot, as production does, instead of PATH fakes.
    from offsite_config import command_paths
    from offsite_remote import remote_commands
    paths={**command_paths(cfg.code_root), **remote_commands(cfg.code_root)}
    cfg.commands.update({name: paths[name] for name in fixture['snapshot_commands']})
clock=nullcontext()
if 'sample_times' in fixture:
    ticks=iter(fixture['sample_times'])
    clock=patch('upload_speed_log.time', SimpleNamespace(time=lambda: next(ticks)))
# A real OSError shape: errno, strerror and a file name that must never be recorded.
history_write=(patch('offsite_dashboard.durable_json', side_effect=OSError(5, 'fixture history write failed', '/private/history-name'))
               if fixture.get('history_write_failure') else nullcontext())
# The OOM fallback policy is a constant; tests flip it here rather than in the source.
excluded=(patch('offsite_locks.EXCLUDED_LOCAL_JOBS', tuple(fixture['excluded_local_jobs']))
          if 'excluded_local_jobs' in fixture else nullcontext())
# configure-smb-run checks the installed rclone that later runs freeze; here, the double.
installed=(patch('offsite_remote_init.INSTALLED_RCLONE', fixture['installed_rclone'])
           if fixture.get('installed_rclone') else nullcontext())
# Device commands model mounts with real directories on the fixture filesystem.
# Substitute only the /dev-node probe; the pinned mount's fstat remains real.
block_device=patch('offsite_repository.block_device_number', return_value=cfg.mount_root.stat().st_dev)
with context:
    with clock, history_write, excluded, installed, block_device:
        raise SystemExit(main(sys.argv[1:], config=cfg))
'''


# The code under test lowers RLIMIT_CORE for good (hard limit too) before it reads a credential, which
# would also lower the test process's own and leave later probes nothing to start from. In-process
# calls are therefore no-ops here; forked children (the preexec_fn path) and fresh interpreters still
# get the real call, and tests that patch resource.setrlimit replace this wrapper while they run.
_TEST_PID = os.getpid()
_real_setrlimit = resource.setrlimit


def _setrlimit_sparing_the_test_process(which, limits):
    if which != resource.RLIMIT_CORE or os.getpid() != _TEST_PID:
        _real_setrlimit(which, limits)


resource.setrlimit = _setrlimit_sparing_the_test_process
# A fresh process whose RLIMIT_CORE starts nonzero runs `body` (with `cfg` in scope) and reports
# [before, after]. Patching setrlimit in-process would not show a credential reader that never calls it.
CORE_PROBE = '''
import json, os, resource
from pathlib import Path
from offsite_config import Config
v = json.loads(Path(os.environ['OFFSITE_CONFIG']).read_text())
for k in ('state', 'password', 'mount_root', 'by_id', 'drain', 'ignition', 'borg'):
    v[k] = Path(v[k])
v['code_root'] = None
cfg = Config(**v)
hard = resource.getrlimit(resource.RLIMIT_CORE)[1]
resource.setrlimit(resource.RLIMIT_CORE, (hard, hard))
before = resource.getrlimit(resource.RLIMIT_CORE)
'''
CORE_REPORT = "\nprint(json.dumps([before, resource.getrlimit(resource.RLIMIT_CORE)]))\n"


def core_limits_after(config_file, body, env=None):
    """(before, after) RLIMIT_CORE of a fresh process around `body`; skips where core dumps cannot be enabled."""
    result = subprocess.run([sys.executable, '-B', '-c', CORE_PROBE + body + CORE_REPORT],
                            env={**os.environ, 'OFFSITE_CONFIG': str(config_file), **(env or {})},
                            text=True, capture_output=True, timeout=60)
    if result.returncode:
        raise AssertionError('core probe failed: ' + result.stderr)
    before, after = (tuple(value) for value in json.loads(result.stdout.splitlines()[-1]))
    if before[0] == 0:
        raise unittest.SkipTest('RLIMIT_CORE hard limit is already 0 here, so the probe cannot start nonzero')
    return before, after


@functools.cache
def command_double(source):
    """One read-only executable per test process for a double's source; fixtures hard-link it per name.

    macOS assesses each newly written executable on its first exec (about 70 ms
    measured, more under the parallel suite), so fresh per-fixture copies paid
    that for every command name in every test. A hard link shares the assessed
    inode yet keeps the name's own path in argv[0]. Read-only, so a test that
    rewrote a double in place would fail instead of leaking into later tests.
    """
    directory = Path(tempfile.mkdtemp(prefix='offsite-doubles-'))
    atexit.register(shutil.rmtree, directory, ignore_errors=True)
    path = directory / 'command'
    path.write_text(FAKE_SHEBANG + source)
    path.chmod(0o555)
    return path


def high_descriptor(fd):
    # Keep fixture descriptors clear of the production numbers 9 and 10.
    moved = fcntl.fcntl(fd, fcntl.F_DUPFD, 200)
    os.close(fd)
    return moved


_RECORDED = {}


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class OffsiteFixture:
    # An upper bound only: each mutating command also starts the snapshot CLI,
    # and the Pi runs these beside real backups.
    command_timeout = 120
    label = 'FORT-MPLS-5TB'

    def __init__(self):
        self.stack = ExitStack()
        self.registry = self.stack.enter_context(temporary_registry())
        self.root = self.registry.root.resolve()
        self.fd = self.hold(self.registry.legacy)
        self.job_path = backup_locks.lock_path(backup_locks.LockClass.JOB, JOB_KIND)
        self.job_fd = self.hold(self.job_path)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        fake = command_double(Path(__file__).with_name('offsite_fake_command.py').read_text())
        for name in COMMANDS:
            os.link(fake, self.bin / ('fake-' + name))
        for directory in ('mnt', 'by-id', 'drain', 'state', 'password'):
            (self.root / directory).mkdir(mode=0o700)
        self.cfg = Config(state=self.root / 'state', password=self.root / 'password' / 'secret',
                          mount_root=self.root / 'mnt', by_id=self.root / 'by-id',
                          drain=self.root / 'drain' / 'mbp2tbkup', ignition=self.root / 'ignition',
                          borg=self.root / 'mnt' / 'bigboi' / 'borg' / 'vanpi-encrypted',
                          owner=os.getuid(), block_devices=False,
                          commands={name: 'fake-' + name for name in COMMANDS})
        self.live = self.root / 'live'
        self.build_live_tree(self.live)
        self.device = self.root / 'target'
        self.device.touch()
        self.link = self.cfg.by_id / 'usb-borrowed'
        self.link.symlink_to(self.device)
        self.fixture = self.root / 'fixture.json'
        self.config_file = self.root / 'config.json'
        self.write_config()
        self.state = self.initial_state()
        self.save()
        self.env = {**os.environ, **self.registry.environment, 'OFFSITE_FIXTURE': str(self.fixture),
                    'OFFSITE_CONFIG': str(self.config_file), 'PATH': str(self.bin) + os.pathsep + os.environ['PATH']}

    def hold(self, path, exclusive=True):
        fd = high_descriptor(os.open(path, os.O_RDONLY))
        self.stack.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        return fd

    def build_live_tree(self, live):
        """The checkout's frozen closure plus a restic pin naming the fake restic."""
        for relative in FROZEN_IMPLEMENTATION:
            (live / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_SCRIPTS / relative, live / relative)
        restic = self.bin / 'fake-restic'
        (live / RESTIC_INSTALLER).write_text(f'version=0.19.1\nbinary_sha={sha256(restic)}\ntarget={restic}\n')

    def write_config(self):
        self.config_file.write_text(json.dumps(asdict(self.cfg), default=str))

    def configure(self, **changes):
        self.cfg = replace(self.cfg, **changes)
        self.write_config()

    def initial_state(self):
        root = self.root / 'root-device'
        root.touch()
        disk = {'name': str(self.device), 'type': 'disk', 'model': 'Borrowed USB drive',
                'serial': 'SERIAL123', 'size': 3_000_000_000_000, 'tran': 'usb',
                'ro': False, 'label': None, 'partlabel': None, 'fstype': None,
                'mountpoints': [None], 'maj:min': '8:16', 'children': []}
        boot = {'name': str(root), 'type': 'disk', 'serial': 'ROOT', 'mountpoints': ['/']}
        return {'disks': [boot, disk], 'mounts': {'/': str(root)}, 'mount_root': str(self.cfg.mount_root),
                'policy': ['bigboi', 'movingparts', 'EXFAT512', 'mbp2tbkup', 'hdd1tb', 'hotspare-a', 'hotspare-b'],
                'offsite': [self.label]}

    def save(self):
        self.fixture.write_text(json.dumps(self.state))

    def reload(self):
        self.state = json.loads(self.fixture.read_text())

    def snapshot(self, live=None, remote=False, *, kind=JOB_KIND, job_fd=None):
        """Run the real snapshot CLI with the fixture lane held, as the launcher does."""
        live = self.live if live is None else live
        job_fd = self.job_fd if job_fd is None else job_fd
        environment = {**self.env, 'PYTHONPATH': str(live / 'backup'), 'OFFSITE_STATE_ROOT': str(self.cfg.state),
                       'VANPI_BACKUP_JOB_KIND': kind, 'VANPI_BACKUP_JOB_LOCK_FD': str(job_fd)}
        request = ['create', '--remote'] if remote else ['create']
        result = subprocess.run([sys.executable, '-B', '-c', SNAPSHOT_BOOTSTRAP, *request], cwd=self.root,
                                env=environment, pass_fds=(job_fd,), text=True, capture_output=True,
                                timeout=self.command_timeout)
        if result.returncode:
            raise AssertionError('snapshot create failed: ' + result.stderr)
        return Path(result.stdout.strip())

    def start(self, *args, code=BOOTSTRAP, env=None, extra_fds=(), stdin=None):
        """Start one CLI command; env entries override the production-like metadata."""
        environment = dict(self.env)
        with ExitStack() as reader:
            if args[0] in LIVE_COMMANDS:
                descriptors = ()
            elif args[0] == 'prepare-disk':
                descriptors = (self.fd,)
                environment['OFFSITE_FIXTURE_FDS'] = f'{self.fd}:9'
            else:
                kind, path, fd = self.worker_job(args[0], reader)
                remote = args[0] in REMOTE_COMMANDS or (args[0] in ('backup', 'check') and '--remote' in args[1:])
                snapshot = self.snapshot(remote=remote, kind=kind, job_fd=fd)
                descriptors = (fd,)
                # Only the snapshot is importable, so a closure miss fails the run.
                environment.update(OFFSITE_CODE_ROOT=str(snapshot), PYTHONPATH=str(snapshot / 'backup'),
                                   VANPI_BACKUP_JOB_KIND=kind, VANPI_BACKUP_JOB_LOCK_FD=str(fd),
                                   VANPI_BACKUP_JOB_LOCK_PATH=str(path))
            environment.update(env or {})
            return subprocess.Popen([sys.executable, '-B', '-c', code, *args], cwd=self.root,
                                    env=environment, pass_fds=(*descriptors, *extra_fds), text=True,
                                    stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def worker_job(self, operation, reader):
        if operation not in READER_COMMANDS:
            return JOB_KIND, self.job_path, self.job_fd
        kind = backup_locks.OFFSITE_READ
        path = backup_locks.lock_path(backup_locks.LockClass.JOB, kind)
        fd = high_descriptor(backup_locks.open_lock(path))
        reader.callback(os.close, fd)
        backup_locks.try_flock(fd, exclusive=True)
        return kind, path, fd

    def run(self, *args, input_text=None, **kwargs):
        """Run one CLI command to completion; input_text, when given, is its whole stdin."""
        process = self.start(*args, stdin=subprocess.PIPE if input_text is not None else None, **kwargs)
        try:
            out, err = process.communicate(input_text, timeout=self.command_timeout)
        except BaseException:
            process.terminate()
            try:
                process.communicate(timeout=45)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            raise
        return subprocess.CompletedProcess(process.args, process.returncode, out, err)

    PREPARE_ARGS = ('--priority', '10', '--erase-confirm', 'SERIAL123')

    def prepare(self):
        """Run prepare-disk for real: tests of its checks (descriptor, admission, refusals) need the process."""
        return self.run('prepare-disk', '--device', str(self.link), '--label', self.label, *self.PREPARE_ARGS)

    def prepare_replayed(self):
        """prepare-disk as setup for other tests; replays an identical fixture's earlier run (see run_replayed).

        The replay key covers files only, not held locks, so never use it where prepare-disk's own checks
        are what the test is about.
        """
        return self.run_replayed('prepare-disk', '--device', str(self.link), '--label', self.label,
                                 *self.PREPARE_ARGS)

    def run_replayed(self, *args):
        """`run`, but a successful command replays from a recording of an identical fixture's earlier run.

        Only for setup steps whose effect is the files they leave: the replay does not start the command, so
        it cannot show process behavior (locks, signals, env) and runs no code under test.
        """
        before = self.tree_snapshot()
        key = self.replay_key(args, before)
        recorded = _RECORDED.get(key)
        if recorded:
            return self.replay(recorded)
        result = self.run(*args)
        if result.returncode == 0:
            _RECORDED[key] = self.record_delta(before, result)
        return result

    # A fresh fixture's prepare-disk costs about 35 command doubles (1.5 s) and every test pays it in setUp;
    # a remote backup's key derivations cost seconds more.
    # The key is the whole pre-run tree (config, fixture state, remote.json) plus the arguments, so a test
    # that tweaked anything first misses the cache and runs the real command.
    SNAPSHOT_SKIP = ('registry', 'legacy.lock', 'bin', 'live')

    def tokens(self):
        # Longest first: the unresolved temp path can be a suffix of the resolved one.
        return ((str(self.root), '@ROOT@'), (str(self.registry.root), '@RAW@'))

    def normalized(self, data):
        text = data.decode(errors='surrogateescape')
        for real, token in self.tokens():
            text = text.replace(real, token)
        return text

    def restored(self, text):
        for real, token in self.tokens():
            text = text.replace(token, real)
        return text.encode(errors='surrogateescape')

    def tree_snapshot(self):
        rows = {}
        for directory, names, files in os.walk(self.root):
            relative = Path(directory).relative_to(self.root)
            if relative.parts[:1] and relative.parts[0] in self.SNAPSHOT_SKIP:
                names[:] = []
                continue
            if relative == Path('.'):
                names[:] = [name for name in names if name not in self.SNAPSHOT_SKIP]
                files = [name for name in files if name not in self.SNAPSHOT_SKIP]
            for name in [*names, *files]:
                path = Path(directory, name)
                key = str(path.relative_to(self.root))
                info = path.lstat()
                if path.is_symlink():
                    rows[key] = ('link', 0, self.normalized(os.fsencode(os.readlink(path))))
                elif path.is_dir():
                    rows[key] = ('dir', info.st_mode & 0o7777, '')
                else:
                    rows[key] = ('file', info.st_mode & 0o7777, self.normalized(path.read_bytes()))
        return rows

    def replay_key(self, args, before):
        # The environment is a function of the root (normalized away), so the tree and arguments decide.
        return hashlib.sha256(json.dumps([type(self).__qualname__, [self.normalized(arg.encode()) for arg in args], before],
                                         sort_keys=True).encode()).hexdigest()

    def record_delta(self, before, result):
        after = self.tree_snapshot()
        changed = {key: row for key, row in after.items() if before.get(key) != row}
        return {'changed': changed, 'removed': sorted(set(before) - set(after)),
                'stdout': self.normalized(result.stdout.encode()), 'stderr': self.normalized(result.stderr.encode())}

    def replay(self, recorded):
        for key in sorted(recorded['removed'], reverse=True):
            path = self.root / key
            path.unlink() if path.is_symlink() or path.is_file() else shutil.rmtree(path)
        for key, (kind, mode, content) in sorted(recorded['changed'].items()):
            path = self.root / key
            if kind == 'dir':
                path.mkdir(exist_ok=True)
            else:
                path.unlink(missing_ok=True)
                if kind == 'link':
                    path.symlink_to(os.fsdecode(self.restored(content)))
                    continue
                path.write_bytes(self.restored(content))
            if kind != 'link':
                path.chmod(mode)
        return subprocess.CompletedProcess(('replayed',), 0, self.restored(recorded['stdout']).decode(),
                                           self.restored(recorded['stderr']).decode())

    def sources(self):
        self.reload()
        for source in self.cfg.sources().values():
            mount = self.cfg.mount_root / source.label
            device = self.root / source.label
            device.touch()
            mount.mkdir(exist_ok=True)
            self.state['disks'].append({'name': str(device), 'type': 'disk', 'label': source.label,
                                        'mountpoints': [str(mount)]})
            self.state['mounts'][str(mount)] = str(device)
            for path in source.paths:
                path.mkdir(parents=True, exist_ok=True)
                (path / 'sample').write_text('content')
        self.save()

    def executions(self):
        path = self.root / 'executions.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def calls(self):
        path = self.root / 'commands.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def marker(self):
        return json.loads((self.cfg.mount_root / self.label / MARKER).read_text())

    def locks(self):
        """An in-process admission over the fixture's job hold, for library-level tests."""
        from offsite_locks import JOB, OffsiteLocks
        info = os.fstat(self.job_fd)
        return OffsiteLocks(JOB, HeldDescriptor(self.job_fd, self.job_path, info.st_dev, info.st_ino))

    def snapshots(self, *, kind=JOB_KIND):
        from offsite_snapshot import lane_directory
        code = lane_directory(self.cfg.state, kind)
        return sorted(code.iterdir()) if code.exists() else []

    def close(self):
        self.stack.close()
