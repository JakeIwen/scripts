"""Which outcomes carry the packed-bytes counter: every way a source ends except success.

A success keeps the summary's newly_added_packed_bytes and no counter; a stop,
an admission refusal, a repository lock and a restic failure keep the counter in
the source's outcome, last_result and history. restic is the scripted fake.
"""
import json
import os
import signal
import unittest

from backup_locks import LockClass
from pi.tests.backup.offsite_lock_fixtures import LockFixtureCase
from pi.tests.backup.offsite_packed_events import (
    KEY, finished, latest, read_status, scan_finished, status, stop_on_cleanup, wait_for_status)
from pi.tests.backup.offsite_remote_fixtures import RemoteFixture

EVENTS = [finished('new', 100, 1), status(1), finished('unchanged', 0, 9), status(4242)]
COUNTED = 110


class RemoteOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.f = RemoteFixture()
        self.addCleanup(self.f.close)
        result = self.f.prepare_replayed()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.f.sources()

    def script(self, **values):
        self.f.reload()
        self.f.state.update(progress_events=EVENTS, **values)
        self.f.save()

    def args(self):
        return ('backup', '--remote', '--label', self.f.label, '--only', 'borg')

    def held(self):
        """A remote borg backup whose fake restic waits after EVENTS, returned once status shows them."""
        release = self.f.root / 'release'
        self.script(hold_until=str(release))
        child = self.f.start(*self.args())
        stop_on_cleanup(self, child, release)
        wait_for_status(self, self.f, child, lambda row: row['source'] == 'borg' and row['bytes_done'] == 4242,
                        'the scripted status never reached status.json')
        return child

    def assert_counted(self, final, result, counted=COUNTED):
        outcome = final['sources']['borg']
        self.assertEqual(outcome['result'], result, outcome)
        self.assertEqual(outcome[KEY], counted)
        self.assertNotIn('newly_added_packed_bytes', outcome)
        self.assertEqual(final['last_result'][KEY], counted)
        self.assertEqual(read_status(self.f)['last_result'][KEY], counted)
        history = latest(self.f, 'borg')
        self.assertEqual(history[KEY], counted)
        self.assertNotIn('newly_added_packed_bytes', history)
        return outcome

    def test_a_success_carries_only_newly_added_packed_bytes_and_restic_gets_verbose_2(self):
        self.script(summary_packed=555)
        result = self.f.run(*self.args())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        final = json.loads(result.stdout.splitlines()[-1])
        for outcome in (final['sources']['borg'], final['last_result'], latest(self.f, 'borg')):
            self.assertEqual(outcome['result'], 'ok')
            self.assertEqual(outcome['newly_added_packed_bytes'], 555)
            self.assertNotIn(KEY, outcome)
        backups = [row for row in self.f.calls() if row[0] == 'restic' and 'backup' in row and '--stdin' not in row]
        self.assertEqual(len(backups), 1)
        row = backups[0]
        self.assertEqual(row[row.index('backup'):row.index('backup') + 3], ['backup', '--json', '--verbose=2'])

    def test_a_stop_keeps_the_counter(self):
        child = self.held()
        child.send_signal(signal.SIGTERM)
        out, err = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 143, out + err)
        outcome = self.assert_counted(json.loads(out.splitlines()[-1]), 'interrupted')
        self.assertIn('SIGTERM', outcome['cause'])

    def test_an_admission_refusal_mid_backup_keeps_the_counter(self):
        child = self.held()
        (self.f.root / 'denied').touch()
        out, err = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 143, out + err)
        outcome = self.assert_counted(json.loads(out.splitlines()[-1]), 'interrupted')
        self.assertIn('metered:denied', outcome['cause'])

    def test_a_repository_lock_keeps_the_counter(self):
        self.script(fail_restic='backup', failure_exit=11,
                    failure_output=[json.dumps(finished('new', 5, 5)), 'repository is already locked'])
        result = self.f.run(*self.args())
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        # The item restic finished just before its lock error counts too.
        outcome = self.assert_counted(json.loads(result.stdout.splitlines()[-1]), 'failed', COUNTED + 10)
        self.assertEqual(outcome['cause'], 'restic:repository-locked')

    def test_a_restic_failure_keeps_the_counter(self):
        self.script(fail_restic='backup', failure_output=[json.dumps(finished('modified', 0, 0))])
        result = self.f.run(*self.args())
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        outcome = self.assert_counted(json.loads(result.stdout.splitlines()[-1]), 'failed')
        self.assertEqual(outcome['cause'], 'restic exited 3')


class OuterHandlerTests(LockFixtureCase):
    def test_a_stop_after_the_last_source_succeeded_adds_no_counter_to_last_result(self):
        # Regression guard: the old code never added a counter, so it passes there too.
        # It fails if the outer handler attaches the finished source's total.
        self.update(progress_events=EVENTS, summary_packed=66)
        self.unmount('movingparts')
        stalled, proceed = self.stall_release('movingparts')
        child = self.start('movingparts')
        self.wait_for(stalled.exists, child, 'movingparts was never released')
        child.send_signal(signal.SIGTERM)
        self.wait_for(lambda: self.free(LockClass.DISK, self.f.label), child,
                      'the target stayed locked behind a stalled release', timeout=10)
        proceed.touch()
        out, err = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 143, out + err)
        state = json.loads(out.splitlines()[-1])
        self.assertEqual(state['result'], 'interrupted')
        self.assertEqual(state[KEY], COUNTED)
        self.assertEqual(state['last_result'], {'result': 'interrupted', 'cause': state['cause']})
        outcome = state['sources']['movingparts']
        self.assertEqual((outcome['result'], outcome['newly_added_packed_bytes']), ('ok', 66))
        self.assertNotIn(KEY, outcome)
        self.assertNotIn(KEY, latest(self.f, 'movingparts'))

    def test_a_deferred_borg_retry_starts_null(self):
        self.f.configure(borg_wait=60)
        holder = self.hold(LockClass.DATA, 'borg-repo')
        release = self.f.root / 'release'
        # Only the scanner reports during borg's retry, so its count never starts.
        self.update(progress_events=EVENTS, progress_events_by_tag={'borg': [scan_finished(), status(4343)]},
                    hold_until=str(release))
        child = self.start('borg', 'movingparts')
        stop_on_cleanup(self, child, release)
        wait_for_status(self, self.f, child, lambda row: row['source'] == 'movingparts' and row['bytes_done'] == 4242,
                        'movingparts never reported')
        release.touch()
        wait_for_status(self, self.f, child, lambda row: row['sources']['movingparts']['result'] == 'ok',
                        'movingparts did not finish first')
        # borg is now waiting for the repository, which this test holds, so its restic has not started.
        release.unlink()
        os.close(holder)
        state = wait_for_status(self, self.f, child, lambda row: row['source'] == 'borg' and row['bytes_done'] == 4343,
                                'the borg retry never reported')
        self.assertIn(KEY, state)
        self.assertIsNone(state[KEY])
        child.send_signal(signal.SIGTERM)
        out, err = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 143, out + err)
        final = json.loads(out.splitlines()[-1])
        self.assertIn('borg: Borg repository is busy; deferred', out)
        self.assertEqual(final['sources']['borg']['result'], 'interrupted')
        self.assertNotIn(KEY, final['sources']['borg'])
        self.assertNotIn(KEY, final['last_result'])
        self.assertIsNone(final[KEY])


if __name__ == '__main__':
    unittest.main()
