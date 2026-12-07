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
                ZSHORTCUT TEXT, ZCONDITIONS BLOB, ZACTIVATED INTEGER);
                INSERT INTO ZBTTBASEENTITY (Z_PK,ZUNIQUEIDENTIFIER,ZACTIVATED) VALUES (1,'preset',1);''')
        self.runtime = None

    def socket(self, command, **params):
        if command == 'get_trigger':
            return json.dumps({key: value for key, value in (self.runtime or {}).items()
                               if key != 'BTTPredefinedActionType'})
        payload = json.loads(params['json'])
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            if command == 'add_new_trigger':
                self.assertEqual(payload['BTTEnabled'], 0)
                backup, = self.backups.glob('*/configuration.sqlite')
                with contextlib.closing(sqlite3.connect(backup)) as snapshot:
                    self.assertEqual(snapshot.execute('SELECT COUNT(*) FROM ZBTTBASEENTITY').fetchone(), (1,))
                self.runtime = payload
                db.execute('''INSERT INTO ZBTTBASEENTITY (
                    Z_PK,ZUNIQUEIDENTIFIER,ZBELONGSTOPRESET2,ZGESTURETYPE,ZACTION,ZENABLEDNEW,
                    ZKEYCODE,ZMODIFIERKEYS,ZTRIGGERONDOWN,ZISENABLED,ZSHORTCUT,ZCONDITIONS,ZICONDATA3)
                    VALUES (2,?,1,?,-1,0,?,?,?,0,?,?,?)''',
                           (payload['BTTUUID'], payload['BTTTriggerType'],
                            payload['BTTShortcutKeyCode'], payload['BTTShortcutModifierKeys'],
                            payload['BTTTriggerOnDown'], payload['BTTShortcutToSend'],
                            payload['BTTTriggerConditionsFormat'],
                            b'\x01' + json.dumps(payload['BTTAdditionalDataJSON']).encode()))
            elif command == 'update_trigger':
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
        self.assertEqual((wanted['BTTShortcutKeyCode'], wanted['BTTShortcutModifierKeys']), (106, 0))
        self.assertEqual((wanted['BTTPredefinedActionType'], wanted['BTTShortcutToSend']), (264, '56,59,9'))
        self.assertTrue(wanted['BTTAdditionalDataJSON'][triggers.PASSTHROUGH])
        cases = [{'BTTActiveAppBundleIdentifier': app}
                 for app in ('com.brave.Browser', 'com.apple.finder', 'org.mozilla.firefox', '')]
        self.assertEqual(evaluate(wanted['BTTTriggerConditionsFormat'], cases)['results'],
                         [True, False, False, False])
        self.assertIn('BTTShortcutToSend', triggers.export_errors(wanted, {**wanted, 'BTTShortcutToSend': '15'}))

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

    def test_conflict_prevents_apply_before_mutations(self):
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute('''INSERT INTO ZBTTBASEENTITY (Z_PK,ZUNIQUEIDENTIFIER,ZBELONGSTOPRESET2,
                ZGESTURETYPE,ZKEYCODE,ZMODIFIERKEYS,ZISENABLED,ZENABLEDNEW) VALUES (2,'other',1,0,106,0,1,1)''')
        self.assertIn('conflict', self.run_installer())
        with self.assertRaisesRegex(RuntimeError, 'Another enabled shortcut uses F16'):
            self.run_installer('--apply')
        self.assertFalse(self.backups.exists())
        self.assertIsNone(self.runtime)
