#!/usr/bin/env python3
"""Remap F16 to Control+Shift+V in Brave for the Van TV side panel."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from btt_common import current_database, records
from editing_key_ids import VANTV_KEY_ID as TRIGGER, VANTV_SCOPE_CONDITION
import trigger_install as triggers

BACKUPS = Path(__file__).resolve().parent / '.local/vantv-key-backups'
LABEL = 'Van TV key'
F16, FN = triggers.F16, triggers.FUNCTION
# BTT's native Send Keyboard Shortcut lists modifier key codes before the key:
# left Shift (56), left Control (59), V (9).
SEND_SHORTCUT = '56,59,9'


def definitions():
    # BTT's add_new_trigger files triggers under Global. Match the active app
    # explicitly and keep the helper's pass-through on condition mismatch.
    wanted = triggers.keyboard_trigger(TRIGGER, F16, FN, VANTV_SCOPE_CONDITION,
                                      'Van TV: F16 sends Control+Shift+V in Brave', {})
    wanted.pop('BTTAdditionalActionData')
    wanted.update(BTTPredefinedActionType=triggers.SEND_SHORTCUT, BTTShortcutToSend=SEND_SHORTCUT)
    return [wanted]


def inspect(database, plan):
    record = records(database).get(TRIGGER)
    state = 'missing' if not record else 'enabled' if record['ZENABLEDNEW'] == 1 else 'disabled'
    print(f"{state:9s} {plan[0]['BTTGestureNotes']} ({TRIGGER})")
    if record:
        errors = triggers.saved_errors(database, plan, int(state == 'enabled'))
        print('saved     ' + ('; '.join(errors) if errors else
                              'application scope, key, action, condition presence and enabled state verified'))
    for uid in triggers.conflicts(database, plan):
        print('conflict  another enabled shortcut uses F16: ' + uid)
    for error in triggers.peer_scope_errors(database, plan):
        print('conflict  overlapping F16 peer ' + error)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true', help='install or repair, then enable')
    mode.add_argument('--disable', action='store_true', help='turn the remap off, keeping it saved')
    mode.add_argument('--inspect', action='store_true', help='show saved state (default)')
    args = parser.parse_args(argv)
    os.umask(0o077)
    database, plan = current_database(), definitions()
    if args.apply:
        if triggers.conflicts(database, plan):
            raise RuntimeError('Another enabled shortcut uses F16; no changes made. Run without --apply to inspect.')
        if triggers.peer_scope_errors(database, plan):
            raise RuntimeError('The dictation key overlaps this one; no changes made. Run without --apply to inspect.')
        touched = triggers.install(database, plan, LABEL, BACKUPS, 'vantv-key-')
        print('Verified saved Van TV key.' if touched else 'Van TV key already installed, saved and enabled.')
    elif args.disable:
        touched = triggers.set_enabled(plan, 0)
        triggers.wait_disabled(database, plan, LABEL)
        print('Van TV key disabled.' if touched else 'Van TV key was already disabled or not installed.')
    else:
        inspect(database, plan)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
