"""Source-level reminders share the watchdog's bounded alert ledger (no live ntfy)."""
import contextlib
import io

from backup_locks import TIME_MACHINE
from offsite_repository import durable_json
import offsite_schedule_state as state
import offsite_watchdog as watchdog
from pi.tests.backup.offsite_source_fixtures import SourceCase


class SourceWatchdogTests(SourceCase):
    def check(self, notices):
        def units(unit, _keys):
            if unit.endswith('.timer'):
                return {'LoadState': 'loaded', 'UnitFileState': 'enabled', 'ActiveState': 'active'}
            return {'LoadState': 'loaded', 'Result': 'success'}

        with contextlib.redirect_stdout(io.StringIO()):
            watchdog.check(self.cfg, notices.append, now=self.clock.time(), unit_properties=units)

    def test_contract_for_held_sources_and_weekly_reminder(self):
        self.clock.advance(watchdog.STALE_SECONDS + 1)
        self.edit('borg', 'pause', '--minutes', 'indefinite')
        self.edit('exfat512', 'pause', '--minutes', '10080')
        progress = self.progress()
        progress['sources'][TIME_MACHINE]['tm_deadlines'] = state.TM_LIMIT
        state.save_progress(self.cfg, self.opt, progress)
        self.edit(TIME_MACHINE, 'pause', '--minutes', '30')
        notices = []
        self.check(notices)
        self.check(notices)
        self.assertEqual(len(notices), 1)
        self.assertIn('borg remains paused indefinitely', notices[0])
        self.assertNotIn('borg is overdue', notices[0])
        self.assertNotIn('exfat512 is overdue', notices[0])
        self.assertIn('movingparts is overdue', notices[0])
        self.assertIn('Time Machine reached', notices[0])
        self.clock.advance(900)
        self.check(notices)
        self.assertEqual(len(notices), 1)
        self.clock.advance(state.WEEK - 900)
        self.check(notices)
        self.assertEqual(len(notices), 2)
        self.assertIn('borg remains paused indefinitely', notices[1])
        self.assertIn('exfat512 is overdue', notices[1])

    def test_malformed_intent_alerts_once_without_repeating_for_every_tick(self):
        durable_json(self.intent, {'private_text': 'must not be printed'})
        notices = []
        self.check(notices)
        self.check(notices)
        self.assertEqual(len(notices), 1)
        self.assertIn('source controls are invalid', notices[0])
        self.assertNotIn('private_text', notices[0])
