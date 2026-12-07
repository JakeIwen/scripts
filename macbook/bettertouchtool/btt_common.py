"""Shared read-only BTT database inspection and verified private snapshots.

No Apple Events, live database writes, restarts, or action execution on import.
Snapshots contain configuration metadata; external preset assets/preferences are
not included. Keep them private and out of Git.
"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import plistlib
import re
import sqlite3
import tempfile

ROOT = Path(__file__).resolve().parents[2]
MEDIA = "D9B0ED12-C4BE-4E74-B0DA-0CC3BE092289"
TRASH = "BT.D"  # the app scope of BTT's Trash
MEDIA_TOOLS = Path(
    os.environ.get("MAC_MEDIA_TOOLS") or "/Users/jacobr/dev/mac-media-tools"
).expanduser().resolve()


def current_database() -> Path:
    with Path('/Applications/BetterTouchTool.app/Contents/Info.plist').open('rb') as f:
        info = plistlib.load(f)
    name = 'btt_data_store.version_' + info['CFBundleShortVersionString'].replace('.', '_') + '_build_' + info['CFBundleVersion']
    result = Path.home() / 'Library/Application Support/BetterTouchTool' / name
    if not result.is_file():
        raise RuntimeError('Cannot identify current BTT database; no changes made.')
    return result


def connect(path):
    connection = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
    connection.row_factory = sqlite3.Row
    return connection


def records(path):
    connection = connect(path)
    try:
        rows = list(connection.execute('''SELECT Z_PK,ZUNIQUEIDENTIFIER,ZPARENT,ZBELONGSTOPRESET2,
            ZGESTURETYPE,ZACTION,ZORDER,ZENABLEDNEW,ZICONDATA3,ZACTIONDATA,ZLAUNCHPATH,ZADDITIONALACTIONSTRING
            FROM ZBTTBASEENTITY'''))
        by_pk = {r['Z_PK']: r['ZUNIQUEIDENTIFIER'] for r in rows}
        result = {}
        for row in rows:
            uid = row['ZUNIQUEIDENTIFIER']
            if not uid:
                continue
            if uid in result:
                raise RuntimeError('Duplicate stored BTT UUID; refusing changes.')
            record = dict(row)
            record['parent'] = by_pk.get(row['ZPARENT'])
            record['config'] = json.loads(bytes(row['ZICONDATA3'])[1:]) if row['ZICONDATA3'] else {}
            result[uid] = record
        return result
    finally:
        connection.close()


def _quoted_identifier(value: str) -> str:
    if not re.fullmatch(r'[A-Z0-9_]+', value):
        raise ValueError('Unsupported BTT relationship schema identifier.')
    return '"'+value+'"'


def _relationship_entity(column: str) -> int | None:
    match = re.match(r'^Z_(\d+)', column)
    return int(match.group(1)) if match else None


def entity_ids(connection: sqlite3.Connection) -> dict[str, int]:
    """Read the entity IDs used by Core Data relationship tables."""
    metadata_columns = {row['name'] for row in connection.execute('PRAGMA table_info(Z_PRIMARYKEY)')}
    if not {'Z_ENT', 'Z_NAME'} <= metadata_columns:
        raise ValueError('Unsupported BTT app-scope metadata schema.')
    entities = {str(row['Z_NAME']).upper(): int(row['Z_ENT'])
                for row in connection.execute('SELECT Z_ENT,Z_NAME FROM Z_PRIMARYKEY')}
    if 'APP' not in entities or 'GESTURE' not in entities:
        raise ValueError('Unsupported BTT app/gesture entity metadata.')
    return entities


def _app_relationship(connection: sqlite3.Connection, entities: dict[str, int]) -> tuple[str, str, str]:
    candidates = []
    for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        table = row['name']
        if 'APPS' not in table or 'GESTURES' not in table:
            continue
        columns = [item['name'] for item in
                   connection.execute('PRAGMA table_info('+_quoted_identifier(table)+')')]
        app = [name for name in columns if _relationship_entity(name) == entities['APP']]
        gesture = [name for name in columns if _relationship_entity(name) == entities['GESTURE']]
        if len(columns) == 2 and len(app) == 1 and len(gesture) == 1:
            candidates.append((table, app[0], gesture[0]))
    if len(candidates) != 1:
        raise ValueError('Unsupported or ambiguous BTT app-scope relationship schema.')
    return candidates[0]


def app_scopes(connection: sqlite3.Connection, entities: dict[str, int]) -> dict[int, list[str]]:
    """Return saved application bundle identifiers by trigger primary key."""
    table, app_column, trigger_column = _app_relationship(connection, entities)
    table_q, app_q, trigger_q = map(_quoted_identifier, (table, app_column, trigger_column))
    invalid = connection.execute(f'''SELECT COUNT(*) FROM {table_q} relationship
        LEFT JOIN ZBTTBASEENTITY app ON app.Z_PK=relationship.{app_q}
        LEFT JOIN ZBTTBASEENTITY trigger ON trigger.Z_PK=relationship.{trigger_q}
        WHERE app.Z_PK IS NULL OR trigger.Z_PK IS NULL OR app.Z_ENT<>(
            SELECT Z_ENT FROM Z_PRIMARYKEY WHERE UPPER(Z_NAME)='APP')
        OR trigger.Z_ENT<>(SELECT Z_ENT FROM Z_PRIMARYKEY WHERE UPPER(Z_NAME)='GESTURE')
        OR app.ZBUNDLEIDENTIFIER IS NULL OR app.ZBUNDLEIDENTIFIER='' ''').fetchone()[0]
    if invalid:
        raise ValueError('Invalid BTT app-scope relationship data.')
    scopes: dict[int, set[str]] = {}
    for row in connection.execute(f'''SELECT relationship.{trigger_q} trigger_pk,
            app.ZBUNDLEIDENTIFIER bundle FROM {table_q} relationship
            JOIN ZBTTBASEENTITY app ON app.Z_PK=relationship.{app_q}'''):
        scopes.setdefault(int(row['trigger_pk']), set()).add(row['bundle'])
    return {pk: sorted(bundles) for pk, bundles in scopes.items()}


def active_triggers(path, gesture_type):
    """Saved triggers of one type that BTT can fire: enabled, in an activated preset."""
    with closing(connect(path)) as connection:
        return [dict(row) for row in connection.execute('''SELECT t.* FROM ZBTTBASEENTITY t
            JOIN ZBTTBASEENTITY p ON t.ZBELONGSTOPRESET2=p.Z_PK
            WHERE t.ZGESTURETYPE=? AND p.ZACTIVATED<>0
              AND COALESCE(t.ZISENABLED,1)<>0 AND COALESCE(t.ZENABLEDNEW,1)<>0''', (gesture_type,))]


def check_entity(record, entity, preset):
    node = entity['node']
    if record['parent'] != entity['parent'] or record['ZGESTURETYPE'] != int(node['BTTTriggerType']):
        return 'incorrect saved parent/type'
    if record['ZBELONGSTOPRESET2'] != preset:
        return 'incorrect saved preset'
    if record['ZORDER'] != int(node.get('BTTOrder', 0)):
        return 'incorrect saved order'
    action = node.get('BTTPredefinedActionType')
    if action is not None and int(action) != record['ZACTION']:
        return 'incorrect saved action'
    for key in ('BTTMenuItemMinWidth','BTTMenuItemMaxWidth','BTTMenuItemMinHeight','BTTMenuItemMaxHeight'):
        wanted = node.get('BTTMenuConfig', {}).get(key)
        if wanted is not None and record['config'].get(key) != wanted:
            return 'incorrect saved size'
    wanted_data = node.get('BTTAdditionalActionData')
    if wanted_data:
        wanted_data = json.loads(wanted_data) if isinstance(wanted_data, str) else wanted_data
        saved_data = json.loads(record['ZACTIONDATA']) if record['ZACTIONDATA'] else {}
        if any(saved_data.get(k) != v for k, v in wanted_data.items()):
            return 'incorrect saved action payload'
    for key, column in [('BTTNamedTriggerToTrigger','ZLAUNCHPATH'),('BTTTerminalCommand','ZLAUNCHPATH'),
                        ('BTTShellTaskActionScript','ZLAUNCHPATH'),('BTTShellTaskActionConfig','ZADDITIONALACTIONSTRING')]:
        if key in node and node[key] != record[column]:
            return 'incorrect saved action command/configuration'
    return None


def disk_errors(path, plan):
    saved = records(path)
    preset = saved[MEDIA]['ZBELONGSTOPRESET2']
    errors = []
    for entity in plan['entities']:
        record = saved.get(entity['uuid'])
        reason = check_entity(record, entity, preset) if record else 'not saved'
        if reason:
            errors.append(entity['uuid'] + ': ' + reason)
    for change in plan['configChanges']:
        record = saved.get(change['uuid'])
        if not record or any(record['config'].get(k) != v for k, v in change['patch'].items()):
            errors.append(change['uuid'] + ': layout not saved')
    for item in plan['media']['BTTMenuItems']:
        record = saved.get(item['BTTUUID'])
        if not record or record['parent'] != MEDIA or record['ZORDER'] != int(item.get('BTTOrder',0)):
            errors.append(item['BTTUUID'] + ': existing main-menu position changed')
    return errors


def pending_config_changes(saved, changes):
    """Keep the full expectations for verification; send only unsaved keys."""
    result = []
    for change in changes:
        record = saved.get(change['uuid'])
        if not record:
            raise RuntimeError(change['uuid'] + ': layout target missing; no changes made.')
        patch = {key: value for key, value in change['patch'].items()
                 if record['config'].get(key) != value}
        if patch:
            result.append({'uuid': change['uuid'], 'patch': patch})
    return result


def backup_configuration(database, snapshot, prefix='btt-config-backup-', filename='backup.json', directory_root=None):
    if '/' in prefix or '\\' in prefix:
        raise ValueError('Backup prefix must not contain path separators.')
    if Path(filename).name != filename or filename in ('.', '..'):
        raise ValueError('Backup filename must be a simple filename.')
    parent = ROOT/'tmp' if directory_root is None else Path(directory_root)
    if not parent.is_dir() or parent.is_symlink():
        raise ValueError('Backup parent must be an existing real directory.')
    directory = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    path = directory/filename
    path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    if json.loads(path.read_text(encoding='utf-8')) != snapshot:
        raise RuntimeError('Export backup verification failed; no changes made.')
    path.chmod(0o600)
    source = connect(database)
    try:
        with closing(sqlite3.connect(directory/'configuration.sqlite')) as destination:
            source.backup(destination)
            if destination.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise RuntimeError('Configuration snapshot verification failed; no changes made.')
    finally:
        source.close()
    (directory/'configuration.sqlite').chmod(0o600)
    return path


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Read-only paths for BTT-adjacent tooling.')
    parser.add_argument('--media-tools', action='store_true', required=True)
    parser.parse_args()
    print(MEDIA_TOOLS)
