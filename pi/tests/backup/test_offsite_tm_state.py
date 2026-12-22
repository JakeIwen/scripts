"""Exercise durable staging, retry policy and controls with private scheduled SMB fixtures."""
from dataclasses import asdict, replace
import os
from unittest.mock import patch

from backup_locks import LockClass, TIME_MACHINE as TM, held
from offsite_control import load_intent, save_control
from offsite_dashboard import history, record_outcome
from offsite_config import Result, TargetKind
from offsite_repository import Commands, durable_json
import offsite_schedule as scheduler
import offsite_schedule_state as ledger
import offsite_tm_state as stage
from offsite_tm_state import Mode, StagePhase
from offsite_watchdog import check_staging
from pi.tests.backup.offsite_source_fixtures import SourceCase


class ScheduledStage(SourceCase):
    def mode(self):
        return stage.mode(self.cfg, self.opt, self.progress())

    def prepare(self):
        scheduler.enable_tm_stage(self.cfg)
        return stage.begin_stage(self.cfg, self.opt, self.progress())

    def seal(self):
        return stage.save_stage(self.cfg, replace(self.prepare(), local_id='1' * 64, snapshot='2' * 64,
                                phase=StagePhase.SEALED, logical=648, captured_at=self.clock.time(), tree='3' * 64))

    def test_first_activation_only_affects_future_work(self):
        control, progress = self.control(), self.progress()
        self.assertEqual(self.mode(), Mode.DIRECT)
        self.synchronized.unlink()
        with self.assertRaises(ValueError):
            scheduler.enable_tm_stage(self.cfg)
        self.assertFalse((self.cfg.state / stage.ENABLED).exists())
        self.synchronized.touch()
        scheduler.enable_tm_stage(self.cfg)
        self.assertEqual(self.mode(), Mode.CAPTURE)
        self.assertEqual(self.control(), control)
        self.assertEqual(self.progress(), progress)
        self.assertIsNone(stage.load_stage(self.cfg))
        with self.assertRaises(ValueError):
            scheduler.enable_tm_stage(self.cfg)

    def test_invalid_stage_never_authorizes_direct_or_new_capture(self):
        checkpoint = self.seal()
        for changes in ({'label': 'other'}, {'schema': True}, {'logical': False}, {'tree': '12345678'},
                        {'local_id': checkpoint.repo_id}, {'phase': 'preparing'}, {'captured_at': None},
                        {'nonce': 'x'}, {'unexpected': 1}, {'baseline': 'd' * 64}, {'initial_missing_bytes': -1}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                durable_json(self.cfg.state / stage.STATE, {**asdict(checkpoint), **changes})
                stage.begin_stage(self.cfg, self.opt, self.progress())
        stage.save_stage(self.cfg, checkpoint)
        (self.cfg.state / stage.ENABLED).unlink()
        with self.assertRaises(ValueError):
            self.mode()
        with self.assertRaises(ValueError):
            scheduler.enable_tm_stage(self.cfg)
        self.assertIn('checkpoint unavailable', self.tick())
        self.assertEqual(self.status()['source'], 'exfat512')
        self.assertEqual(stage.load_stage(self.cfg), checkpoint)

    def test_store_fault_gives_an_eligible_peer_one_turn_then_retries_same_checkpoint(self):
        checkpoint = self.seal()
        with patch('offsite_tm_store.open_store', side_effect=RuntimeError('fixture unavailable')):
            self.tick()
            self.assertEqual(self.status()['source'], TM)
            self.assertEqual(self.status()['tm_stage']['captured_at'], checkpoint.captured_at)
            self.assertEqual(self.progress()['last_reason'], ledger.Reason.FAILED)
            self.clock.advance(ledger.BACKOFF[0])
            self.tick()
            self.assertEqual(self.status()['source'], 'exfat512')
            self.assertEqual(self.status()['result'], Result.OK)
            self.clock.advance(ledger.TICK)
            self.tick()
            self.assertEqual(self.status()['source'], TM)
            self.assertEqual(stage.load_stage(self.cfg), checkpoint)

    def test_invalid_checkpoint_alone_delays_managed_preflight_and_alerts_promptly(self):
        self.only_due(TM)
        self.seal()
        durable_json(self.cfg.state / stage.STATE, {'broken': True})
        self.condition(expected=1)
        self.assertEqual(int(self.stamp.read_text()), self.clock.time() + ledger.TICK)
        notices = []
        for elapsed in (0, 3600):
            check_staging(self.cfg, notices.append, self.clock.time() + elapsed)
        self.assertEqual(len(notices), 1)
        self.assertIn('checkpoint', notices[0])
        self.assertFalse(self.named('restic'))

    def test_only_sealed_copy_can_skip_live_handles_but_not_store_or_pause(self):
        self.only_due(TM)
        self.f.state['handles'] = True
        self.f.save()
        self.assertIn('image open', self.ready(expected=os.EX_TEMPFAIL))
        checkpoint = self.seal()
        self.ready()
        with held(LockClass.DISK, stage.STAGE_LABEL):
            self.assertIn('source busy', self.ready(expected=os.EX_TEMPFAIL))
        self.edit(TM, 'pause', '--minutes', 'indefinite')
        self.assertIn('not due', self.ready(expected=os.EX_TEMPFAIL))
        self.assertEqual(stage.load_stage(self.cfg), checkpoint)

    def test_manual_all_or_tm_refused_without_plan_write_resume_only_unpauses(self):
        checkpoint = self.seal()
        original = self.control()
        for flags in ((), ('--only', TM), ('--only', 'movingparts', '--only', TM)):
            message = self.cli('backup', '--remote', '--label', self.f.label, *flags, expected=1)
            self.assertIn('scheduled Run Now', message)
            self.assertEqual(self.control(), original)
        save_control(self.cfg, self.control(), sources=[TM])
        paused = self.pause()
        command = ('resume-run', '--remote', '--label', self.f.label, '--revision', paused['revision'])
        durable_json(self.cfg.state / stage.STATE, {})
        self.cli(*command, expected=1)
        self.assertEqual(self.control(), paused)
        stage.save_stage(self.cfg, checkpoint)
        self.assertIn('next eligible scheduled check', self.cli(*command))
        self.assertFalse(self.control()['paused'])
        self.assertTrue(self.named('restic'))
        self.assertFalse(any('backup' in args for args in self.named('restic')))
        self.assertEqual(stage.load_stage(self.cfg), checkpoint)

    def test_crash_floor_and_stall_clock_follow_each_phase(self):
        self.prepare()
        progress = self.progress()
        attempt = scheduler.Attempt(TM, self.opt, progress, cfg=self.cfg)
        attempt.staged = True
        ledger.begin(progress, TM, self.clock.time())
        commands = Commands(self.cfg, self.f.locks())
        attempt.reserve_capture(commands, self.cfg.sources()[TM].paths[0])
        self.assertEqual(self.progress()['sources'][TM]['retry_at'], self.clock.time() + 7200)
        self.clock.advance(3500)
        attempt.sealed()
        self.assertEqual(self.progress()['sources'][TM]['retry_at'], 0)
        self.clock.advance(3500)
        self.assertIsNone(attempt.stop_cause())
        attempt.copy_progress(12)
        self.clock.advance(3599)
        for n in (0, 11, 12):
            attempt.copy_progress(n)
        self.assertIsNone(attempt.stop_cause())
        self.clock.advance(1)
        self.assertIn('no-progress', attempt.stop_cause())

    def test_receipt_crash_replay_and_capture_age_drive_weekly_and_requested_work(self):
        sealed = self.seal()
        self.edit(TM, 'run-now')
        self.clock.advance(9 * 86400)
        completed = stage.save_stage(self.cfg, replace(sealed, phase=StagePhase.RECEIPTED,
                                                      destination='4' * 64, receipt='5' * 64))
        self.assertEqual(self.mode(), Mode.RESUME)
        self.assertEqual(stage.begin_stage(self.cfg, self.opt, self.progress()), completed)
        progress = self.progress()
        now = self.clock.time()
        ledger.begin(progress, TM, now)
        ledger.finish(progress, TM, now, ledger.Reason.OK, completed.receipt)
        outcome = dict(result=Result.OK, receipt=completed.receipt, snapshot=completed.destination,
                       captured_at=completed.captured_at)
        with self.assertRaises(ValueError):
            stage.credit_capture(self.cfg, self.opt, progress, dict(outcome, captured_at=now), now)
        stage.credit_capture(self.cfg, self.opt, progress, outcome, now)
        ledger.save_progress(self.cfg, self.opt, progress)
        record_outcome(self.cfg, self.f.label, TM, outcome, TargetKind.REMOTE)
        self.assertEqual(history(self.cfg)[self.f.label][TM]['last_ok']['captured_at'], sealed.captured_at)
        self.assertEqual(self.progress()['sources'][TM]['last_ok'], sealed.captured_at)
        self.assertFalse(ledger.queued(load_intent(self.cfg, self.opt)['sources'][TM], progress['sources'][TM]))
        self.assertNotIn(TM, ledger.due_sources(progress, now))
        self.clock.advance(ledger.TICK)
        self.assertIn(TM, ledger.due_sources(progress, self.clock.time()))
        self.edit(TM, 'run-now')
        self.assertTrue(ledger.queued(load_intent(self.cfg, self.opt)['sources'][TM], progress['sources'][TM]))
        new = stage.begin_stage(self.cfg, self.opt, progress)
        self.assertEqual((new.parent, new.baseline, new.local_id), (sealed.snapshot, completed.receipt, sealed.local_id))
        self.assertIsNone(new.snapshot)

    def test_capacity_fallback_backoff_weekly_alert_and_direct_receipt(self):
        self.only_due(TM)
        stage.capacity_fallback(self.cfg, self.prepare())
        now = self.clock.time()
        progress = self.progress()
        ledger.begin(progress, TM, now)
        ledger.finish(progress, TM, now, ledger.Reason.FAILED)
        ledger.save_progress(self.cfg, self.opt, progress)
        self.assertIn('backoff', self.tick())
        self.assertEqual(self.mode(), Mode.DIRECT)
        notices = []
        for elapsed in (0, 1, ledger.WEEK - 1, ledger.WEEK):
            check_staging(self.cfg, notices.append, now + elapsed)
        self.assertEqual(len(notices), 2)
        self.clock.advance(ledger.BACKOFF[0])
        self.tick()
        self.assertEqual(self.status()['result'], Result.OK)
        self.assertNotIn('tm_stage', self.status())
        self.assertTrue(self.progress()['sources'][TM]['receipt'])
        self.assertEqual(self.mode(), Mode.DIRECT)
        with self.assertRaises(ValueError):
            scheduler.enable_tm_stage(self.cfg)

    def test_no_capacity_bypass_and_reset_must_be_confirmed_paused_and_replayable(self):
        checkpoint = self.seal()
        with self.assertRaises(ValueError):
            stage.capacity_fallback(self.cfg, checkpoint)
        durable_json(self.cfg.state / stage.CAPACITY, stage.binding(self.opt))
        with self.assertRaises(ValueError):
            self.mode()
        (self.cfg.state / stage.CAPACITY).unlink()
        command = ('tm-stage-reset', '--confirm')
        self.cli(*command, checkpoint.nonce, expected=1)
        self.pause()
        self.cli(*command, 'wrong', expected=1)
        self.assertEqual(stage.load_stage(self.cfg), checkpoint)
        with patch('offsite_tm_store.reset_stage', side_effect=RuntimeError('interrupted cleanup')):
            self.assertIn('interrupted cleanup', self.cli(*command, checkpoint.nonce, expected=1))
        self.assertEqual(stage.load_stage(self.cfg).phase, StagePhase.RESETTING)
        with self.assertRaises(ValueError):
            self.mode()
        with patch('offsite_tm_store.reset_stage'):
            self.cli(*command, checkpoint.nonce)
        self.assertEqual(self.mode(), Mode.DIRECT)
        self.assertEqual(stage.load_stage(self.cfg).phase, StagePhase.DISABLED)
        self.assertTrue(self.control()['paused'])
        scheduler.enable_tm_stage(self.cfg)
        self.assertEqual(self.mode(), Mode.CAPTURE)
