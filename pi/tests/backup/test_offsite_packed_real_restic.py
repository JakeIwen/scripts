"""Exercise the production restic backup argv, reader and packed progress together."""
from collections import Counter
import json
import os
import shlex
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from backup_admission import validated_descriptor
from offsite_config import Result
from offsite_locks import JOB, OffsiteLocks
from offsite_repository import Commands, LocalRepository, NOT_JSON
from offsite_run import Backup
from pi.tests.backup.offsite_fixtures import OffsiteFixture


class PackedRealResticTests(unittest.TestCase):
    def test_finished_item_packed_progress(self):
        restic = os.environ.get('OFFSITE_RESTIC')
        if sys.platform != 'linux' or not restic:
            reason = 'requires Linux and the pinned restic 0.19.1 (OFFSITE_RESTIC in the Linux test lane)'
            print(f'Skipped: {reason}', flush=True)  # The suite runner uses non-verbose unittest.
            self.skipTest(reason)

        fixture = OffsiteFixture()
        self.addCleanup(fixture.stack.close)
        prepared = fixture.prepare_replayed()
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        fixture.sources()
        source = fixture.cfg.sources()['movingparts']
        names = self.populate(source.paths[0])

        shim = fixture.bin / 'paced-restic'
        # Pace only the child, without changing production argv or progress FPS.
        shim.write_text(f'#!/bin/sh\nexec {shlex.quote(restic)} --limit-upload 1024 "$@"\n')
        shim.chmod(0o700)
        fixture.configure(commands={**fixture.cfg.commands, 'restic': str(shim)})
        admitted = validated_descriptor(fixture.job_fd, fixture.job_path, exclusive=True)
        locks = OffsiteLocks(JOB, admitted)
        self.addCleanup(locks.close_resources)
        repo = LocalRepository(fixture.cfg, Commands(fixture.cfg, locks, budget=55), fixture.label)
        with patch.dict(os.environ, fixture.env):
            self.init_repository(restic, repo)
            repo.hold_target()
            repo.mount_source(repo.label)
            self.check_progress(Backup(repo, ['movingparts']), source, names)

    @staticmethod
    def populate(directory):
        # A fresh repo and incompressible data keep the stream open well past
        # the third tick (5 s per tick), with many separate item completions.
        names = []
        for index in range(200):
            name = f'packed-progress-fixture-{index:03d}.bin'
            size = 1024 * 1024 if index < 24 else 1024
            (directory / name).write_bytes(os.urandom(size))
            names.append(name)
        return names

    def init_repository(self, restic, repo):
        env = {key: value for key, value in os.environ.items() if not key.startswith('RESTIC_')}
        version = subprocess.check_output([restic, 'version'], env=env, text=True, timeout=10)
        self.assertEqual(version.split()[:2], ['restic', '0.19.1'])
        subprocess.run([restic, '--repo', str(repo.path), '--password-file', str(repo.cfg.password),
                        '--no-cache', 'init'], env=env, check=True, capture_output=True, timeout=15)

    def check_progress(self, backup, source, names):
        counts = Counter()
        shapes = {}
        saved_totals = []
        example_items = {str(source.paths[0] / names[0]): 'file', str(source.paths[0]): 'directory'}
        status_path = backup.cfg.state / 'status.json'
        original_progress = backup.progress

        def observe(text, event):
            if event is NOT_JSON:
                counts['non-JSON'] += 1
            elif isinstance(event, dict):
                kind = event.get('message_type')
                counts[kind] += 1
                item = event.get('item')
                if kind == 'verbose_status' and isinstance(item, str):
                    item_kind = example_items.get(item.rstrip('/'))
                    if item_kind and item_kind not in shapes:
                        shapes[item_kind] = {key: type(value).__name__ for key, value in event.items()}
            original_progress(text, event)
            if isinstance(event, dict) and event.get('message_type') == 'status':
                saved_totals.append(self.read_total(status_path, names))

        backup.progress = observe
        started = time.monotonic()
        backup.run_source('movingparts', source)
        elapsed = time.monotonic() - started
        outcome = backup.state['sources']['movingparts']
        packed = self.read_total(status_path, names)
        summary_packed = (backup.summary or {}).get('data_added_packed')
        print(f'restic backup: {elapsed:.2f}s, status={counts["status"]}, '
              f'verbose_status={counts["verbose_status"]}, non-JSON={counts["non-JSON"]}, '
              f'packed={packed}, data_added_packed={summary_packed}', flush=True)
        for kind, shape in sorted(shapes.items()):
            print(f'verbose_status {kind} (values omitted): {json.dumps(shape, sort_keys=True)}', flush=True)

        self.assertEqual(outcome['result'], Result.OK, outcome.get('cause'))
        self.assertEqual(counts['non-JSON'], 0)
        self.assertGreaterEqual(counts['status'], 3)
        self.assertGreaterEqual(counts['verbose_status'], len(names))
        self.assertGreaterEqual(elapsed, 15)
        self.assertIs(type(packed), int)
        self.assertGreater(packed, 0)
        self.assertIs(type(summary_packed), int)
        self.assertLessEqual(packed, summary_packed)
        self.assertTrue(any(type(total) is int and 0 < total <= packed for total in saved_totals),
                        'no status event published a positive running packed total')
        self.assertEqual(outcome['newly_added_packed_bytes'], summary_packed)

    def read_total(self, status_path, names):
        text = status_path.read_text()
        self.assertFalse(any(name in text for name in names), 'status.json named a generated source file')
        return json.loads(text).get('packed_bytes_finished_items')


if __name__ == '__main__':
    unittest.main()
