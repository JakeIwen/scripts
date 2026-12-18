"""Exercise the daily observer with private files and local-only unit/send doubles."""
import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from offsite_config import Config
import offsite_watchdog as wd


class OffsiteWatchdogTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        root = Path(sandbox.name)
        self.cfg = Config(borg=root / 'borg', ignition=root / 'ignition', state=root / 'state', owner=os.geteuid())
        self.now = 1_760_000_000
        self.alert_path = self.cfg.state / wd.ALERT_FILE
        self.calls = []
        self.notices = []
        self.timer = dict(LoadState='not-found', UnitFileState='', ActiveState='inactive')
        self.service = dict(LoadState='loaded', Result='success')
        self.schedule = dict(schema=1, label='loaner', repo_id='b' * 64,
                             ssid='Fixture Wi-Fi', enabled_at=self.now - 60, enabled=True)
        self.control = dict(schema=1, label='loaner', repo_id=self.schedule['repo_id'], revision='a' * 32,
                            sources=list(self.cfg.sources()), paused=False)

    def write(self, name, value):
        self.cfg.state.mkdir(mode=0o700, exist_ok=True)
        path = self.cfg.state / name
        path.write_text(json.dumps(value))
        path.chmod(0o600)
        return path

    def opt_in(self, **changes):
        self.schedule.update(changes)
        self.write('schedule.json', self.schedule)
        self.write('remote-control-loaner.json', self.control)
        self.timer.update(LoadState='loaded', UnitFileState='enabled', ActiveState='active')

    def progress(self, *, source='time-machine', next_at=0, last_reason=None, **row_changes):
        sources = {name: dict(last_ok=None, receipt=None, attempt=None, retry_at=0, tm_deadlines=0)
                   for name in self.cfg.sources()}
        sources[source].update(row_changes)
        self.write('schedule-progress.json', dict(schema=1, repo_id=self.schedule['repo_id'],
                                                  failures=0, next_at=next_at, last_reason=last_reason, sources=sources))

    def check(self):
        def properties(unit, keys):
            self.calls.append(unit)
            expected = {'vanpi-offsite-auto.timer': self.timer, 'vanpi-offsite-auto.service': self.service}[unit]
            return {key: expected[key] for key in keys}

        with contextlib.redirect_stdout(io.StringIO()) as log, patch.object(wd.time, 'time', return_value=self.now):
            wd.check(self.cfg, self.notices.append, now=self.now, unit_properties=properties)
        return log.getvalue()

    def ledger(self):
        return json.loads(self.alert_path.read_text())

    def test_absent_or_disabled_opt_in_leaves_old_watchdog_quiet(self):
        self.assertEqual('', self.check())
        self.assertEqual(['vanpi-offsite-auto.timer'], self.calls)
        self.assertFalse(self.cfg.state.exists())
        self.opt_in(enabled=False)
        self.timer.update(UnitFileState='disabled', ActiveState='inactive')
        self.calls.clear()
        self.write('schedule-progress.json', 'not a progress record')
        self.assertEqual('', self.check())
        self.assertEqual([], self.notices)
        self.assertEqual(['vanpi-offsite-auto.timer'], self.calls)
        self.assertFalse(self.alert_path.exists())

    def test_timer_armed_without_opt_in_notifies_once(self):
        self.timer.update(LoadState='loaded', UnitFileState='enabled', ActiveState='inactive')
        self.check()
        self.now += 86400
        self.check()
        self.assertEqual(1, len(self.notices))
        self.assertIn('armed without an enabled opt-in', self.notices[0])
        self.assertEqual(['timer-without-opt-in'], self.ledger()['keys'])
        self.assertEqual(0o600, stat.S_IMODE(self.alert_path.stat().st_mode))
        self.timer['UnitFileState'] = 'disabled'
        self.assertEqual('', self.check())
        self.assertEqual([], self.ledger()['keys'])
        self.timer['UnitFileState'] = 'enabled'
        self.check()
        self.assertEqual(2, len(self.notices))

    def test_repository_lock_fault_alerts_without_waiting_for_a_stale_source(self):
        self.opt_in()
        self.progress(last_reason=wd.Reason.REPOSITORY_LOCKED, next_at=self.now + wd.BACKOFF[0])
        self.check()
        self.check()
        self.assertEqual(len(self.notices), 1)
        self.assertIn('restic repository is locked', self.notices[0])
        self.assertIn('global backoff', self.notices[0])
        self.assertEqual(self.ledger()['keys'], ['restic:repository-locked'])
        self.progress(last_reason=wd.Reason.OK)
        self.check()
        self.assertEqual(self.ledger()['keys'], [])

    def test_normal_skip_and_handled_outcomes_are_not_service_failures(self):
        self.opt_in()
        for result in ('exec-condition', 'success'):
            with self.subTest(result=result):
                if result == 'success':
                    self.progress(last_reason=wd.Reason.INTERRUPTED, next_at=self.now + 600, attempt=self.now - 20)
                self.service['Result'] = result
                self.assertEqual('', self.check())
                self.assertFalse(self.alert_path.exists())
        self.service['Result'] = 'exit-code'
        self.assertIn('failed outside its recorded outcomes', self.check())
        self.assertIn('service-failed', self.ledger()['keys'])
        self.assertEqual(1, len(self.notices))

    def test_overdue_group_repeats_weekly_and_new_problem_alerts_immediately(self):
        self.opt_in(enabled_at=self.now - wd.STALE_SECONDS)
        self.assertEqual('', self.check())
        self.now += 1
        self.check()
        self.assertEqual(set('stale-' + name for name in self.cfg.sources()), set(self.ledger()['keys']))
        for name in self.cfg.sources():
            self.assertIn(f'{name} is overdue', self.notices[0])
        self.assertIn('must close naturally', self.notices[0])
        self.assertIn('15 minutes', self.notices[0])
        self.now += wd.WEEK - 1
        self.check()
        self.assertEqual(1, len(self.notices))
        self.now += 1
        self.check()
        self.assertEqual(2, len(self.notices))
        self.service['Result'] = 'timeout'
        self.check()
        self.assertEqual(3, len(self.notices))
        self.assertIn('service-failed', self.ledger()['keys'])

    def test_retry_context_explains_deferral_without_turning_reason_changes_into_new_alerts(self):
        self.opt_in(enabled_at=self.now - wd.STALE_SECONDS - 60)
        self.progress(last_reason=wd.Reason.NETWORK, next_at=self.now + 600,
                      attempt=self.now - 3600, retry_at=self.now - 3600 + wd.WEEK)
        self.check()
        self.assertIn('network-refused', self.notices[0])
        self.assertIn('10 minute(s) left', self.notices[0])
        self.assertIn('reservation has about 167 hour(s) left', self.notices[0])
        self.progress(last_reason=wd.Reason.HANDLES)
        self.assertIn('tm-handles', self.check())
        self.assertEqual(1, len(self.notices))

    def test_verified_timestamp_and_hold_suppress_overdue_reports(self):
        self.opt_in(enabled_at=self.now - wd.STALE_SECONDS - 60)
        self.progress(source='borg', last_ok=self.now - 60, receipt='c' * 64, attempt=self.now - 180)
        self.check()
        self.assertNotIn('stale-borg', self.ledger()['keys'])
        self.control['paused'] = True
        self.write('remote-control-loaner.json', self.control)
        self.assertEqual('', self.check())
        self.assertEqual([], self.ledger()['keys'])
        self.timer['ActiveState'] = 'inactive'
        self.check()
        self.assertIn('explicit manual resume', self.notices[-1])
        self.assertNotIn('overdue', self.notices[-1])

    def test_two_time_machine_deadlines_alert_before_staleness(self):
        self.opt_in()
        self.progress(tm_deadlines=2, attempt=self.now - 10, retry_at=self.now - 10 + wd.WEEK)
        self.check()
        self.assertEqual(['tm-deadline-exhausted'], self.ledger()['keys'])
        self.assertIn('explicit admin reset', self.notices[0])

    def test_broken_progress_does_not_mask_timer_or_service_problems_or_leak_details(self):
        self.opt_in()
        self.write('schedule-progress.json', {'invalid': 'arbitrary private contents'})
        self.timer['UnitFileState'] = 'disabled'
        self.service['Result'] = 'arbitrary private service output'
        log = self.check()
        self.assertEqual({'timer-inactive', 'progress-invalid', 'service-failed'}, set(self.ledger()['keys']))
        self.assertEqual(1, len(self.notices))
        self.assertNotIn('arbitrary private', log + self.notices[0])
        self.assertNotIn(self.schedule['ssid'], log + self.notices[0])

    def test_unsafe_opt_in_alerts_without_reading_service_or_progress(self):
        self.opt_in()
        (self.cfg.state / 'schedule.json').chmod(0o644)
        self.check()
        self.assertEqual(['schedule-invalid'], self.ledger()['keys'])
        self.assertEqual([], self.calls)
        self.assertNotIn(self.schedule['ssid'], self.notices[0])

    def test_future_success_is_not_accepted_as_fresh(self):
        self.opt_in()
        self.progress(last_ok=self.now + 60, receipt='c' * 64, attempt=self.now - 20)
        self.check()
        self.assertIn('progress-invalid', self.ledger()['keys'])

    def test_failed_send_does_not_record_delivery(self):
        self.opt_in()
        self.service['Result'] = 'signal'
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(subprocess.TimeoutExpired):
                wd.check(self.cfg, self.fail_send, now=self.now, unit_properties=lambda unit, props:
                         self.timer if unit.endswith('.timer') else self.service)
        self.assertFalse(self.alert_path.exists())
        self.check()
        self.assertEqual(['service-failed'], self.ledger()['keys'])

    def fail_send(self, _body):
        raise subprocess.TimeoutExpired('fixture-notifier', 20)

    def test_systemctl_adapter_handles_missing_unit_and_discards_failed_output(self):
        output = b'LoadState=not-found\nUnitFileState=\nActiveState=inactive\n'
        with patch.object(wd.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, output)) as run:
            self.assertEqual(self.timer, wd.systemd_properties('fixture.timer', wd.TIMER_PROPERTIES))
            self.assertEqual(wd.SYSTEMCTL_TIMEOUT, run.call_args.kwargs['timeout'])
            run.return_value = subprocess.CompletedProcess([], 1, output.replace(b'not-found', b'loaded'))
            self.assertEqual({}, wd.systemd_properties('fixture.timer', wd.TIMER_PROPERTIES))
            run.side_effect = subprocess.TimeoutExpired('fixture-systemctl', wd.SYSTEMCTL_TIMEOUT)
            self.assertEqual({}, wd.systemd_properties('fixture.timer', wd.TIMER_PROPERTIES))


if __name__ == '__main__':
    unittest.main()
