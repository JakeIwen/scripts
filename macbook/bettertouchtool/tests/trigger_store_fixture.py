"""A temporary BTT store plus a socket fake that writes into it, for keyboard-trigger installer tests.

Not discovered as a test (name does not start with test_). One trigger is created through
add_new_trigger at Z_PK 2; other rows are inserted with add_trigger_row.
"""
import contextlib
import json
import sqlite3

import trigger_install as triggers

SCHEMA = '''CREATE TABLE ZBTTBASEENTITY (
    Z_PK INTEGER, ZUNIQUEIDENTIFIER TEXT, ZPARENT INTEGER,
    ZBELONGSTOPRESET2 INTEGER, ZGESTURETYPE INTEGER, ZACTION INTEGER,
    ZORDER INTEGER, ZENABLEDNEW INTEGER, ZICONDATA3 BLOB, ZACTIONDATA TEXT,
    ZLAUNCHPATH TEXT, ZADDITIONALACTIONSTRING TEXT, ZKEYCODE INTEGER,
    ZMODIFIERKEYS INTEGER, ZTRIGGERONDOWN INTEGER, ZISENABLED INTEGER,
    ZSHORTCUT TEXT, ZCONDITIONS BLOB, ZACTIVATED INTEGER, Z_ENT INTEGER, ZBUNDLEIDENTIFIER TEXT);
    CREATE TABLE Z_PRIMARYKEY (Z_ENT INTEGER,Z_NAME TEXT);
    INSERT INTO Z_PRIMARYKEY VALUES (2,'Gesture'),(9,'App');
    CREATE TABLE Z_2APPS_GESTURES (Z_2GESTURES INTEGER,Z_9APPS_GESTURES INTEGER);
    INSERT INTO ZBTTBASEENTITY (Z_PK,Z_ENT,ZBUNDLEIDENTIFIER) VALUES (3,9,'BT.G'),(4,9,'org.mozilla.firefox');
    INSERT INTO ZBTTBASEENTITY (Z_PK,ZUNIQUEIDENTIFIER,ZACTIVATED) VALUES (1,'preset',1);'''


def create_store(path):
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA)


def add_trigger_row(path, pk, uid, keycode, modifiers, enabled=1):
    """An enabled-by-default keyboard trigger in the active preset, filed under Global."""
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute('''INSERT INTO ZBTTBASEENTITY (Z_PK,ZUNIQUEIDENTIFIER,ZBELONGSTOPRESET2,ZGESTURETYPE,
            ZKEYCODE,ZMODIFIERKEYS,ZISENABLED,ZENABLEDNEW) VALUES (?,?,1,0,?,?,?,?)''',
                   (pk, uid, keycode, modifiers, enabled, enabled))
        db.execute('INSERT INTO Z_2APPS_GESTURES VALUES (?,3)', (pk,))


class SocketFake:
    """Stands in for btt_socket.call; the one trigger it holds lives at Z_PK 2 in `database`."""

    def __init__(self, database):
        self.database, self.runtime, self.writes = database, None, []
        self.peers = {}  # uuid -> runtime export of another trigger

    def __call__(self, command, **params):
        if command == 'get_trigger':
            if params['uuid'] in self.peers:
                return json.dumps(self.peers[params['uuid']])
            if not self.runtime or params['uuid'] != self.runtime['BTTUUID']:
                return '{}'
            # Exports omit the app scope, and the action type of a native Send Keyboard Shortcut.
            omitted = {'BTTAppBundleIdentifier'}
            if (self.runtime or {}).get('BTTPredefinedActionType') == triggers.SEND_SHORTCUT:
                omitted.add('BTTPredefinedActionType')
            return json.dumps({key: value for key, value in (self.runtime or {}).items() if key not in omitted})
        self.writes.append(command)
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            if command == 'add_new_trigger':
                payload = json.loads(params['json'])
                self.runtime = payload
                db.execute('''INSERT INTO ZBTTBASEENTITY (
                    Z_PK,ZUNIQUEIDENTIFIER,ZBELONGSTOPRESET2,ZGESTURETYPE,ZACTION,ZENABLEDNEW,
                    ZKEYCODE,ZMODIFIERKEYS,ZTRIGGERONDOWN,ZISENABLED,ZSHORTCUT,ZCONDITIONS,ZICONDATA3,ZACTIONDATA,Z_ENT)
                    VALUES (2,?,1,?,?,0,?,?,?,0,?,?,?,?,2)''',
                           (payload['BTTUUID'], payload['BTTTriggerType'], payload['BTTPredefinedActionType'],
                            payload['BTTShortcutKeyCode'], payload['BTTShortcutModifierKeys'],
                            payload['BTTTriggerOnDown'], payload.get('BTTShortcutToSend'),
                            payload['BTTTriggerConditionsFormat'],
                            b'\x01' + json.dumps(payload['BTTAdditionalDataJSON']).encode(),
                            json.dumps(payload['BTTAdditionalActionData'])))
                db.execute('INSERT INTO Z_2APPS_GESTURES VALUES (2,3)')
            elif command == 'delete_trigger':
                assert params['uuid'] == self.runtime['BTTUUID'], 'delete_trigger aimed at ' + params['uuid']
                self.runtime = None
                db.execute('DELETE FROM Z_2APPS_GESTURES WHERE Z_2GESTURES=2')
                db.execute('DELETE FROM ZBTTBASEENTITY WHERE Z_PK=2')
            elif command == 'update_trigger':
                payload = json.loads(params['json'])
                assert params['uuid'] == self.runtime['BTTUUID'], 'update_trigger aimed at ' + params['uuid']
                self.runtime.update(payload)
                db.execute('UPDATE ZBTTBASEENTITY SET ZENABLEDNEW=?,ZISENABLED=? WHERE Z_PK=2',
                           (payload['BTTEnabled'], payload['BTTEnabled2']))
            else:
                raise AssertionError(f'Unexpected socket command {command}')
        return ''
