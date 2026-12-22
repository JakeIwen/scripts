"""Resume a real append-only copy without revisiting the live Time Machine image."""
import unittest

from backup_locks import TIME_MACHINE
from offsite_config import Result
from offsite_tm_stage_fixture import StagedTimeMachineCase
from offsite_tm_state import StagePhase, load_stage


class StagedTimeMachineIntegration(StagedTimeMachineCase):
    def test_retained_parent_copy_retry_and_verified_restore(self):
        first = self.outcome(self.attempt())
        self.assertEqual(first['result'], Result.OK, first)
        first_stage = load_stage(self.cfg)
        self.assertNotEqual(first_stage.local_id, first_stage.repo_id)
        # Only a small band changed; the real prior destination pre-seeds most data.
        self.changed.write_bytes(b'sealed second generation')
        self.interrupt_copy = True
        interrupted = self.attempt()
        self.assertEqual(interrupted['result'], Result.INTERRUPTED, interrupted)
        sealed = load_stage(self.cfg)
        self.assertEqual(sealed.phase, StagePhase.SEALED)
        self.assertEqual(sealed.parent, first_stage.snapshot)
        self.assertIsNone(sealed.initial_missing_bytes)

        self.changed.write_bytes(b'new live changes after checkpoint')
        self.handles_busy = True
        self.interrupt_copy = False
        self.interrupt_readback = True
        self.events.clear()
        interrupted = self.attempt()
        self.assertEqual(interrupted['result'], Result.INTERRUPTED, interrupted)
        self.assert_no_capture_activity()
        pending = load_stage(self.cfg)
        self.assertEqual(pending.phase, StagePhase.SEALED)
        self.assertEqual(pending.snapshot, sealed.snapshot)
        self.assertEqual(self.progress['sources'][TIME_MACHINE]['receipt'], first['receipt'])
        self.assertIsNotNone(pending.initial_missing_bytes, interrupted)
        self.assertGreater(pending.initial_missing_bytes, 0)
        self.assertLess(pending.initial_missing_bytes, pending.logical // 2)
        self.assertEqual(interrupted['bytes_done'], pending.logical)
        self.assertIsNone(interrupted['packed_bytes_finished_items'])
        self.assertEqual(self.copy_ids, {first_stage.snapshot, sealed.snapshot})

        self.interrupt_readback = False
        self.events.clear()
        resumed_status = self.attempt()
        resumed = self.outcome(resumed_status)
        self.assertEqual(resumed['result'], Result.OK, resumed)
        self.assert_no_capture_activity()
        after = load_stage(self.cfg)
        self.assertEqual(after.snapshot, pending.snapshot)
        self.assertEqual(resumed['captured_at'], pending.captured_at)
        self.assertIsNone(resumed_status['tm_stage']['attempt_missing_bytes'])  # destination already present
        self.assertIsNone(resumed['newly_added_packed_bytes'])
        self.assertEqual(self.progress['sources'][TIME_MACHINE]['receipt'], resumed['receipt'])
        self.assertEqual(self.progress['sources'][TIME_MACHINE]['last_ok'], pending.captured_at)
        readback = self.restore(resumed['receipt'], 'second-restore', b'sealed second generation')
        self.assertEqual(readback['captured_at'], pending.captured_at)
        self.restore(first['receipt'], 'first-restore', b'original generation')


if __name__ == '__main__':
    unittest.main()
