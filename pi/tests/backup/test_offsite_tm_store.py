"""Exercise the store boundary with real dirfds and disposable restic/mount doubles."""
from dataclasses import replace
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from backup_locks import LockClass, TIME_MACHINE
from offsite_config import Config, HOST, INCOMPLETE_TAG, SCHEMA
from offsite_repository import CommandFailed, Interrupted, LocalRepository
from offsite_tm_maintenance import FREE_RESERVE, GIB, LOGICAL_LIMIT, MARGIN, REPACK_HEADROOM, STORE_LIMIT
from offsite_tm_state import STAGE_DIR, STAGE_LABEL, Stage, StageCapacity, StagePhase, load_stage, save_stage
from offsite_tm_store import open_store, reset_stage

REMOTE = 'a' * 64
LOCAL = 'b' * 64
PARENT = 'c' * 64
SCRATCH = 'd' * 64
TREE = 'e' * 64
PACK = 'f' * 64
POLY = '25a9027140b5cd'


class StageCommands:
    def __init__(self, cfg, mount):
        self.cfg, self.mount = cfg, mount
        self.locks = self
        self.claims, self.calls, self.snapshots = set(), [], {}
        self.mounted = True
        self.wrong_device = self.stopped = self.break_prune = False
        self.break_init = None
        self.listing = None

    @property
    def local(self):
        return self.mount / STAGE_DIR / 'repo'

    def take(self, kind, label, *, exclusive):
        assert (kind, label) not in self.claims and kind == LockClass.DISK and not exclusive
        self.claims.add((kind, label))

    def close(self, kind, label):
        self.claims.remove((kind, label))

    def close_resources(self):
        self.claims.clear()

    def allowed(self):
        if self.stopped:
            raise Interrupted('park before continuing')

    def status(self, name, *args, **kwargs):
        assert (name, *args) == ('mounts', 'release', STAGE_LABEL)
        assert not self.claims
        self.mounted = False
        return 0

    def run(self, name, *args, **kwargs):
        self.allowed()
        if name == 'mounts':
            if args[0] == 'mount':
                assert (LockClass.DISK, STAGE_LABEL) in self.claims
                self.mounted = True
            return '/dev/stage-fixture\n'
        if name == 'findmnt':
            if args[0] == '--json':
                return json.dumps({'filesystems': [{'target': str(self.mount if self.mounted else self.mount.parent)}]})
            if '-M' in args:
                return '/dev/stage-fixture\n' if not self.wrong_device else '/dev/other\n'
            return str(self.mount) + '\n'
        assert name == 'restic'
        assert args[:1] == ('--repo',) and args[2:5] == ('--password-file', self.cfg.password, '--no-cache')
        fd = kwargs['stage_fd']
        assert args[1].parent == Path(f'/proc/self/fd/{fd}')
        local = self.local.parent / args[1].name
        assert os.fstat(fd).st_ino == local.parent.stat().st_ino
        kwargs['guard']()
        tail = args[5:]
        self.calls.append((tail, kwargs.copy()))
        if 'init' in tail:
            assert local.name.startswith('bootstrap.') and not self.local.exists()
            assert not (local / 'config').exists()
            for directory in ('data', 'index', 'keys', 'locks', 'snapshots'):
                (local / directory).mkdir(mode=0o700, exist_ok=True)
            if self.break_init == 'partial':
                (local / 'keys' / f'{TREE}-tmp-148619').write_bytes(b'partial key')
                (local / 'config-tmp-81224').write_bytes(b'partial config')
                raise Interrupted('init interrupted before config publication')
            (local / 'keys' / TREE).write_bytes(b'fixture key')
            (local / 'config').write_text(json.dumps({'id': LOCAL, 'chunker_polynomial': POLY}))
            if self.break_init == 'complete':
                raise Interrupted('init interrupted after config publication')
        elif tail == ('cat', 'config', '--no-lock'):
            return (local / 'config').read_text()
        elif tail == ('snapshots', '--json'):
            return json.dumps(list(self.snapshots.values()) if self.listing is None else self.listing)
        elif tail[0] == 'forget':
            for snap in tail[1:]:
                (self.local / 'snapshots' / snap).unlink()
                del self.snapshots[snap]
        elif tail[0] == 'prune':
            if self.break_prune:
                raise Interrupted('prune interrupted')
            if not self.snapshots:
                (self.local / 'data' / PACK[:2] / PACK).unlink(missing_ok=True)
        else:
            raise AssertionError(tail)
        return ''

    def put_snapshot(self, snap, **changes):
        row = {'id': snap, 'tree': TREE, 'hostname': HOST,
               'paths': list(map(str, self.cfg.sources()[TIME_MACHINE].paths)),
               'tags': [TIME_MACHINE, INCOMPLETE_TAG], **changes}
        (self.local / 'snapshots' / snap).write_text(json.dumps(row))
        self.snapshots[snap] = row

    def put_pack(self):
        shard = self.local / 'data' / PACK[:2]
        shard.mkdir(exist_ok=True)
        (shard / PACK).write_bytes(b'fixture stale pack')


