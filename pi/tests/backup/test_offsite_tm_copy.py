"""Drive staged copy and real receipt code against disposable restic command doubles."""
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest

from backup_locks import TIME_MACHINE
from offsite_config import Config, HOST, INCOMPLETE_TAG, RECEIPT_TAG, SCHEMA, TmPhase, TransportKind
from offsite_remote import RemoteRepository
from offsite_repository import CommandFailed, Commands, Interrupted, parse_line, password
from offsite_smb import restic_options, SERVE_ARGS
from offsite_tm_copy import copy_stage
from offsite_tm_state import Stage, StagePhase, load_stage, save_stage

REPO, LOCAL, SNAPSHOT, TREE, DEST, RECEIPT = (char * 64 for char in 'abcdef')
CHUNKER = '3c8e22f65050a1'
LABEL = 'offline-test'
PRIVATE = 'private output must not persist'


def stats(value):
    return 'rclone: ' + json.dumps({'stats': {'bytes': value}, 'msg': PRIVATE})


class CopyFixture:
    def __init__(self, root):
        self.cfg = Config(borg=root / 'borg', ignition=root / 'ignition', state=root / 'state',
                          password=root / 'password', mount_root=root / 'mnt', owner=os.geteuid())
        self.cfg.state.mkdir(mode=0o700)
        password(self.cfg, create=True)
        self.calls, self.statuses, self.activity, self.events = [], [], [], []
        self.guard_checks = 0
        self.stopped = self.mount_moved = self.stop_after_copy = self.stop_at_receipt = False
        self.stream_process = False
        self.commands = SimpleNamespace(cfg=self.cfg, allowed=self.allowed, run=self.run)
        self.repo = RemoteRepository(self.cfg, self.commands, LABEL)
        self.repo.schedule = {'test': True}
        self.repo.transport_kind = TransportKind.SMB
        self.repo.marker = {'repo_id': REPO}
        self.repo.path = 'rclone::local:fixture'
        self.repo.options = tuple(restic_options(self.cfg.commands['rclone']))
        self.repo.rclone_env = {'RCLONE_CONFIG': ''}
        self.repo.network_guard = self.allowed  # No external probes or transfers.
        self.backup = SimpleNamespace(cfg=self.cfg, commands=self.commands, repo=self.repo, save=self.save, state={},
                                      schedule_guard=SimpleNamespace(copy_progress=self.activity.append))
        self.store = SimpleNamespace(local=self.local, guard=self.guard, path='/proc/self/fd/51/repo', fd=51)
        self.stage = save_stage(self.cfg, Stage(SCHEMA, LABEL, REPO, 'a' * 32, StagePhase.SEALED,
                                              local_id=LOCAL, snapshot=SNAPSHOT, tree=TREE, logical=2**28,
                                              captured_at=int(time.time()) - 9 * 86400))
        self.local_config = {'id': LOCAL, 'chunker_polynomial': CHUNKER}
        self.remote_config = {**self.local_config, 'id': REPO}
        self.local_snapshot = {'id': SNAPSHOT, 'tree': TREE, 'hostname': HOST,
                               'paths': [str(self.cfg.sources()[TIME_MACHINE].paths[0])],
                               'tags': [INCOMPLETE_TAG, TIME_MACHINE]}
        self.copied = {**self.local_snapshot, 'id': DEST, 'original': SNAPSHOT}
        self.destination_rows = []
        self.receipt = None

    def save(self):
        self.statuses.append(json.loads(json.dumps(self.backup.state)))

    def allowed(self):
        if self.stopped:
            raise Interrupted('Paused fixture')

    def guard(self):
        self.allowed()
        if self.mount_moved:
            raise RuntimeError('Private mount changed')
        self.guard_checks += 1

    def local(self, *args):
        self.guard()
        if args == ('snapshots', '--json', SNAPSHOT):
            return json.dumps([self.local_snapshot])
        assert args == ('cat', 'config'), args
        return json.dumps(self.local_config)

    def run(self, name, *argv, guard, **options):
        assert name == 'restic', name
        assert options['rclone_env'] == self.repo.rclone_env
        guard()
        assert self.guard_checks > 0
        args = argv[9:]
        self.calls.append(args)
        if args == ('cat', 'config'):
            return json.dumps(self.remote_config)
        if args[:2] == ('snapshots', '--json'):
            if args[-1] == 'latest':
                raise AssertionError('Restic latest is not a full identity')
            if args[-1] == RECEIPT or args[-1] == RECEIPT[:8]:
                return json.dumps([{'id': RECEIPT, 'hostname': HOST, 'tags': [RECEIPT_TAG]}])
            if len(args) > 3:
                return json.dumps(self.destination_rows)
            if args[-1] == DEST and len(self.destination_rows) == 1:
                return json.dumps(self.destination_rows)  # Also simulate a substituted row.
            return json.dumps([row for row in self.destination_rows if row.get('id') == args[-1]])
        if args[:1] == ('copy',):
            assert args == ('copy', '-v', '--from-repo', self.store.path, '--from-password-file',
                            self.cfg.password, '--compression', 'off', SNAPSHOT), args
            assert options['stage_fd'] == self.store.fd
            assert options['timeout'] is None
            assert argv[8].startswith('rclone.args=' + ' '.join(SERVE_ARGS) + ' ')
            assert '--stats 10s' in argv[8] and '--use-json-log' in argv[8]
            if self.stream_process:
                return self.run_stream(guard, options['line'])
            for text in self.events:
                guard()
                assert options['line'](text, parse_line(text)) is True
            self.destination_rows.append(self.copied)
            self.stopped = self.stop_after_copy
            return ''
        assert argv[8] == 'rclone.args=' + ' '.join(SERVE_ARGS), argv[8]
        if args[:1] == ('backup',):
            self.stopped = self.stop_at_receipt
            guard()
            self.receipt = json.loads(options['input_text'])
            return json.dumps({'message_type': 'summary', 'snapshot_id': RECEIPT[:8]})
        assert args[:2] == ('dump', RECEIPT), args
        return json.dumps(self.receipt)

    def run_stream(self, guard, line):
        # Exercise the real supervisor with a fixture process that emits restic/rclone-shaped lines.
        locks = SimpleNamespace(child_environment=lambda env, **kwargs: env, fds=lambda **kwargs: ())
        cfg = replace(self.cfg, commands={'restic': '/bin/sh'})
        return Commands(cfg, locks).run('restic', '-c', 'printf "%s\\n" "$@"; exit 1',
                                        'test-restic', *self.events, line=line, guard=guard)

    def copy(self, stage=None):
        return copy_stage(self.backup, self.store, stage or load_stage(self.cfg))

    def called(self, verb):
        return [args for args in self.calls if args[0] == verb]


class StagedCopyTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.f = CopyFixture(Path(tmp.name).resolve())

    def test_transport_only_reports_monotone_activity_after_copy_plan(self):
        f = self.f
        f.events = [stats(9999), 'copy 13 blobs with disk size 18.001 MiB in 3 packfiles',
                    stats(0), stats(True), stats(-2), stats(2**53), stats(2.5),
                    'rclone: {"stats":{"bytes":111,"bytes":112}}',
                    '{"stats":{"bytes":455}}', stats(20), stats(20), stats(19), stats(100)]
        result = f.copy()
        self.assertEqual(f.activity, [20, 100])
        status = f.backup.state
        self.assertEqual(status['tm_stage'], {'phase': TmPhase.RECEIPT, 'captured_at': f.stage.captured_at,
                                             'initial_missing_bytes': 18875416, 'attempt_missing_bytes': 18875416,
                                             'transfer_bytes': 100})
        self.assertEqual(status['bytes_done'], f.stage.logical)
        self.assertEqual(status['bytes_total'], f.stage.logical)
        self.assertIsNone(status['rate'])
        self.assertIsNone(status['eta'])
        self.assertNotIn(PRIVATE, json.dumps(f.statuses))
        self.assertIsNone(result['newly_added_packed_bytes'])
        self.assertEqual(f.receipt['snapshot'], DEST)
        self.assertEqual(f.receipt['captured_at'], f.stage.captured_at)
        self.assertGreater(f.receipt['completed'], f.stage.captured_at)
        self.assertEqual(load_stage(f.cfg).phase, StagePhase.RECEIPTED)

    def test_failed_copy_supervisor_keeps_category_but_no_raw_diagnostics(self):
        f = self.f
        f.stream_process = True
        f.events = ['copy 1 blobs with disk size 8 B in 1 packfiles', stats(4), PRIVATE + ': input/output error']
        with self.assertRaises(CommandFailed) as error:
            f.copy()
        self.assertEqual(f.activity, [4])
        self.assertEqual(error.exception.category, 'input-output-error')
        self.assertEqual(error.exception.output, '')
        self.assertNotIn(PRIVATE, str(error.exception))
        self.assertIsNone(load_stage(f.cfg).receipt)

    def test_copy_stop_does_not_publish_receipt_and_retry_skips_existing_snapshot(self):
        f = self.f
        f.stop_after_copy = True
        with self.assertRaises(Interrupted):
            f.copy()
        self.assertFalse(f.called('backup'))
        self.assertIsNone(load_stage(f.cfg).receipt)
        f.stop_after_copy = f.stopped = False
        result = f.copy()
        self.assertEqual((result['snapshot'], result['receipt']), (DEST, RECEIPT))
        self.assertEqual(len(f.called('copy')), 1)
        # Crash before scheduler success: re-read just the saved receipt.
        f.calls.clear()
        self.assertEqual(f.copy(), result)
        self.assertFalse(f.called('copy'))
        self.assertFalse(f.called('backup'))
        self.assertTrue(f.called('dump'))

    def test_pending_attempt_reuses_initial_estimate_with_new_attempt_estimate(self):
        f = self.f
        f.events = ['copy 13 blobs with disk size 18.000 MiB in 3 packfiles', stats(200)]
        f.stop_after_copy = True
        with self.assertRaises(Interrupted):
            f.copy()
        f.destination_rows.clear()  # Interrupted before the destination snapshot was durable.
        f.stop_after_copy = f.stopped = False
        f.events = ['  copy 7 blobs with disk size 1.707 KiB in 2 packfiles', stats(20)]
        f.copy()
        self.assertEqual(f.backup.state['tm_stage']['initial_missing_bytes'], 18 * 2**20)
        self.assertEqual(f.backup.state['tm_stage']['attempt_missing_bytes'], 1747)
        self.assertEqual(f.backup.state['tm_stage']['transfer_bytes'], 20)

    def test_stop_after_destination_pin_never_uses_another_snapshot(self):
        f = self.f
        f.stop_at_receipt = True
        with self.assertRaises(Interrupted):
            f.copy()
        self.assertEqual(load_stage(f.cfg).destination, DEST)
        self.assertIsNone(load_stage(f.cfg).receipt)
        f.stop_at_receipt = f.stopped = False
        f.destination_rows[0] = {**f.copied, 'id': '0' * 64}
        with self.assertRaisesRegex(RuntimeError, 'exact snapshot identity'):
            f.copy()
        self.assertIsNone(load_stage(f.cfg).receipt)
        self.assertEqual(len(f.called('backup')), 1)

    def test_prior_unrelated_latest_and_nonmatching_copy_are_not_adopted(self):
        f = self.f
        f.destination_rows.extend([{**f.copied, 'id': '1' * 64, 'original': '0' * 64},
                                   {**f.copied, 'id': '2' * 64, 'original': SNAPSHOT[:8]}])
        result = f.copy()
        self.assertEqual(f.called('copy')[0][-1], SNAPSHOT)
        self.assertEqual(result['snapshot'], DEST)

    def test_invalid_destination_metadata_cannot_publish_receipt(self):
        f = self.f
        for delta in ({'tree': '1' * 64}, {'hostname': 'not-our-host'}, {'paths': ['/elsewhere']},
                      {'tags': [TIME_MACHINE, TIME_MACHINE]}, {'id': DEST[:8]}):
            with self.subTest(delta=delta):
                f.destination_rows = [{**f.copied, **delta}]
                with self.assertRaisesRegex(ValueError, 'sealed Time Machine checkpoint'):
                    f.copy()
        f.destination_rows = [f.copied, {**f.copied, 'id': '1' * 64}]
        with self.assertRaisesRegex(ValueError, 'Ambiguous destination'):
            f.copy()
        self.assertFalse(f.called('copy'))
        self.assertFalse(f.called('backup'))

    def test_repository_identity_and_chunker_checks_precede_any_transfer(self):
        f = self.f
        for collection, key, wrong in ((f.local_config, 'id', REPO), (f.remote_config, 'id', LOCAL),
                                       (f.remote_config, 'chunker_polynomial', '5')):
            with self.subTest(key=key, wrong=wrong):
                old = collection[key]
                collection[key] = wrong
                with self.assertRaisesRegex((ValueError, RuntimeError), 'repository|chunker'):
                    f.copy()
                collection[key] = old
        f.local_snapshot['id'] = SNAPSHOT[:8]
        with self.assertRaisesRegex(ValueError, 'sealed Time Machine checkpoint'):
            f.copy()
        self.assertFalse(f.called('copy'))
        self.assertFalse(f.called('backup'))

    def test_stop_and_mount_failures_do_not_start_copy(self):
        f = self.f
        f.mount_moved = True
        with self.assertRaisesRegex(RuntimeError, 'mount changed'):
            f.copy()
        f.mount_moved = False
        f.stopped = True
        with self.assertRaises(Interrupted):
            f.copy()
        self.assertEqual(f.calls, [])

    def test_receipted_checkpoint_requires_the_original_matching_receipt(self):
        f = self.f
        f.copy()
        f.calls.clear()
        for field, value in (('snapshot', '9' * 64), ('logical_bytes_processed', 1),
                             ('captured_at', f.stage.captured_at + 1), ('newly_added_packed_bytes', 99)):
            with self.subTest(field=field):
                original = f.receipt[field]
                f.receipt[field] = value
                with self.assertRaises((ValueError, RuntimeError)):
                    f.copy()
                f.receipt[field] = original
        self.assertFalse(f.called('copy'))
        self.assertFalse(f.called('backup'))

    def test_future_checkpoint_cannot_start_a_copy(self):
        f = self.f
        with self.assertRaisesRegex(ValueError, 'sealed checkpoint'):
            f.copy(replace(f.stage, captured_at=int(time.time()) + 300))
        self.assertEqual(f.calls, [])
