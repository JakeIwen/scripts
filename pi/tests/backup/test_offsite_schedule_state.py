"""Retry state is finite, durable, private and scoped to the operator's registered target."""
from copy import deepcopy
import json
import os
import stat
from unittest.mock import patch

from backup_locks import LockBusy, TIME_MACHINE
from offsite_repository import durable_json
import offsite_schedule as schedule
import offsite_schedule_state as state
from pi.tests.backup.offsite_fixtures import BOOTSTRAP, OffsiteFixture
from pi.tests.backup.offsite_schedule_fixtures import ScheduledCase


class ScheduleStateTests(ScheduledCase):
    def test_failure_backoff_saturates_across_sources_and_clean_receipt_resets_it(self):
        self.probes.peer['Online'] = False
        for index, delay in enumerate((1800, 3600, 7200, 14400, 14400)):
            self.tick()
            progress = self.progress()
            name = ('exfat512', 'borg', TIME_MACHINE, 'movingparts', 'exfat512')[index]
            self.assertEqual(self.control()['sources'], [name])
            self.assertEqual(progress['sources'][name]['attempt'], self.clock.time())
            self.assertEqual(progress['failures'], min(index + 1, 4))
            self.assertEqual(progress['next_at'], self.clock.time() + delay)
            self.assertEqual(progress['sources'][TIME_MACHINE]['retry_at'], 0)
            self.clock.advance(delay - 1)
            self.ready(os.EX_TEMPFAIL)
            self.assertEqual(progress, self.progress())
            self.clock.advance(1)
        self.probes.peer['Online'] = True
        self.tick()
        self.assertEqual(self.control()['sources'], ['borg'])
        self.assertEqual(self.progress()['failures'], 0)
        self.assertEqual(self.progress()['next_at'], self.clock.time() + 900)
        self.assertEqual(len(self.named('notify')), 1)

    def test_weekly_due_boundary_and_crash_marker_do_not_starve_other_sources(self):
        progress = self.progress()
        now = self.clock.time()
        state.begin(progress, 'exfat512', now)
        state.save_progress(self.cfg, self.opt, progress)
        self.assertFalse(state.due_sources(self.progress(), now + 1799))
        self.assertEqual(state.due_sources(self.progress(), now + 1800)[0], 'borg')
        with self.assertRaises(ValueError):
            state.finish(progress, 'exfat512', now, state.Reason.OK, 'short receipt')
        self.assertIsNone(progress['sources']['exfat512']['last_ok'])
        state.finish(progress, 'exfat512', now, state.Reason.OK, 'd' * 64)
        self.assertNotIn('exfat512', state.due_sources(progress, now + state.WEEK - 1))
        self.assertIn('exfat512', state.due_sources(progress, now + state.WEEK))

    def test_invalid_progress_binding_types_or_clock_never_start_work(self):
        pristine = self.progress()
        bad = [{'schema': True}, {'failures': -1}, {'failures': 5}, {'repo_id': 'd' * 64},
               {'next_at': self.clock.time() + 14401}, {'last_reason': 'private contents'},
               {'sources': {}}, {'extra': 5}]
        for changes in ({'last_ok': self.clock.time()}, {'last_ok': self.clock.time() + 1, 'receipt': 'e' * 64},
                        {'attempt': True}, {'receipt': 'e' * 64}, {'retry_at': 1}, {'tm_deadlines': 1}):
            sources = deepcopy(pristine['sources'])
            sources['borg'].update(changes)
            bad.append({'sources': sources})
        for changes in bad:
            with self.subTest(keys=changes.keys()):
                durable_json(self.ledger, {**pristine, **changes})
                self.ready(1)
                self.tick(1)
        self.assertFalse(self.calls)

    def test_opt_in_requires_private_metadata_and_valid_identity(self):
        path = self.cfg.state / state.SCHEDULE
        for change in ({'ssid': ' '}, {'ssid': 'a\nb'}, {'ssid': 'α' * 17}, {'enabled_at': self.clock.time() + 1},
                       {'repo_id': 'short'}, {'label': '../'}, {'enabled': 1}, {'schema': True}, {'extra': 1}):
            durable_json(path, {**self.opt, **change})
            with self.assertRaises(ValueError):
                state.load_schedule(self.cfg)
        durable_json(path, self.opt)
        path.chmod(0o644)
        self.ready(1)
        path.chmod(0o600)
        path.rename(path.with_suffix('.moved'))
        path.symlink_to(path.with_suffix('.moved'))
        self.ready(1)
        path.unlink()
        self.assertIsNone(state.load_schedule(self.cfg))
        self.ready(os.EX_TEMPFAIL)
        self.assertFalse(self.calls)

    def test_admin_requires_job_lock_both_proofs_and_hashes_and_never_retargets(self):
        path = self.cfg.state / state.SCHEDULE
        path.unlink()
        args = dict(label=self.f.label, repo_id=self.opt['repo_id'], ssid=self.opt['ssid'],
                    receipt='d' * 64, source_sha256='f' * 64, restored_sha256='f' * 64)
        with self.assertRaises(LockBusy):
            schedule.enable(self.cfg, **args)
        with self.idle():
            proof = {'schema': 1, 'result': 'ok', 'label': args['label'], 'repo_id': args['repo_id'],
                     'finished': self.clock.time() - 1}
            durable_json(self.cfg.state / 'remote-restore-test.json',
                         {**proof, 'operation': 'restore-test', 'receipt': args['receipt']})
            for subset in (None, '0.1%'):
                durable_json(self.cfg.state / 'remote-check.json', {**proof, 'operation': 'check', 'subset': subset})
                with self.assertRaises(ValueError):
                    schedule.enable(self.cfg, **{**args, 'source_sha256': '0' * 64 if subset else 'f' * 64})
                self.assertFalse(path.exists())
            schedule.enable(self.cfg, **args)
            self.assertEqual(state.load_schedule(self.cfg), self.opt)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.only_due(TIME_MACHINE)
            before = self.ledger.read_bytes()
            self.clock.advance(300)
            schedule.disable(self.cfg)
            self.assertFalse(state.load_schedule(self.cfg)['enabled'])
            with self.assertRaises(ValueError):
                schedule.enable(self.cfg, **{**args, 'ssid': 'another pin'})
            schedule.enable(self.cfg, **args)
            self.assertEqual(state.load_schedule(self.cfg), self.opt)
            self.assertEqual(self.ledger.read_bytes(), before)

    def test_real_frozen_worker_handles_a_denied_probe_without_any_target_request(self):
        # The existing fake uplink returns {}, insufficient for strict admission. Use an
        # admitted bundle with the real copied rclone double; never read host policy.
        setup = '''
import backup_priority, offsite_schedule
from dataclasses import replace
root = cfg.state.parent
backup_priority.DIRECTORY = root / 'priority'
backup_priority.JOBS = {k: replace(v, directory=root / k.value) for k,v in backup_priority.JOBS.items()}
offsite_schedule.SYNCHRONIZED = root / 'synchronized'
'''
        code = BOOTSTRAP.replace('with context:', setup + '\nwith context:')
        snapshot = self.f.snapshot(remote=True)
        before = len(self.f.calls())
        with patch.object(self.f, 'snapshot', return_value=snapshot):
            process = OffsiteFixture.start(self.f, 'scheduled', '--remote', code=code)
            out, err = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 0, out + err)
        self.assertIn('network-refused', out)
        self.assertEqual(json.loads(self.ledger.read_text())['failures'], 1)
        self.assertFalse(snapshot.exists())
        self.assertFalse(any(call[0] in ('restic', 'notify') for call in self.f.calls()[before:]))
