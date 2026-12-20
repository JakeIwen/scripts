#!/usr/bin/env python3
import json
import errno
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts' / 'backup'))
import icloud_status as status
import icloud_backup as backup

GEN = 'vanpi-20260920T225254Z-ebf57e14'


class StatusTests(unittest.TestCase):
    def build(self, state=None, live=False, **kwargs):
        return status.build_status(state or {}, {}, {'interval_days': 7},
                                   {'ActiveState': 'activating' if live else 'inactive',
                                    'MainPID': '123' if live else '0'}, 1100, now=1000, **kwargs)

    def test_dead_worker_is_not_running(self):
        result = self.build({'phase': 'uploading', 'worker_pid': 123})
        self.assertFalse(result['running'])
        self.assertEqual(result['phase'], 'interrupted')
        self.assertTrue(result['attention'])

    def test_matching_worker_and_stale_heartbeat(self):
        result = self.build({'phase': 'verifying', 'worker_pid': 123,
                             'progress_updated_at': 995}, live=True)
        self.assertTrue(result['running'])
        self.assertEqual(result['phase'], 'verifying')
        self.assertFalse(result['progress_stale'])
        self.assertTrue(self.build({'phase': 'verifying', 'worker_pid': 123,
                                   'progress_updated_at': 900}, live=True)['progress_stale'])

    def test_active_uplink_hold_is_reported_and_never_stale_within_its_bound(self):
        # A 90 s grace plus probe and work-check slack, started at 900; progress last moved at 880.
        hold = {'reason': 'selected uplink identity is unknown', 'since': 900, 'checked_at': 900,
                'fresh_until': 900 + 90 + 60}
        for now in range(900, 1051, 10):
            with self.subTest(now=now):
                result = status.build_status(
                    {'phase': 'retention', 'worker_pid': 123, 'progress_updated_at': 880, 'uplink_hold': hold},
                    {}, {'interval_days': 7}, {'ActiveState': 'activating', 'MainPID': '123'}, 1100, now=now)
                self.assertFalse(result['progress_stale'])
                self.assertTrue(result['message'].startswith('Paused: checking the uplink (since '))
        past = status.build_status(
            {'phase': 'retention', 'worker_pid': 123, 'progress_updated_at': 880, 'uplink_hold': hold},
            {}, {'interval_days': 7}, {'ActiveState': 'activating', 'MainPID': '123'}, 1100, now=1051)
        self.assertTrue(past['progress_stale'])
        self.assertFalse(past['message'].startswith('Paused: checking the uplink'))

    def test_orphaned_or_malformed_uplink_hold_is_ignored(self):
        hold = {'reason': 'x', 'since': 990, 'checked_at': 990, 'fresh_until': 2000}
        other_worker = self.build({'phase': 'retention', 'worker_pid': 122, 'uplink_hold': hold}, live=True)
        self.assertFalse(other_worker['message'].startswith('Paused: checking'))
        dead = self.build({'phase': 'retention', 'worker_pid': 123, 'uplink_hold': hold})
        self.assertFalse(dead['message'].startswith('Paused: checking'))
        for bad in ({'since': 'x', 'fresh_until': 2000}, {'since': 990}, 'held', {'since': 1001, 'fresh_until': 2000}):
            result = self.build({'phase': 'retention', 'worker_pid': 123, 'progress_updated_at': 995,
                                 'uplink_hold': bad}, live=True)
            self.assertFalse(result['message'].startswith('Paused: checking'), bad)

    def test_uplink_retry_cap_counts_only_runs_without_advancement(self):
        state = {}
        for expected in (1, 2, 3):
            self.assertTrue(status.schedule_uplink_retry(state, False, now=0))
            self.assertEqual((state['uplink_quick_retries'], state['retry_at']), (expected, status.QUICK_RETRY_SECONDS))
        self.assertFalse(status.schedule_uplink_retry(state, False, now=0))
        self.assertIsNone(state['retry_at'])
        self.assertTrue(status.schedule_uplink_retry(state, True, now=0))
        self.assertEqual(state['uplink_quick_retries'], 1)
        for bad in (True, -1, 'x'):
            self.assertFalse(status.schedule_uplink_retry({'uplink_quick_retries': bad}, False, now=0))

    def test_new_worker_does_not_inherit_old_progress(self):
        result = self.build({'phase': 'uploading', 'worker_pid': 122,
                             'progress': {'command_bytes': 123}}, live=True)
        self.assertEqual(result['phase'], 'checking')
        self.assertIsNone(result['progress']['command_bytes'])

    def test_paused_keeps_numeric_progress_but_never_exports_secrets(self):
        result = self.build({'phase': 'deferred', 'pending': GEN,
                             'last_error': 'secret details: local-backup window',
                             'password': 'PRIVATE', 'progress': {'command_bytes': 500,
                                                               'current_file': 'PRIVATE'}})
        self.assertEqual(result['progress']['command_bytes'], 500)
        self.assertNotIn('PRIVATE', json.dumps(result))
        self.assertNotIn('secret details', json.dumps(result))
        self.assertFalse(result['running'])
        self.assertIsNone(result['last_success_at'])

    def test_auth_attention_and_completed_freshness(self):
        auth = self.build({'phase': 'not due', 'last_success_at': 990,
                           'last_error': 'PRIVATE cookie=SECRET'}, auth_error=True)
        self.assertEqual(auth['phase'], 'authentication_required')
        self.assertTrue(auth['attention'])
        self.assertIn(status.ICLOUD_LOGIN_COMMAND, auth['message'])
        self.assertNotIn('PRIVATE', json.dumps(auth))
        self.assertNotIn('SECRET', json.dumps(auth))
        result = self.build({'phase': 'not due', 'last_success_at': 990})
        self.assertFalse(result['attention'])
        self.assertEqual(result['next_due_at'], 990 + 7 * 86400)

    def test_manual_projection_preserves_upload_history_and_clears_only_on_expiry(self):
        original = self.build({'phase': 'deferred', 'pending': GEN})
        paused = status.apply_manual_control(dict(original), 2000, now=1000)
        self.assertEqual(paused['phase'], 'paused')
        self.assertEqual(paused['next_check_at'], 2000)
        self.assertEqual(paused['generation'], GEN)
        with mock.patch.object(status, 'queued_backup_message', return_value='Waiting for local backup'):
            queued = status.apply_manual_control(dict(original), 2000, now=2000)
        self.assertIsNone(queued['manual_pause_until'])
        self.assertTrue(queued['resume_pending'])
        self.assertEqual(queued['message'], 'Waiting for local backup')

    def test_queued_resume_does_not_infer_a_slot_holder_from_either_offsite_job(self):
        for kind in ('offsite', status.backup_locks.OFFSITE_READ):
            with self.subTest(kind=kind), \
                    mock.patch.object(status.backup_locks, 'active_jobs', return_value={kind: 4321}), \
                    mock.patch.object(status.backup_locks, 'legacy_exclusive_holder', return_value=None):
                message = status.queued_backup_message()
                self.assertEqual(message, 'Resume queued: waiting for available backup bandwidth. Checks every minute.')

    def test_indefinite_pause_has_no_retry_deadline_or_stall_warning(self):
        result = status.apply_manual_control({**self.build(), 'stalled': True}, 'indefinite', now=10**12)
        self.assertEqual(result['phase'], 'paused')
        self.assertTrue(result['manual_pause_indefinite'])
        self.assertFalse(result['resume_pending'])
        self.assertFalse(result['stalled'])
        self.assertIsNone(result['next_check_at'])
        self.assertIsNone(result['manual_pause_until'])

    def test_stall_requires_live_fresh_transfer_idle_evidence(self):
        state = {'phase': 'uploading', 'worker_pid': 123, 'progress_updated_at': 995,
                 'progress': {'command_idle_seconds': 3600}}
        self.assertTrue(self.build(state, live=True)['stalled'])
        self.assertTrue(self.build({**state, 'phase': 'verifying'}, live=True)['stalled'])
        self.assertFalse(self.build(state)['stalled'])
        for changes in ({'phase': 'preparing'}, {'progress_updated_at': 900}, {'worker_pid': 124}):
            self.assertFalse(self.build({**state, **changes}, live=True)['stalled'])

    def test_speed_only_comes_from_a_fresh_matching_live_upload(self):
        state = {'phase': 'uploading', 'worker_pid': 123, 'progress_updated_at': 995,
                 'progress': {'upload_bytes_per_second': 1234.5}}
        self.assertEqual(self.build(state, live=True)['progress']['upload_bytes_per_second'], 1234.5)
        self.assertIsNone(self.build(state)['progress']['upload_bytes_per_second'])
        for changes in ({'phase': 'verifying'}, {'worker_pid': 124}, {'progress_updated_at': 900}):
            self.assertIsNone(self.build({**state, **changes}, live=True)['progress']['upload_bytes_per_second'])

    def test_parallel_verification_has_its_own_freshness_and_stall_signal(self):
        state = {'phase':'uploading','worker_pid':123,'progress_updated_at':995,
                 'progress':{'parallel_verification':True,'verification_updated_at':995,
                             'verification_bytes_per_second':2048,'verification_idle_seconds':3600}}
        live = self.build(state, live=True)
        self.assertEqual(live['progress']['verification_bytes_per_second'], 2048)
        self.assertTrue(live['stalled'])
        self.assertIsNone(self.build(state)['progress']['verification_bytes_per_second'])
        for changes in ({'verification_waiting':True}, {'verification_updated_at':900}):
            changed = self.build({**state,'progress':{**state['progress'],**changes}}, live=True)
            self.assertFalse(changed['stalled'])
            self.assertIsNone(changed['progress']['verification_bytes_per_second'])

    def test_verification_activity_exposes_only_known_states(self):
        for activity, expected in [('network-check', 'network-check'), ('PRIVATE', None)]:
            value = self.build({'progress': {'verification_activity': activity}})
            self.assertEqual(value['progress']['verification_activity'], expected)
            self.assertNotIn('PRIVATE', json.dumps(value))

    def test_storage_failure_reason_is_actionable_without_private_exception_details(self):
        code = status.classify_failure(OSError(errno.EIO, 'PRIVATE', '/secret/path'))
        value = self.build({'phase': 'deferred', 'failure_code': code, 'last_error': 'PRIVATE'})
        self.assertNotIn('PRIVATE', json.dumps(value))
        self.assertNotIn(status.classify_failure(PermissionError(errno.EACCES, 'private')), status.RETRYABLE_FAILURES)
        self.assertNotIn(status.classify_failure(OSError(errno.ENOSPC, 'private')), status.RETRYABLE_FAILURES)

    def test_bounded_history_and_verified_evidence_survive_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            state = {'pending': GEN, 'progress': {'verified_bytes': 500}}
            for index in range(105):
                status.begin_attempt(directory, state)
                state.update(phase='deferred', last_error='local-backup window')
                if index == 0:
                    state.update(attempt_verified_at=990, phase='error')
                status.save_attempt(directory, state, finished=True)
            history = json.loads((directory / 'history.json').read_text())
            self.assertEqual(history['verified'], [{'generation': GEN, 'completed_at': 990}])
            self.assertEqual((directory / 'history.json').stat().st_mode & 0o777, 0o600)
            self.assertEqual(state['progress']['verified_bytes'], 500)

    def test_stale_open_history_marked_interrupted(self):
        state = {'attempt_id': 'abc', 'attempt_started_at': 900, 'phase': 'uploading'}
        history = {'attempts': [status.attempt_row(state)]}
        result = status.build_status(state, history, {}, {'MainPID': '0'}, None, now=1000)
        self.assertEqual(result['attempts'][0]['phase'], 'interrupted')

    def test_critical_and_fatal_rclone_records_are_extracted_like_errors(self):
        for level in ('critical', 'fatal'):
            tail = json.dumps({'level': level, 'msg': 'Failed to create file system for "icloud:x": is a directory'})
            tail += '\n' + json.dumps({'level': 'info', 'msg': 'stats'})
            self.assertEqual(status.command_failure_detail(tail),
                             'Failed to create file system for "icloud:x": is a directory')

    def test_connection_drops_are_retryable_interruptions_but_provider_errors_are_not(self):
        def failure(exit_code, detail):
            exc = RuntimeError(f'rclone command failed (exit {exit_code})')
            exc.detail = detail
            return exc
        interrupted = status.BackupFailure.TRANSFER_INTERRUPTED
        self.assertIn(interrupted, status.RETRYABLE_FAILURES)
        self.assertEqual(status.classify_failure(failure(5, '')), interrupted)
        for detail in ('Failed to copy: read tcp 10.0.0.2:4 -> 17.0.0.1:443: connection reset by peer: chunk',
                       'Failed to hashsum: Get "<url>": dial tcp: i/o timeout', 'unexpected EOF',
                       'HTTP error 503: Service Unavailable', 'Client.Timeout exceeded while awaiting headers'):
            self.assertEqual(status.classify_failure(failure(1, detail)), interrupted, detail)
        for detail in ('Failed to copy: 507 Insufficient Storage: chunk-0042', '', 'corrupted on transfer: sizes differ'):
            self.assertIsNone(status.classify_failure(failure(1, detail)), detail)
        self.assertIsNone(status.classify_failure(RuntimeError('ambiguous or unsafe backup mount')))
        self.assertIsNone(status.classify_failure(backup.AuthenticationRequired('login needed (exit 5)')))
        value = self.build({'phase': 'deferred', 'failure_code': interrupted, 'last_error': 'rclone command failed (exit 5)'})
        self.assertEqual(value['message'], status.FAILURE_MESSAGES[interrupted])

    def test_quick_retry_is_bounded_until_a_transfer_starts(self):
        state = {'last_success_at': 100}
        for attempt in range(status.QUICK_RETRY_LIMIT):
            self.assertTrue(status.schedule_quick_retry(state, now=1000))
            self.assertEqual(state['retry_at'], 1000 + status.QUICK_RETRY_SECONDS)
            state['retry_at'] = None
        self.assertFalse(status.schedule_quick_retry(state, now=1000))
        self.assertIsNone(state['retry_at'])
        status.transfer_started(state)
        self.assertTrue(status.schedule_quick_retry(state, now=2000))
        self.assertEqual(state['retry_at'], 2000 + status.QUICK_RETRY_SECONDS)

    def test_upload_estimate_includes_prior_objects_and_clamps_retries(self):
        expected = {'a': {'bytes': 100}, 'b': {'bytes': 200}}
        inventory = {'a': {'IsDir': False, 'Size': 100, 'ModTime': 'date'},
                     'b': {'IsDir': False, 'Size': 20, 'ModTime': 'date'}}
        self.assertEqual(backup.upload_progress(expected, inventory, {'bytes': 50})['upload_estimated_bytes'], 150)
        self.assertEqual(backup.upload_progress(expected, inventory, {'bytes': 999})['upload_estimated_bytes'], 300)

if __name__ == '__main__':
    unittest.main()
