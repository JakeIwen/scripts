"""Exercise the Van TV installer with a temporary store and a fake socket."""
import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import btt
import install_vantv_key as installer
import trigger_install as triggers
from text_editing_conditions import evaluate


class VanTVKeyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / 'configuration.sqlite'
        self.backups = self.database.with_name('backups')
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.executescript('''CREATE TABLE ZBTTBASEENTITY (
                Z_PK INTEGER, ZUNIQUEIDENTIFIER TEXT, ZPARENT INTEGER,
                ZBELONGSTOPRESET2 INTEGER, ZGESTURETYPE INTEGER, ZACTION INTEGER,
                ZORDER INTEGER, ZENABLEDNEW INTEGER, ZICONDATA3 BLOB, ZACTIONDATA TEXT,
                ZLAUNCHPATH TEXT, ZADDITIONALACTIONSTRING TEXT, ZKEYCODE INTEGER,
                ZMODIFIERKEYS INTEGER, ZTRIGGERONDOWN INTEGER, ZISENABLED INTEGER,
                ZSHORTCUT TEXT, ZCONDITIONS BLOB, ZACTIVATED INTEGER, Z_ENT INTEGER, ZBUNDLEIDENTIFIER TEXT);
                CREATE TABLE Z_PRIMARYKEY (Z_ENT INTEGER,Z_NAME TEXT);
                INSERT INTO Z_PRIMARYKEY VALUES (2,'Gesture'),(9,'App');
                CREATE TABLE Z_2APPS_GESTURES (Z_2GESTURES INTEGER,Z_9APPS_GESTURES INTEGER);
                INSERT INTO ZBTTBASEENTITY (Z_PK,Z_ENT,ZBUNDLEIDENTIFIER) VALUES
                    (3,9,'BT.G'),(4,9,'org.mozilla.firefox');
                INSERT INTO ZBTTBASEENTITY (Z_PK,ZUNIQUEIDENTIFIER,ZACTIVATED) VALUES (1,'preset',1);''')
        self.runtime = None
        self.seen_backups = set()

    def socket(self, command, **params):
        if command == 'get_trigger':
            return json.dumps({key: value for key, value in (self.runtime or {}).items()
                               if key not in ('BTTPredefinedActionType', 'BTTAppBundleIdentifier')})
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            if command == 'add_new_trigger':
                payload = json.loads(params['json'])
                self.assertEqual(payload['BTTEnabled'], 0)
                backup, = set(self.backups.glob('*/configuration.sqlite')) - self.seen_backups
                with contextlib.closing(sqlite3.connect(backup)) as snapshot:
                    self.assertEqual(snapshot.execute('SELECT COUNT(*) FROM ZBTTBASEENTITY WHERE ZUNIQUEIDENTIFIER=?',
                                                      (installer.TRIGGER,)).fetchone(), (bool(self.seen_backups),))
                self.seen_backups.add(backup)
                self.runtime = payload
                db.execute('''INSERT INTO ZBTTBASEENTITY (
                    Z_PK,ZUNIQUEIDENTIFIER,ZBELONGSTOPRESET2,ZGESTURETYPE,ZACTION,ZENABLEDNEW,
                    ZKEYCODE,ZMODIFIERKEYS,ZTRIGGERONDOWN,ZISENABLED,ZSHORTCUT,ZCONDITIONS,ZICONDATA3,Z_ENT)
                    VALUES (2,?,1,?,-1,0,?,?,?,0,?,?,?,2)''',
                           (payload['BTTUUID'], payload['BTTTriggerType'],
                            payload['BTTShortcutKeyCode'], payload['BTTShortcutModifierKeys'],
                            payload['BTTTriggerOnDown'], payload['BTTShortcutToSend'],
                            payload['BTTTriggerConditionsFormat'],
                            b'\x01' + json.dumps(payload['BTTAdditionalDataJSON']).encode()))
                db.execute('INSERT INTO Z_2APPS_GESTURES VALUES (2,3)')
            elif command == 'delete_trigger':
                self.assertEqual(params['uuid'], self.runtime['BTTUUID'])
                self.runtime = None
                db.execute('DELETE FROM Z_2APPS_GESTURES WHERE Z_2GESTURES=2')
                db.execute('DELETE FROM ZBTTBASEENTITY WHERE Z_PK=2')
            elif command == 'update_trigger':
                payload = json.loads(params['json'])
                self.assertEqual(params['uuid'], self.runtime['BTTUUID'])
                self.runtime.update(payload)
                db.execute('UPDATE ZBTTBASEENTITY SET ZENABLEDNEW=?,ZISENABLED=? WHERE Z_PK=2',
                           (payload['BTTEnabled'], payload['BTTEnabled2']))
            else:
                self.fail(f'Unexpected socket command {command}')
        return ''

    def run_installer(self, *args, writes=None):
        output = io.StringIO()
        with patch.object(installer, 'current_database', return_value=self.database), \
                patch.object(installer, 'BACKUPS', self.backups), \
                patch.object(installer.os, 'umask'), \
                patch.object(triggers.btt_socket, 'call', side_effect=self.socket) as call, \
                contextlib.redirect_stdout(output):
            self.assertEqual(installer.main(args), 0)
            if writes is not None:
                self.assertEqual([c.args[0] for c in call.call_args_list if c.args[0] != 'get_trigger'], writes)
            if not args:
                call.assert_not_called()
        return output.getvalue()

    def test_dispatch_modes(self):
        for mode in ('--inspect', '--apply', '--disable'):
            argv = ['vantv-key'] if mode == '--inspect' else ['vantv-key', mode]
            self.assertEqual(btt.command_for(btt.parser().parse_args(argv))[-2:],
                             [str(btt.DIRECTORY / 'install_vantv_key.py'), mode])

    def test_scope_and_native_shortcut(self):
        wanted, = installer.definitions()
        # The remapped F16 arrives with the Function flag; a zero-modifier trigger misses it.
        self.assertEqual((wanted['BTTShortcutKeyCode'], wanted['BTTShortcutModifierKeys']), (106, 8388608))
        self.assertEqual((wanted['BTTPredefinedActionType'], wanted['BTTShortcutToSend']), (264, '56,59,9'))
        self.assertTrue(wanted['BTTAdditionalDataJSON'][triggers.PASSTHROUGH])
        cases = [{'BTTActiveAppBundleIdentifier': app}
                 for app in ('com.brave.Browser', 'com.apple.finder', 'org.mozilla.firefox', '')]
        self.assertEqual(evaluate(wanted['BTTTriggerConditionsFormat'], cases)['results'],
                         [True, False, False, False])
        self.assertIn('BTTShortcutToSend', triggers.export_errors(wanted, {**wanted, 'BTTShortcutToSend': '15'}))
        self.assertIn('application scope', triggers.export_errors(
            wanted, {**wanted, 'BTTAppBundleIdentifier': 'org.mozilla.firefox'}))

    def test_apply_is_verified_and_idempotent_then_disable_keeps_record(self):
        self.assertIn('missing', self.run_installer())
        self.assertIn('Verified saved Van TV key.', self.run_installer('--apply', writes=['add_new_trigger', 'update_trigger']))
        self.assertIn('enabled state verified', self.run_installer())
        self.assertIn('already installed', self.run_installer('--apply', writes=[]))
        self.assertIn('Van TV key disabled.', self.run_installer('--disable', writes=['update_trigger']))
        self.assertIn('disabled', self.run_installer())
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE ZBTTBASEENTITY SET ZSHORTCUT='15' WHERE Z_PK=2")
        self.assertIn('saved scope/action differs', self.run_installer())

    def test_apply_repairs_scope_move_even_when_export_omits_app(self):
        self.run_installer('--apply')
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute('UPDATE Z_2APPS_GESTURES SET Z_9APPS_GESTURES=4 WHERE Z_2GESTURES=2')
        self.assertIn('saved application scope differs', self.run_installer())
        self.assertIn('Verified saved Van TV key.',
                      self.run_installer('--apply', writes=['delete_trigger', 'add_new_trigger', 'update_trigger']))
        self.assertIn('enabled state verified', self.run_installer())

    def test_disable_succeeds_without_repairing_an_edited_chord(self):
        self.run_installer('--apply')
        self.runtime['BTTShortcutToSend'] = '15'
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE ZBTTBASEENTITY SET ZSHORTCUT='15' WHERE Z_PK=2")
        with patch.object(triggers.time, 'sleep', side_effect=AssertionError('disable waited for the chord')) as sleep:
            self.assertIn('Van TV key disabled.', self.run_installer('--disable', writes=['update_trigger']))
            sleep.assert_not_called()
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute('SELECT ZENABLEDNEW,ZISENABLED,ZSHORTCUT FROM ZBTTBASEENTITY WHERE Z_PK=2')
                             .fetchone(), (0, 0, '15'))

    def test_conflict_prevents_apply_before_mutations(self):
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute('''INSERT INTO ZBTTBASEENTITY (Z_PK,ZUNIQUEIDENTIFIER,ZBELONGSTOPRESET2,
                ZGESTURETYPE,ZKEYCODE,ZMODIFIERKEYS,ZISENABLED,ZENABLEDNEW) VALUES (2,'other',1,0,106,?,1,1)''',
                       (installer.FN,))
        self.assertIn('conflict', self.run_installer())
        with self.assertRaisesRegex(RuntimeError, 'Another enabled shortcut uses F16'):
            self.run_installer('--apply')
        self.assertFalse(self.backups.exists())
        self.assertIsNone(self.runtime)
