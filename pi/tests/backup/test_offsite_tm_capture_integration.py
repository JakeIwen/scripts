"""Capture fault boundaries with real local restic and the production stage store."""
import json
import unittest
from unittest.mock import patch

from offsite_config import Result
from offsite_schedule_state import Reason
from offsite_tm_stage_fixture import StagedTimeMachineCase
from offsite_tm_state import CAPACITY, StagePhase, load_stage


class StagedTimeMachineCaptureIntegration(StagedTimeMachineCase):
    def test_inventory_change_and_ignition_never_seal(self):
        self.change_during_capture = True
        failed = self.attempt()
        self.assertEqual(failed['result'], Result.FAILED, failed)
        self.assertIn('image changed', self.outcome(failed)['cause'])
        self.assertEqual(load_stage(self.cfg).phase, StagePhase.PREPARING)
        self.assertFalse(self.cfg.drain.exists())
        self.assertFalse(self.copy_ids)
        self.assertFalse((self.cfg.state / CAPACITY).exists())
        self.change_during_capture = False
        self.ignite_during_capture = True
        stopped = self.attempt()
        self.assertEqual(stopped['result'], Result.INTERRUPTED, stopped)
        self.assertIn('Ignition is on', stopped['cause'])
        self.assertFalse(self.cfg.drain.exists())
        self.assertFalse(self.copy_ids)
        self.assertFalse((self.cfg.state / CAPACITY).exists())
        self.assertEqual(load_stage(self.cfg).phase, StagePhase.PREPARING)

    def test_numeric_capacity_warning_requires_a_parked_clean_release(self):
        with patch('offsite_tm_maintenance.LOGICAL_LIMIT', 1):
            self.ignite_on_release = True
            stopped = self.attempt()
            self.assertEqual(stopped['result'], Result.INTERRUPTED, stopped)
            self.assertFalse((self.cfg.state / CAPACITY).exists())
            self.assertEqual(load_stage(self.cfg).phase, StagePhase.PREPARING)

            self.cfg.ignition.unlink()
            self.ignite_on_release = False
            failed = self.attempt()
            self.assertEqual(failed['result'], Result.FAILED, failed)
            marker = json.loads((self.cfg.state / CAPACITY).read_text())
            self.assertEqual(marker, {key: self.schedule[key] for key in ('schema', 'label', 'repo_id')})
        self.assertEqual(self.progress['last_reason'], Reason.FAILED)
        self.assertEqual(load_stage(self.cfg).phase, StagePhase.PREPARING)
        self.assertFalse(self.cfg.drain.exists())
        self.assertFalse(self.copy_ids)

    def test_wrong_mount_or_symlinked_source_never_falls_back(self):
        self.wrong_mount = True
        bad_disk = self.attempt()
        self.assertEqual(bad_disk['result'], Result.FAILED, bad_disk)
        self.assertIn('not mounted from exact label', self.outcome(bad_disk)['cause'])
        self.wrong_mount = False
        other = self.bundle.with_name('decoy.sparsebundle')
        self.bundle.rename(other)
        self.bundle.symlink_to(other, target_is_directory=True)
        bad_source = self.attempt()
        self.assertEqual(bad_source['result'], Result.FAILED, bad_source)
        self.assertIn('unsafe Time Machine image', self.outcome(bad_source)['cause'])
        self.assertFalse(self.cfg.drain.exists())
        self.assertFalse(self.copy_ids)
        self.assertFalse((self.cfg.state / CAPACITY).exists())
        self.assertEqual(self.progress['last_reason'], Reason.FAILED)


if __name__ == '__main__':
    unittest.main()
