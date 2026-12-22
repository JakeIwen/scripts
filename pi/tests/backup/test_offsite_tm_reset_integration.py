"""A confirmed local-only reset never removes a readable NAS fixture snapshot."""
import json
import unittest

from backup_locks import TIME_MACHINE
from offsite_config import SCHEMA, Result
from offsite_control import control_lock, save_control
from offsite_locks import operation_policy
from offsite_tm_stage_fixture import StagedTimeMachineCase
from offsite_tm_state import ENABLED, STAGE_DIR, STAGE_LABEL, StagePhase, load_stage, reset
from offsite_tm_store import REPO


class StagedTimeMachineResetIntegration(StagedTimeMachineCase):
    def test_reset_prunes_local_stage_but_preserves_remote_receipt_and_data(self):
        first = self.outcome(self.attempt())
        self.assertEqual(first['result'], Result.OK, first)
        stage = load_stage(self.cfg)
        prior_progress = self.progress
        local = self.cfg.mount_root / STAGE_LABEL / STAGE_DIR / REPO
        commands = self.repository().commands

        def local_snapshots():
            return json.loads(commands.run('restic', '--repo', local, '--password-file', self.cfg.password,
                                           '--no-cache', 'snapshots', '--json'))

        self.assertEqual([row['id'] for row in local_snapshots()], [stage.snapshot])
        policy = operation_policy('tm-stage-reset', False)
        commands.locks.hold_policy_locks(policy)
        try:
            with control_lock(self.cfg):
                save_control(self.cfg, {'schema': SCHEMA, 'label': self.label, 'repo_id': stage.repo_id,
                                        'sources': [TIME_MACHINE]}, paused=True)
                with self.assertRaisesRegex(ValueError, 'Explicit current'):
                    reset(self.cfg, commands, '0' * 32)
                self.assertEqual([row['id'] for row in local_snapshots()], [stage.snapshot])
                reset(self.cfg, commands, stage.nonce)
        finally:
            commands.locks.close_resources()
        self.assertEqual(local_snapshots(), [])
        self.assertFalse(any((local / 'data').glob('*/*')))
        self.assertEqual(load_stage(self.cfg).phase, StagePhase.DISABLED)
        self.assertFalse((self.cfg.state / ENABLED).exists())
        self.assertEqual(self.progress, prior_progress)
        self.restore(first['receipt'], 'post-reset-restore', b'original generation')


if __name__ == '__main__':
    unittest.main()
