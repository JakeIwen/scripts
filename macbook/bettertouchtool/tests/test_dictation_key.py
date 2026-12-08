"""Exercise the dictation key installer with a temporary store and a fake socket."""
import contextlib
import io
import json
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import btt
import editing_key_ids as ids
import install_dictation_key as installer
import install_vantv_key as vantv
import trigger_install as triggers
from text_editing_conditions import evaluate
import trigger_store_fixture as store

APPS = ('com.brave.Browser', 'com.apple.TextEdit', 'com.apple.finder', 'org.mozilla.firefox', '')


class DictationKeyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / 'configuration.sqlite'
        self.backups = self.database.with_name('backups')
        store.create_store(self.database)
        self.socket = store.SocketFake(self.database)

    def run_installer(self, *args):
        output = io.StringIO()
        with patch.object(installer, 'current_database', return_value=self.database), \
                patch.object(installer, 'BACKUPS', self.backups), \
                patch.object(installer.os, 'umask'), \
                patch.object(installer, 'before_install', return_value=None) as before, \
                patch.object(installer, 'after_install') as after, \
                patch.object(triggers.btt_socket, 'call', side_effect=self.socket), \
                contextlib.redirect_stdout(output):
            self.assertEqual(installer.main(args), 0)
        self.last_before, self.last_after = before, after
        return output.getvalue()

    def writes(self):
        written, self.socket.writes = self.socket.writes, []
        return written

    def test_dispatch_modes(self):
        for mode in ('--inspect', '--apply', '--disable', '--dry-run'):
            argv = ['dictation-key'] if mode == '--inspect' else ['dictation-key', mode]
            self.assertEqual(btt.command_for(btt.parser().parse_args(argv))[-2:],
                             [str(btt.DIRECTORY / 'install_dictation_key.py'), mode])
        self.assertEqual(btt.command_for(btt.parser().parse_args(['dictation-key', '--no-checkpoint']))[-2:],
                         ['--inspect', '--no-checkpoint'])

    def test_key_condition_and_action(self):
        wanted, = installer.definitions()
        # The remapped F16 arrives with the Function flag; a zero-modifier trigger misses it.
        self.assertEqual((wanted['BTTShortcutKeyCode'], wanted['BTTShortcutModifierKeys']), (106, 8388608))
        self.assertEqual(wanted['BTTUUID'], ids.DICTATION_KEY_ID)
        self.assertTrue(wanted['BTTAdditionalDataJSON'][triggers.PASSTHROUGH])
        self.assertEqual(wanted['BTTPredefinedActionType'], 281)
        self.assertIn('runDictationMenu', wanted['BTTAdditionalActionData']['BTTAppleScriptString'])
        fires = evaluate(wanted['BTTTriggerConditionsFormat'], [{'BTTActiveAppBundleIdentifier': a} for a in APPS])
        self.assertEqual(fires['results'], [False, True, True, True, True])
        self.assertEqual(installer.condition_errors(), [])

    def test_conditions_are_complementary_with_the_van_tv_key(self):
        cases = [{'BTTActiveAppBundleIdentifier': app} for app in APPS]
        dictation = evaluate(installer.definitions()[0]['BTTTriggerConditionsFormat'], cases)['results']
        van_tv = evaluate(vantv.definitions()[0]['BTTTriggerConditionsFormat'], cases)['results']
        self.assertEqual([a != b for a, b in zip(dictation, van_tv)], [True] * len(APPS))

    def add_van_tv_peer(self, condition=ids.VANTV_SCOPE_CONDITION):
        store.add_trigger_row(self.database, 10, ids.VANTV_KEY_ID, triggers.F16, triggers.FUNCTION)
        self.socket.peers[ids.VANTV_KEY_ID] = {'BTTUUID': ids.VANTV_KEY_ID, 'BTTTriggerConditionsFormatReadOnly': condition}

    def peer_errors(self, plan):
        with patch.object(triggers.btt_socket, 'call', side_effect=self.socket):
            return triggers.peer_scope_errors(self.database, plan)

    def test_van_tv_and_dictation_may_share_f16_but_an_unrelated_trigger_conflicts(self):
        self.add_van_tv_peer()
        self.assertEqual(triggers.conflicts(self.database, installer.definitions()), [])
        self.assertEqual(self.peer_errors(installer.definitions()), [])
        store.add_trigger_row(self.database, 11, 'unrelated', triggers.F16, triggers.FUNCTION)
        self.assertEqual(triggers.conflicts(self.database, installer.definitions()), ['unrelated'])
        self.assertEqual(triggers.conflicts(self.database, vantv.definitions()), ['unrelated'])

    def test_a_van_tv_row_with_a_missing_or_broadened_condition_blocks_apply_before_any_write(self):
        for condition in ('', 'BTTActiveAppBundleIdentifier != "com.apple.finder"', 'not a predicate ((('):
            with self.subTest(condition=condition):
                self.add_van_tv_peer(condition)
                self.assertEqual(len(self.peer_errors(installer.definitions())), 1)
                self.assertIn('overlapping F16 peer', self.run_installer())
                with self.assertRaisesRegex(RuntimeError, 'overlaps'):
                    self.run_installer('--apply')
                self.assertEqual(self.writes(), [])
                self.assertFalse(self.backups.exists())
                with contextlib.closing(sqlite3.connect(self.database)) as db, db:
                    db.execute('DELETE FROM ZBTTBASEENTITY WHERE Z_PK=10')
                    db.execute('DELETE FROM Z_2APPS_GESTURES WHERE Z_2GESTURES=10')

    def test_a_dictation_row_with_a_broadened_condition_blocks_the_van_tv_installer(self):
        store.add_trigger_row(self.database, 10, ids.DICTATION_KEY_ID, triggers.F16, triggers.FUNCTION)
        self.socket.peers[ids.DICTATION_KEY_ID] = {'BTTUUID': ids.DICTATION_KEY_ID,
                                                   'BTTTriggerConditionsFormatReadOnly': 'BTTActiveAppBundleIdentifier != "com.apple.finder"'}
        self.assertEqual(triggers.conflicts(self.database, vantv.definitions()), [])
        self.assertEqual(len(self.peer_errors(vantv.definitions())), 1)
        self.socket.peers[ids.DICTATION_KEY_ID]['BTTTriggerConditionsFormatReadOnly'] = ids.DICTATION_SCOPE_CONDITION
        self.assertEqual(self.peer_errors(vantv.definitions()), [])

    def test_the_runtime_is_given_the_one_brave_id(self):
        self.assertEqual(installer.RUNTIME_OPTIONS, {'brave': ids.BRAVE_BUNDLE})
        # The call is embedded as a JS string literal, so its quotes are escaped.
        self.assertIn(ids.BRAVE_BUNDLE, installer.definitions()[0]['BTTAdditionalActionData']['BTTAppleScriptString'])
        self.assertNotIn(ids.BRAVE_BUNDLE, Path(installer.RUNTIME[-1]).read_text())

    def test_apply_is_verified_and_idempotent_then_disable_keeps_record(self):
        self.assertIn('missing', self.run_installer())
        self.assertEqual(self.writes(), [])
        self.assertIn('Verified saved dictation key.', self.run_installer('--apply'))
        self.assertEqual(self.writes(), ['add_new_trigger', 'update_trigger'])
        self.assertTrue(any(path.name == 'configuration.sqlite' for path in self.backups.glob('*/*')))
        self.assertIn('enabled state verified', self.run_installer())
        self.assertIn('already installed', self.run_installer('--apply'))
        self.assertEqual(self.writes(), [])
        self.assertIn('Dictation key disabled.', self.run_installer('--disable'))
        self.assertEqual(self.writes(), ['update_trigger'])
        self.assertIn('disabled', self.run_installer())

    def test_apply_refuses_an_unrelated_f16_trigger_before_any_write(self):
        store.add_trigger_row(self.database, 10, 'other', triggers.F16, triggers.FUNCTION)
        self.assertIn('conflict', self.run_installer())
        with self.assertRaisesRegex(RuntimeError, 'Another enabled shortcut uses F16'):
            self.run_installer('--apply')
        self.assertEqual(self.writes(), [])
        self.assertFalse(self.backups.exists())

    def test_apply_repairs_an_edited_action(self):
        self.run_installer('--apply')
        self.writes()
        self.socket.runtime['BTTAdditionalActionData']['BTTAppleScriptString'] = 'return 1'
        self.assertIn('Verified saved dictation key.', self.run_installer('--apply'))
        self.assertEqual(self.writes(), ['delete_trigger', 'add_new_trigger', 'update_trigger'])

    def test_checkpoint_hooks_run_around_install_and_can_be_skipped(self):
        self.run_installer('--apply')
        self.assertEqual(self.last_before.call_args.kwargs, {'no_checkpoint': False})
        self.last_after.assert_called_once()
        self.assertEqual(self.last_after.call_args.args[2], 'install_dictation_key')
        self.run_installer('--apply', '--no-checkpoint')
        self.assertEqual(self.last_before.call_args.kwargs, {'no_checkpoint': True})
