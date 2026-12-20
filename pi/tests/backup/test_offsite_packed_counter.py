"""The running packed-bytes counter through the public CLI and the scheduled entry point.

restic is the scripted fake (offsite_fake_command.py), so these cases prove what
the producer does with verbose_status lines, not what real restic emits.
"""
import json
import unittest

from pi.tests.backup.offsite_fixtures import OffsiteFixture
from pi.tests.backup.offsite_packed_events import (
    KEY, SENTINEL, finished, latest, malformed, read_status, scan_finished, status, stop_on_cleanup,
    wait_for_status)
from pi.tests.backup.offsite_schedule_fixtures import ScheduledCase

SOURCE = 'movingparts'


class LocalCase(unittest.TestCase):
    def setUp(self):
        self.f = OffsiteFixture()
        self.addCleanup(self.f.close)
        result = self.f.prepare_replayed()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.f.sources()

    def script(self, events, **values):
        self.f.reload()
        self.f.state.update(progress_events=events, **values)
        self.f.save()

    def held(self, events, done, **values):
        """Start a backup whose fake restic waits after its events; return it once status shows done."""
        release = self.f.root / 'release'
        self.script(events, hold_until=str(release), **values)
        child = self.f.start('backup', '--label', self.f.label, '--only', SOURCE)
        stop_on_cleanup(self, child, release)
        state = wait_for_status(self, self.f, child, lambda row: row['source'] == SOURCE and row['bytes_done'] == done,
                                'the scripted status never reached status.json')
        return child, release, state

    def finish(self, child, release, code):
        release.touch()
        out, err = child.communicate(timeout=60)
        self.assertEqual(child.returncode, code, out + err)
        return json.loads(out.splitlines()[-1])


class ScriptedStreamTests(LocalCase):
    def test_the_next_status_event_saves_the_running_total_counted_once(self):
        events = [finished('new', 100, 7), status(1), finished('modified', 20, 3), finished('unchanged', 0, 5),
                  status(4242), finished('new', 50, 0)]
        child, release, state = self.held(events, 4242, fail_restic='backup')
        # Each status save carries the total so far; the item after the last status is not saved yet.
        self.assertEqual(state[KEY], 135)
        final = self.finish(child, release, 1)
        outcome = final['sources'][SOURCE]
        self.assertEqual((outcome['result'], outcome['cause']), ('failed', 'restic exited 3'))
        self.assertEqual(outcome[KEY], 185)
        self.assertEqual(final['last_result'][KEY], 185)
        self.assertEqual(final[KEY], 185)
        self.assertEqual(latest(self.f, SOURCE)[KEY], 185)
        self.assertEqual(read_status(self.f)[KEY], 185)

    def test_a_first_item_of_zero_bytes_starts_the_count_at_zero_not_null(self):
        # The dashboard shows 0 (counted, nothing packed yet) apart from null (nothing counted).
        child, release, state = self.held([finished('unchanged', 0, 0), status(4242)], 4242, fail_restic='backup')
        self.assertIs(type(state[KEY]), int)
        self.assertEqual(state[KEY], 0)
        final = self.finish(child, release, 1)
        outcome = final['sources'][SOURCE]
        self.assertEqual((outcome['result'], outcome['cause']), ('failed', 'restic exited 3'))
        for name, value in (('outcome', outcome[KEY]), ('last_result', final['last_result'][KEY]),
                            ('history', latest(self.f, SOURCE)[KEY]), ('status', read_status(self.f)[KEY])):
            with self.subTest(name):
                self.assertIs(type(value), int)
                self.assertEqual(value, 0)

    def test_unknown_actions_of_zero_bytes_leave_the_count_null(self):
        child, release, state = self.held([finished('removed', 0, 0), finished('New', 0, 0), status(4242)], 4242,
                                          fail_restic='backup')
        self.assertIn(KEY, state)
        self.assertIsNone(state[KEY])
        final = self.finish(child, release, 1)
        self.assertEqual(final['sources'][SOURCE]['result'], 'failed')
        self.assertNotIn(KEY, final['sources'][SOURCE])
        self.assertNotIn(KEY, final['last_result'])
        self.assertIsNone(final[KEY])

    def test_scan_unknown_and_malformed_lines_never_start_the_count(self):
        events = [scan_finished(), *malformed(), status(4242)]
        child, release, state = self.held(events, 4242, summary_packed=77)
        self.assertIn(KEY, state)
        self.assertIsNone(state[KEY])
        final = self.finish(child, release, 0)
        outcome = final['sources'][SOURCE]
        self.assertEqual(outcome['result'], 'ok')
        self.assertEqual(outcome['newly_added_packed_bytes'], 77)
        self.assertNotIn(KEY, outcome)
        self.assertIsNone(final[KEY])

    def test_malformed_lines_neither_raise_nor_zero_the_count(self):
        self.script([finished('new', 10, 1), *malformed(), finished('unchanged', 20, 2), status(4242)],
                    fail_restic='backup')
        result = self.f.run('backup', '--label', self.f.label, '--only', SOURCE)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        outcome = json.loads(result.stdout.splitlines()[-1])['sources'][SOURCE]
        # A raise would replace restic's own failure with the exception's text.
        self.assertEqual(outcome['cause'], 'restic exited 3')
        self.assertEqual(outcome[KEY], 33)


