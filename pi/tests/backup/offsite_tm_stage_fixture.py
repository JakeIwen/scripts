"""Real pinned restic, inherited stage FD and local append-only rclone (no DSM)."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import random
import shutil
import sys
import time
import unittest
from unittest.mock import patch

from backup_admission import HeldDescriptor
from backup_lock_fixtures import temporary_registry
from backup_locks import LockClass, TIME_MACHINE, lock_path, open_lock, try_flock
from offsite_config import Config, JOB_KIND, SCHEMA, TransportKind
from offsite_locks import JOB, OffsiteLocks, operation_policy
from offsite_receipts import read_receipt
from offsite_remote import RemoteRepository
from offsite_repository import Commands, Interrupted, durable_json
from offsite_schedule import run_attempt
from offsite_schedule_state import SCHEDULE, load_progress
from offsite_smb import check_rclone_version, restic_options
from offsite_tm_maintenance import INITIAL_PID_NAMESPACE
from offsite_tm_state import ENABLED, STAGE_LABEL

RESTIC = os.environ.get('OFFSITE_RESTIC')
RCLONE = os.environ.get('OFFSITE_RCLONE')
requires_host_pid_namespace = unittest.skipUnless(
    sys.platform == 'linux' and os.stat('/proc/self/ns/pid').st_ino == INITIAL_PID_NAMESPACE,
    'local stage lock recovery needs Linux fdinfo and the initial PID namespace')


class FixtureCommands(Commands):
    """The host mount and Samba command boundaries have no access to live devices."""

    def __init__(self, fixture, locks):
        super().__init__(fixture.cfg, locks, budget=180)
        self.fx = fixture

    def execute(self, name, *args, accept, **kwargs):
        if name == 'restic':
            result = super().execute(name, *args, accept=accept, **kwargs)
            if 'backup' in args and kwargs.get('stage_fd') is not None and self.fx.change_during_capture:
                # After real restic has written the snapshot, before the final Samba inventory.
                self.fx.changed.write_bytes(b'changed during capture')
            return result
        if not kwargs.get('cleanup'):
            self.allowed()
        if name == 'findmnt':
            return 0, self.findmnt(args)
        if name == 'mounts':
            command, label = args
            if command == 'resolve':
                return 0, self.fx.devices[label]
            if command == 'mount':
                self.fx.events.append(('mount', label))
                self.fx.mounted.add(label)
            elif command == 'release':
                self.fx.events.append(('release', label))
                self.fx.mounted.remove(label)
                if self.fx.ignite_on_release and label == self.fx.bundle.parent.name:
                    self.cfg.ignition.touch()
            else:
                raise AssertionError((name, args))
            return 0, ''
        if name == 'smbstatus':
            self.fx.events.append(('handles', None))
            handles = {'1': {'service_path': str(self.fx.bundle.parent), 'filename': self.fx.bundle.name}}
            return 0, json.dumps({'open_files': handles if self.fx.handles_busy else {}, 'tcons': {}})
        if name == 'samba' and args == ('close', self.fx.bundle.parent.name):
            if self.fx.ignite_during_capture:
                self.cfg.ignition.touch()
            return 0, ''
        if name == 'notify':
            self.fx.events.append(('notify', None))
            return 0, ''
        raise AssertionError((name, args))

    def findmnt(self, args):
        mounts = {str(self.cfg.mount_root / label): self.fx.devices[label] for label in self.fx.mounted}
        if args[:2] == ('--json', '--list'):
            return json.dumps({'filesystems': [{'target': '/', 'source': '/dev/root'}, *(
                {'target': target, 'source': dev} for target, dev in mounts.items())]})
        if args[:2] == ('-rn', '-M'):
            if self.fx.wrong_mount and Path(args[2]).name == STAGE_LABEL:
                return '/dev/fixture-wrong'
            return mounts.get(str(args[2]), '')
        if args[:2] == ('-rn', '-S'):
            return '\n'.join(target for target, dev in mounts.items() if dev == args[2])
        raise AssertionError(args)


class FixtureRemote(RemoteRepository):
    def __init__(self, fixture, commands):
        super().__init__(fixture.cfg, commands, fixture.label, registering=not fixture.marker)
        self.fx = fixture
        self.transport_kind = TransportKind.SMB
        self.marker = fixture.marker
        self.path = 'rclone::alias:'
        self.options = tuple(restic_options(commands.cfg.commands['rclone']))
        self.rclone_env = {'RCLONE_CONFIG': '', 'RCLONE_ALIAS_REMOTE': str(fixture.destination)}
        self.operation = None

    def restic(self, *args, **kwargs):
        before, self.operation = self.operation, args
        try:
            return super().restic(*args, **kwargs)
        finally:
            self.operation = before

    def network_guard(self):
        self.commands.allowed()
        op = self.operation or ()
        if op and op[0] == 'copy':
            self.fx.copy_ids.add(op[-1])
            self.assert_released()
            if self.fx.interrupt_copy:
                raise Interrupted('Remote admission refused [after-identity-verification:route:exit]')
        if op and op[0] == 'dump' and self.fx.interrupt_readback:
            self.assert_released()
            raise Interrupted('Remote admission refused [after-identity-verification:route:exit]')

    def assert_released(self):
        fx = self.fx
        assert not self.cfg.drain.exists(), 'the image gate is still present during copy/readback'
        assert fx.bundle.parent.name not in fx.mounted, 'source mount was not released'
        assert (LockClass.DISK, fx.bundle.parent.name) not in self.commands.locks.resources
        assert (LockClass.DISK, STAGE_LABEL) in self.commands.locks.resources


@unittest.skipUnless(sys.platform == 'linux' and RESTIC and RCLONE,
                     'requires Linux /proc and pinned OFFSITE_RESTIC/OFFSITE_RCLONE from the Linux test lane')
class StagedTimeMachineCase(unittest.TestCase):
    def setUp(self):
        self.registry = self.enterContext(temporary_registry())
        root = self.registry.root
        self.label, self.destination = 'FixtureNAS', root / 'remote'
        self.destination.mkdir()
        state, drain = root / 'state', root / 'drain' / 'mbp2tbkup'
        state.mkdir(mode=0o700)
        drain.parent.mkdir(mode=0o700)
        password = root / 'test-password'
        password.write_text('fixture password only; not used outside the temporary repository\n')
        password.chmod(0o600)
        # Production reaps by the frozen rclone executable path. Never use a shared
        # executable path for these parallel cases or the reaper can stop a sibling.
        rclone = str(shutil.copy2(RCLONE, root / 'rclone-private'))
        self.cfg = Config(borg=root / 'unused', ignition=root / 'ignition', state=state, password=password,
                          drain=drain, mount_root=root / 'mnt', commands={'restic': RESTIC, 'rclone': rclone},
                          owner=os.getuid(), block_devices=False)
        self.bundle = self.cfg.sources()[TIME_MACHINE].paths[0]
        self.bundle.mkdir(parents=True)
        (self.cfg.mount_root / STAGE_LABEL).mkdir()
        self.changed = self.bundle / 'changed.band'
        self.changed.write_bytes(b'original generation')
        # Restore and estimates prove real remote objects, not just policy or status records.
        (self.bundle / 'reused.band').write_bytes(random.Random(7).randbytes(4 * 1024 * 1024))
        (self.bundle / 'lock').write_text('never back up this file')
        self.devices = {label: '/dev/fixture-' + label for label in (STAGE_LABEL, self.bundle.parent.name)}
        self.events, self.mounted, self.copy_ids = [], set(), set()
        self.handles_busy = self.wrong_mount = self.interrupt_copy = self.interrupt_readback = False
        self.change_during_capture = self.ignite_during_capture = self.ignite_on_release = False
        # The lane has a small virtual disk. Lower only the build-time reserve/repack
        # budgets here; allocation, statvfs, descriptor pins and prune are production code.
        self.enterContext(patch.multiple('offsite_tm_maintenance', FREE_RESERVE=1024**2,
                                         REPACK_GIB=1, REPACK_HEADROOM=1024**3))
        check_rclone_version(RCLONE)
        fd = open_lock(lock_path(LockClass.JOB, JOB_KIND))
        self.addCleanup(os.close, fd)
        try_flock(fd, True)
        st = os.fstat(fd)
        self.job = HeldDescriptor(fd, lock_path(LockClass.JOB, JOB_KIND), st.st_dev, st.st_ino)
        self.marker = None
        repo = self.repository()
        repo.restic('init')
        repo_id = json.loads(repo.restic('cat', 'config'))['id']
        self.marker = {'repo_id': repo_id}
        binding = {'schema': SCHEMA, 'label': self.label, 'repo_id': repo_id}
        self.schedule = {**binding, 'enabled': True, 'enabled_at': int(time.time()), 'ssid': 'test'}
        durable_json(state / ENABLED, binding)
        durable_json(state / SCHEDULE, self.schedule)
        self.enterContext(patch('offsite_schedule.cloud_blocker', return_value=None))

    def repository(self):
        locks = OffsiteLocks(JOB, self.job)
        self.addCleanup(locks.close_resources)
        return FixtureRemote(self, FixtureCommands(self, locks))

    def attempt(self):
        repo = self.repository()
        repo.require_unlimited(self.schedule)
        repo.commands.locks.hold_policy_locks(operation_policy('scheduled', True))
        with redirect_stdout(io.StringIO()):
            run_attempt(repo, TIME_MACHINE, self.schedule, self.progress, None)
        return json.loads((self.cfg.state / 'status.json').read_text())

    @property
    def progress(self):
        return load_progress(self.cfg, self.schedule)

    def outcome(self, status):
        return status['sources'][TIME_MACHINE]

    def restore(self, receipt, name, expected):
        repo = self.repository()
        repo.verify()
        actual = read_receipt(repo, receipt)
        target = self.registry.root / name
        target.mkdir()
        repo.restic('restore', actual['snapshot'], '--target', target, '--verify')
        restored = target / self.bundle.relative_to('/')
        self.assertEqual((restored / self.changed.name).read_bytes(), expected)
        self.assertFalse((restored / 'lock').exists())
        return actual

    def assert_no_capture_activity(self):
        self.assertNotIn(('mount', self.bundle.parent.name), self.events)
        self.assertNotIn(('handles', None), self.events)
        self.assertFalse(self.cfg.drain.exists())
