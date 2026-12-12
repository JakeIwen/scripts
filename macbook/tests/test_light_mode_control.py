"""Exercise a full override with real editor files and a simulated desktop and clock."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from light_mode.appearance import Appearance, AppearanceError, AutomationDenied, appearance
from light_mode.control import Controller, ControlError, exclusive
from light_mode.sun import Daylight
from light_mode_contract import Source


class ControlTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.settings = self.home / 'Library/Application Support/Cursor/User/settings.json'
        self.settings.parent.mkdir(parents=True)
        self.before = '{"workbench.colorTheme":"Cursor Dark Midnight"}\n'
        self.settings.write_text(self.before)
        self.now = 120.0
        self.sun = Daylight(day='2026-12-12', sunrise=100.0, sunset=200.0, source=Source.CITY)
        self.mode = Appearance.DARK
        self.writes = []
        self.controller = self.restart()

    def restart(self):
        return Controller(self.home, lambda: self.now, lambda now: self.sun, self.native)

    def native(self, target=None):
        if target:
            self.assertTrue(self.controller.path.exists())
            self.mode = target
            self.writes.append(target)
        return self.mode

    def assert_restored(self):
        self.assertFalse(self.controller.path.exists())
        self.assertEqual(self.mode, Appearance.DARK)
        self.assertEqual(self.settings.read_text(), self.before)

    def test_restart_and_sleep_past_sunset_do_not_renew_the_lease(self):
        self.assertEqual(self.controller.status()['until'], 200.0)
        self.assertTrue(self.controller.change('on')['enabled'])
        self.assertEqual(json.loads(self.settings.read_text())['workbench.colorTheme'], 'Cursor Light')
        self.assertEqual(self.controller.path.stat().st_mode & 0o777, 0o600)
        self.restart().change('on')
        self.assertEqual(self.writes, [Appearance.LIGHT])
        self.now = 86400 + 120
        self.sun = replace(self.sun, day='2026-12-13', sunrise=86500, sunset=86600)
        self.assertFalse(self.restart().change('tick')['enabled'])
        self.assert_restored()
        self.controller.change('off')
        self.assertEqual(self.writes, [Appearance.LIGHT, Appearance.DARK])

    def test_travel_can_shorten_but_not_extend_override(self):
        self.controller.change('on')
        self.sun = replace(self.sun, sunset=180, source=Source.ZONE)
        self.assertEqual(self.controller.change('tick')['until'], 180)
        self.sun = replace(self.sun, sunset=220)
        self.now = 180
        self.controller.change('tick')
        self.assert_restored()

    def test_no_overnight_activation_or_auto_schedule_change(self):
        for self.now in (99.0, 200.0):
            self.assertIsNone(self.controller.status()['until'])
            with self.assertRaises(ControlError):
                self.controller.change('on')
        self.now = 140
        self.mode = Appearance.AUTO
        with self.assertRaises(ControlError):
            self.controller.change('on')
        self.assertFalse(self.writes)
        self.assertFalse(self.controller.path.exists())

    def test_manual_off_preserves_a_light_baseline(self):
        self.mode = Appearance.LIGHT
        self.controller.change('on')
        self.controller.change('off')
        self.assertEqual(self.settings.read_text(), self.before)
        self.assertFalse(self.writes)

    def test_interrupted_enable_recovers_at_startup(self):
        def interrupted(target=None):
            value = self.native(target)
            if target:
                raise SystemExit
            return value
        with self.assertRaises(SystemExit):
            Controller(self.home, lambda: self.now, lambda now: self.sun, interrupted).change('on')
        self.assertTrue(self.restart().status()['error'])
        self.restart().change('tick')
        self.assert_restored()

    def test_permission_failure_after_setting_rolls_back(self):
        def denied(target=None):
            value = self.native(target)
            if target == Appearance.LIGHT:
                raise AutomationDenied('Access denied')
            return value
        with self.assertRaises(AutomationDenied):
            Controller(self.home, lambda: self.now, lambda now: self.sun, denied).change('on')
        self.assert_restored()

    def test_partial_restore_retries_only_remaining_targets(self):
        self.controller.change('on')
        applied = self.settings.read_text()
        self.settings.write_text('{unsaved')
        with self.assertRaises(ControlError):
            self.controller.change('off')
        self.assertEqual(self.mode, Appearance.DARK)
        self.assertTrue(self.controller.status()['error'])
        self.assertEqual(self.settings.read_text(), '{unsaved')
        self.settings.write_text(applied)
        self.mode = Appearance.LIGHT
        self.restart().change('tick')
        self.assertEqual(self.mode, Appearance.LIGHT)
        self.assertEqual(self.settings.read_text(), self.before)
        self.assertFalse(self.controller.path.exists())

    def test_concurrent_mutation_fails_without_blocking_status(self):
        with exclusive(self.controller.path):
            with self.assertRaisesRegex(ControlError, 'busy'):
                self.controller.change('on')
            self.assertFalse(self.controller.status()['enabled'])
        self.assert_restored()

    def test_system_events_timeout_and_denial_are_distinct(self):
        with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('osascript', 6)) as run:
            with self.assertRaisesRegex(AppearanceError, 'timed out'):
                appearance()
            self.assertEqual(run.call_args.kwargs['timeout'], 6)
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 1, '', 'error -1743')):
            with self.assertRaises(AutomationDenied):
                appearance()