def assert_private(case, texts, counted):
    for name, text in texts.items():
        case.assertNotIn(SENTINEL, text, name)
        case.assertNotIn('private folder', text, name)
    # The lines were consumed by the counter, not merely ignored.
    case.assertEqual(json.loads(texts['status'])[KEY], counted)


class ManualPrivacyTests(LocalCase):
    def test_manual_runs_never_print_or_store_an_item_path(self):
        for failure in (False, True):
            with self.subTest(failure=failure):
                self.script([finished('new', 40, 2), status(4242)], backup_failure=failure)
                before = len(self.f.calls())
                result = self.f.run('backup', '--label', self.f.label, '--only', SOURCE)
                self.assertEqual(result.returncode, 1 if failure else 0, result.stdout + result.stderr)
                notify = [row for row in self.f.calls()[before:] if row[0] == 'notify']
                self.assertEqual(len(notify), 1)
                assert_private(self, {'stdout': result.stdout, 'stderr': result.stderr,
                                      'status': (self.f.cfg.state / 'status.json').read_text(),
                                      'history': (self.f.cfg.state / 'history.json').read_text(),
                                      'notify': json.dumps(notify)}, 42)
                outcome = latest(self.f, SOURCE)
                if failure:
                    self.assertEqual(outcome[KEY], 42)
                else:
                    self.assertNotIn(KEY, outcome)


class ScheduledPrivacyTests(ScheduledCase):
    def scheduled(self, failure):
        self.only_due('exfat512')
        self.f.reload()
        self.f.state.update(progress_events=[finished('new', 40, 2), status(4242)], backup_failure=failure)
        self.f.save()
        log = self.tick()
        state = self.status()
        self.assertEqual((state['result'], state['source']), ('failed' if failure else 'ok', 'exfat512'))
        if not failure:  # a scheduled run notifies only after a durable success
            self.assertEqual(len(self.named('notify')), 1)
        assert_private(self, {'log': log, 'status': (self.cfg.state / 'status.json').read_text(),
                              'history': (self.cfg.state / 'history.json').read_text(),
                              'notify': json.dumps(self.named('notify'))}, 42)
        return latest(self.f, 'exfat512')

    def test_a_scheduled_success_never_prints_or_stores_an_item_path(self):
        outcome = self.scheduled(False)
        self.assertNotIn(KEY, outcome)
        self.assertIsNone(outcome['newly_added_packed_bytes'])

    def test_a_scheduled_failure_never_prints_or_stores_an_item_path(self):
        self.assertEqual(self.scheduled(True)[KEY], 42)


if __name__ == '__main__':
    unittest.main()
