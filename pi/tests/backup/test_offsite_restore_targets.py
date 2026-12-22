"""A reader must not feed its output back into an upload or follow a replaced target."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from offsite_config import Config, REPO_PATH
from offsite_receipts import restore_test
from offsite_tm_state import STAGE_DIR, STAGE_LABEL


class RestoreDestinationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name).resolve()
        self.cfg = Config(borg=root / 'mnt/bigboi/borg/vanpi-encrypted', state=root / 'state',
                          mount_root=root / 'mnt', ignition=root / 'ignition', owner=os.geteuid())
        self.repo = SimpleNamespace(cfg=self.cfg, label='test', marker=None, verify=lambda: None,
                                    commands=SimpleNamespace(run=lambda *args: '/'),
                                    restic=lambda *args, **kwargs: self.fail('unsafe restore started'))

    def restore(self, target):
        restore_test(self.repo, 'a' * 64, '/sample', target)

    def test_missing_target_is_refused_without_printing_its_path(self):
        target = self.root / 'missing'
        with self.assertRaisesRegex(ValueError, 'empty real directory') as error:
            self.restore(target)
        self.assertNotIn(str(target), str(error.exception))
        self.assertFalse(target.exists())

    def test_empty_directories_under_live_paths_are_not_scratch_space(self):
        paths = [self.cfg.state, self.cfg.mount_root / 'FORT-MPLS-5TB' / REPO_PATH,
                 self.cfg.mount_root / STAGE_LABEL / STAGE_DIR]
        for source in self.cfg.sources().values():
            paths.extend(source.paths)
        for path in paths:
            with self.subTest(path=path):
                target = path / 'scratch'
                target.mkdir(parents=True)
                with self.assertRaisesRegex(ValueError, 'overlaps'):
                    self.restore(target)
                self.assertEqual(list(target.iterdir()), [])

    def test_empty_future_ancestor_of_repository_is_protected(self):
        target = self.cfg.borg.parent
        target.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, 'overlaps'):
            self.restore(target)

    def test_replaced_directory_during_receipt_download_is_not_used(self):
        target = self.root / 'test'
        target.mkdir()

        def replace(*args):
            target.rename(self.root / 'original')
            target.mkdir()
            return {'snapshot': 'b' * 64}

        with patch('offsite_receipts.read_receipt', side_effect=replace):
            with self.assertRaisesRegex(RuntimeError, 'target changed'):
                self.restore(target)
        evidence = json.loads((self.cfg.state / 'remote-restore-test.json').read_text())
        self.assertEqual(evidence['result'], 'failed')
        self.assertEqual(list(target.iterdir()), [])