class Remote(LocalRepository):
    verified = True
    path = 'rclone:fixture:'
    options = ('-o', 'rclone.program=fixture')
    rclone_env = {'RCLONE_CONFIG_FIXTURE_TYPE': 'local'}
    auth = None
    secrets = ('fixture-not-a-credential',)

    def __init__(self, cfg, commands):
        super().__init__(cfg, commands, 'NAS')
        self.path = type(self).path
        self.marker = {'repo_id': REMOTE}
        self.access = []
        self.polynomial = POLY

    def network_guard(self):
        self.commands.allowed()
        self.access.append('guard')

    def restic(self, *args, guard):
        assert args == ('cat', 'config')
        self.network_guard()
        guard()
        self.access.append(args)
        return json.dumps({'id': REMOTE, 'chunker_polynomial': self.polynomial})


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmp = Path(tmp.name).resolve()
        self.cfg = Config(borg=tmp / 'borg', ignition=tmp / 'ignition', mount_root=tmp,
                          state=tmp / 'state', password=tmp / 'password', owner=os.geteuid(), block_devices=False)
        self.cfg.state.mkdir(mode=0o700)
        self.cfg.password.write_text('a' * 48)
        self.cfg.password.chmod(0o600)
        self.mount = tmp / STAGE_LABEL
        self.mount.mkdir()
        self.root = self.mount / STAGE_DIR
        self.commands = StageCommands(self.cfg, self.mount)
        self.repo = Remote(self.cfg, self.commands)
        self.stage = save_stage(self.cfg, Stage(SCHEMA, 'NAS', REMOTE, 'a' * 32, StagePhase.PREPARING))
        self.available = 1350 * GIB
        self.free = self.available + 25 * GIB
        statvfs = patch('offsite_tm_maintenance.os.fstatvfs', side_effect=self.space)
        statvfs.start()
        self.addCleanup(statvfs.stop)

    def space(self, fd):
        os.fstat(fd)
        return SimpleNamespace(f_frsize=1, f_blocks=1500 * GIB, f_bfree=self.free, f_bavail=self.available)

    def provision(self):
        with open_store(self.repo, self.stage) as store:
            self.stage = store.stage

    def phase(self, phase, **changes):
        self.stage = save_stage(self.cfg, replace(self.stage, phase=phase, **changes))

    def actions(self):
        return [args for args, _ in self.commands.calls if args[0] in ('forget', 'prune')]

    def test_init_reads_verified_transport_and_retains_distinct_local_identity(self):
        self.provision()
        init, kwargs = self.commands.calls[0]
        self.assertEqual(init, (*self.repo.options, 'init', '--copy-chunker-params', '--from-repo', self.repo.path,
                                '--from-password-file', self.cfg.password))
        self.assertEqual(kwargs['rclone_env'], self.repo.rclone_env)
        self.assertEqual(kwargs['redact'], self.repo.secrets)
        self.assertNotIn(self.repo.secrets[0], init)
        self.assertEqual(load_stage(self.cfg).local_id, LOCAL)
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.assertFalse(self.commands.calls[1][1].get('rclone_env'))
        self.provision()
        self.assertEqual(sum('init' in argv for argv, _ in self.commands.calls), 1)
        self.repo.polynomial = '33'
        with self.assertRaisesRegex(RuntimeError, 'chunker does not match'):
            self.provision()
        self.assertEqual(self.actions(), [])

    def failed_init(self, phase):
        self.commands.break_init = phase
        with self.assertRaises(Interrupted):
            self.provision()
        self.commands.break_init = None
        self.assertIsNone(load_stage(self.cfg).local_id)
        self.assertFalse(self.commands.local.exists())
        return self.root / f'bootstrap.{self.stage.nonce}'

    def test_retry_after_interrupted_init_removes_only_never_used_metadata_then_reinitializes(self):
        scratch = self.failed_init('complete')
        self.assertTrue((scratch / 'config').is_file())
        self.provision()
        self.assertEqual(load_stage(self.cfg).local_id, LOCAL)
        self.assertFalse(scratch.exists())
        self.assertTrue((self.commands.local / 'config').is_file())
        self.assertEqual(sum('init' in argv for argv, _ in self.commands.calls), 2)
        self.assertEqual(self.actions(), [])

    def test_local_reset_after_partial_init_clears_only_recognized_init_metadata(self):
        scratch = self.failed_init('partial')
        self.assertTrue((scratch / 'config-tmp-81224').is_file())
        self.phase(StagePhase.RESETTING)
        self.repo.access.clear()
        reset_stage(self.cfg, self.commands, self.stage)
        self.assertEqual(list((scratch / 'keys').iterdir()), [])
        self.assertFalse((scratch / 'config-tmp-81224').exists())
        self.assertTrue((self.root / 'owner.json').exists())
        self.assertEqual(self.actions(), [])
        self.assertEqual(self.repo.access, [])
        self.assertEqual(self.commands.claims, set())

    def test_bootstrap_with_payload_or_foreign_objects_is_not_cleaned(self):
        scratch = self.failed_init('complete')
        for foreign in (scratch / 'snapshots' / SCRATCH, scratch / 'keys' / 'foreign-file'):
            with self.subTest(foreign=foreign):
                foreign.write_bytes(b'keep')
                with self.assertRaisesRegex(RuntimeError, 'Unexpected entry'):
                    self.provision()
                self.phase(StagePhase.RESETTING)
                with self.assertRaisesRegex(RuntimeError, 'Unexpected entry'):
                    reset_stage(self.cfg, self.commands, self.stage)
                self.assertEqual(foreign.read_bytes(), b'keep')
                self.assertTrue((scratch / 'config').exists())
                foreign.unlink()
                self.phase(StagePhase.PREPARING)
        self.assertEqual(self.actions(), [])

    def test_retry_publishes_journaled_bootstrap_without_reinitializing(self):
        with patch('offsite_tm_store.os.rename', side_effect=Interrupted('before publication')):
            with self.assertRaises(Interrupted):
                self.provision()
        self.stage = load_stage(self.cfg)
        self.assertEqual(self.stage.local_id, LOCAL)
        self.assertFalse(self.commands.local.exists())
        self.provision()
        self.assertTrue((self.commands.local / 'config').is_file())
        self.assertEqual(sum('init' in argv for argv, _ in self.commands.calls), 1)

    def test_reset_publishes_the_journaled_empty_bootstrap_without_remote_access(self):
        with patch('offsite_tm_store.os.rename', side_effect=Interrupted('before publication')):
            with self.assertRaises(Interrupted):
                self.provision()
        self.stage = load_stage(self.cfg)
        self.assertEqual(self.stage.local_id, LOCAL)
        self.phase(StagePhase.RESETTING)
        self.repo.access.clear()
        reset_stage(self.cfg, self.commands, self.stage)
        self.assertTrue((self.commands.local / 'config').is_file())
        self.assertEqual(self.repo.access, [])
        self.assertEqual(self.actions(), [])

    @unittest.skipUnless(sys.platform == 'linux' and os.environ.get('OFFSITE_RESTIC'),
                         'needs the Linux lane pinned restic and inherited /proc descriptor')
    def test_real_init_retry_accepts_the_cleaned_local_layout(self):
        restic = os.environ['OFFSITE_RESTIC']
        origin = self.mount / 'test-origin'
        base = [restic, '--repo', str(origin), '--password-file', str(self.cfg.password), '--no-cache']
        isolated = {'PATH': os.defpath, 'HOME': str(self.mount)}
        subprocess.run([*base, 'init'], check=True, capture_output=True, env=isolated)
        config = subprocess.check_output([*base, 'cat', 'config'], text=True, env=isolated)
        repo_id = json.loads(config)['id']
        self.stage = save_stage(self.cfg, replace(self.stage, repo_id=repo_id))
        self.repo.marker = {'repo_id': repo_id}
        self.repo.path = str(origin)
        self.repo.options, self.repo.rclone_env = (), None
        original = self.commands.run
        interrupt_first_init = True

        def command(name, *args, **kwargs):
            nonlocal interrupt_first_init
            if name != 'restic':
                return original(name, *args, **kwargs)
            kwargs['guard']()
            output = subprocess.check_output([restic, *map(str, args)], text=True, env=isolated,
                                             pass_fds=(kwargs['stage_fd'],))
            if 'init' in args and interrupt_first_init:
                interrupt_first_init = False
                raise Interrupted('fixture stop after restic init')
            return output

        def read_origin(*args, guard):
            self.assertEqual(args, ('cat', 'config'))
            guard()
            return config

        with patch.object(self.commands, 'run', side_effect=command), patch.object(self.repo, 'restic', read_origin):
            with self.assertRaises(Interrupted):
                self.provision()
            scratch = self.root / f'bootstrap.{self.stage.nonce}'
            self.assertTrue((scratch / 'config').is_file())
            self.provision()
        self.assertNotEqual(self.stage.local_id, repo_id)
        self.assertTrue((self.commands.local / 'config').is_file())
        self.assertFalse(scratch.exists())

    def test_cooperative_stop_after_mkdir_leaves_durable_root_marker_for_retry(self):
        original = os.mkdir

        def mkdir(name, mode=0o777, *, dir_fd=None):
            original(name, mode, dir_fd=dir_fd)
            if name == STAGE_DIR:
                self.commands.stopped = True

        with patch('offsite_tm_store.os.mkdir', side_effect=mkdir), self.assertRaises(Interrupted):
            self.provision()
        self.assertEqual([item.name for item in self.root.iterdir()], ['owner.json'])
        self.commands.stopped = False
        self.provision()
        self.assertEqual(load_stage(self.cfg).local_id, LOCAL)

    def test_unjournaled_final_repository_is_never_adopted_or_removed(self):
        scratch = self.failed_init('complete')
        scratch.rename(self.commands.local)
        with self.assertRaisesRegex(RuntimeError, 'unjournaled'):
            self.provision()
        self.phase(StagePhase.RESETTING)
        with self.assertRaisesRegex(RuntimeError, 'unjournaled'):
            reset_stage(self.cfg, self.commands, self.stage)
        self.assertTrue((self.commands.local / 'config').is_file())
        self.assertEqual(self.actions(), [])

    def test_stage_root_symlink_or_unmarked_root_is_never_adopted(self):
        foreign = self.mount / 'foreign'
        foreign.mkdir(mode=0o700)
        self.root.symlink_to(foreign, target_is_directory=True)
        with self.assertRaises(OSError):
            self.provision()
        self.root.unlink()
        self.root.mkdir(mode=0o700)
        with self.assertRaises(FileNotFoundError):
            self.provision()
        self.assertEqual(list(foreign.iterdir()), [])
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertFalse(self.commands.calls)

    def test_config_replacement_invalidates_an_open_store_even_with_the_same_contents(self):
        with open_store(self.repo, self.stage) as store:
            cfg = self.commands.local / 'config'
            replacement = self.root / 'same-config'
            replacement.write_bytes(cfg.read_bytes())
            replacement.replace(cfg)
            with self.assertRaisesRegex(RuntimeError, 'repository config changed'):
                store.prepare()
        self.assertEqual(self.actions(), [])

    def test_wrong_mount_or_nested_mount_refuses_even_when_space_is_low(self):
        self.available = self.free = GIB
        self.commands.wrong_device = True
        with self.assertRaisesRegex(RuntimeError, 'not mounted'):
            self.provision()
        self.commands.wrong_device = False
        with patch('offsite_tm_store.mount_points', return_value={str(self.root / 'repo' / 'data')}):
            with self.assertRaisesRegex(RuntimeError, 'Nested mount'):
                self.provision()
        self.assertFalse(self.root.exists())
        self.assertFalse(self.commands.calls)

    def test_guard_refuses_root_replacement_nonce_change_and_stop(self):
        with open_store(self.repo, self.stage) as store:
            self.stage = store.stage
            marker = self.root / 'owner.json'
            original = marker.read_bytes()
            marker.write_bytes(original.replace(b'a' * 32, b'0' * 32))
            with self.assertRaisesRegex(RuntimeError, 'marker does not match'):
                store.guard()
            marker.write_bytes(original)
            moved = self.root.with_name('moved')
            self.root.rename(moved)
            self.root.mkdir(mode=0o700)
            with self.assertRaisesRegex(RuntimeError, 'root changed'):
                store.guard()
            self.commands.stopped = True
            with self.assertRaises(Interrupted):
                store.guard()

    def test_unsafe_repository_entries_refuse_reset_before_any_destructive_command(self):
        self.provision()
        self.phase(StagePhase.RESETTING)
        outside = self.mount / 'foreign-file'
        outside.write_bytes(b'untouched')
        child = self.commands.local / 'snapshots' / SCRATCH
        for make in (lambda: child.symlink_to(outside), lambda: os.link(outside, child), lambda: os.mkfifo(child)):
            with self.subTest(make=make):
                make()
                with self.assertRaisesRegex(RuntimeError, 'Unsafe|Unexpected'):
                    reset_stage(self.cfg, self.commands, self.stage)
                child.unlink()
        self.assertEqual(outside.read_bytes(), b'untouched')
        self.assertEqual(self.actions(), [])

    def test_keeps_exact_parent_but_forgets_unsealed_snapshot_before_capture(self):
        self.provision()
        self.phase(StagePhase.PREPARING, parent=PARENT)
        self.commands.put_snapshot(PARENT)
        self.commands.put_snapshot(SCRATCH)
        with open_store(self.repo, self.stage) as store:
            store.prepare()
        self.assertEqual(self.actions(), [('forget', SCRATCH),
                                         ('prune', '--max-repack-size', '16G', '--max-unused', '5%')])
        self.assertEqual(set(self.commands.snapshots), {PARENT})

    def test_unknown_or_empty_listing_cannot_forget_anything(self):
        self.provision()
        self.commands.put_snapshot(SCRATCH, paths=['/some/other/backup'])
        for listing in (None, [], ['fake-row']):
            self.commands.listing = listing
            with self.subTest(listing=listing), open_store(self.repo, self.stage) as store:
                with self.assertRaisesRegex(RuntimeError, 'snapshot'):
                    store.prepare()
        self.assertEqual(self.actions(), [])
        self.assertTrue((self.commands.local / 'snapshots' / SCRATCH).is_file())

    def test_reset_local_only_retries_after_forget_and_preserves_private_shell(self):
        self.provision()
        self.commands.put_snapshot(SCRATCH)
        self.commands.put_pack()
        self.phase(StagePhase.RESETTING)
        self.repo.access.clear()
        self.commands.mounted = False
        self.commands.break_prune = True
        # Merely scoped to the confirmed store; resetting must work even with no payload room.
        self.free = self.available = 1
        with self.assertRaises(Interrupted):
            reset_stage(self.cfg, self.commands, self.stage)
        self.assertEqual(load_stage(self.cfg).phase, StagePhase.RESETTING)
        self.assertEqual(self.commands.claims, set())
        self.assertFalse(self.commands.mounted)
        self.commands.break_prune = False
        reset_stage(self.cfg, self.commands, self.stage)
        self.assertEqual(self.actions(), [('forget', SCRATCH),
                                         ('prune', '--max-repack-size', '0', '--max-unused', 'unlimited'),
                                         ('prune', '--max-repack-size', '0', '--max-unused', 'unlimited')])
        self.assertTrue((self.root / 'owner.json').exists())
        self.assertTrue((self.commands.local / 'config').exists())
        self.assertFalse((self.commands.local / 'data' / PACK[:2] / PACK).exists())
        self.assertFalse(self.repo.access)
        self.assertEqual(self.commands.claims, set())

    def test_reset_refuses_wrong_local_id_before_forget(self):
        self.provision()
        self.commands.put_snapshot(SCRATCH)
        self.phase(StagePhase.RESETTING, local_id=PARENT)
        with self.assertRaisesRegex(RuntimeError, 'repository ID does not match'):
            reset_stage(self.cfg, self.commands, self.stage)
        self.assertEqual(self.actions(), [])
        self.assertEqual(set(self.commands.snapshots), {SCRATCH})

    def test_numeric_refusal_before_init_can_reset_without_touching_foreign_data(self):
        foreign = self.mount / 'unrelated'
        foreign.write_bytes(b'keep')
        self.free = self.available = FREE_RESERVE + MARGIN - 1
        with self.assertRaises(StageCapacity):
            self.provision()
        self.assertFalse(self.root.exists())
        self.phase(StagePhase.RESETTING)
        reset_stage(self.cfg, self.commands, self.stage)
        self.assertEqual(foreign.read_bytes(), b'keep')
        self.assertEqual(self.commands.calls, [])

    def test_accepts_900_gib_then_checks_margin_and_consumption_during_capture(self):
        self.assertEqual(LOGICAL_LIMIT, 900 * GIB)
        with open_store(self.repo, self.stage) as store:
            store.prepare()
            store.check_capture(900 * GIB)
            with self.assertRaises(StageCapacity):
                store.check_capture(900 * GIB + 1)
            self.available = FREE_RESERVE + MARGIN + 900 * GIB - 1
            with self.assertRaises(StageCapacity):
                store.check_capture(900 * GIB)
            self.available = FREE_RESERVE + MARGIN
            self.free -= STORE_LIMIT
            with self.assertRaises(StageCapacity):
                store.guard()

    def test_repack_headroom_and_io_refusal_are_distinct(self):
        self.provision()
        self.commands.put_snapshot(SCRATCH)
        with open_store(self.repo, self.stage) as store:
            with patch('offsite_tm_maintenance.os.fstatvfs', side_effect=OSError(errno.EIO, 'fixture')):
                with self.assertRaises(OSError):
                    store.prepare()
            self.available = FREE_RESERVE + REPACK_HEADROOM + MARGIN - 1
            with self.assertRaises(StageCapacity):
                store.prepare()
        self.assertEqual(self.actions(), [])

    def test_capacity_never_refuses_a_pending_stage_even_in_the_same_open_store(self):
        with open_store(self.repo, self.stage) as store:
            self.stage = store.stage
            store.prepare()
            self.phase(StagePhase.SEALED, snapshot=SCRATCH, tree=TREE, logical=1, captured_at=1)
            self.free = self.available = 1
            store.guard()
        with open_store(self.repo, self.stage) as store:
            store.guard()
            with self.assertRaisesRegex(RuntimeError, 'not admitted'):
                store.prepare()
        self.assertEqual(self.actions(), [('prune', '--max-repack-size', '16G', '--max-unused', '5%')])

    def test_no_space_diagnostic_without_numerical_refusal_does_not_enable_fallback(self):
        with open_store(self.repo, self.stage) as store:
            store.prepare()
            exc = CommandFailed('fixture', '', category='no-space')
            original = self.commands.run

            def command(name, *args, **kwargs):
                if name == 'restic':
                    raise exc
                return original(name, *args, **kwargs)

            with patch.object(self.commands, 'run', side_effect=command), self.assertRaises(CommandFailed):
                store.local('backup')


if __name__ == '__main__':
    unittest.main()
