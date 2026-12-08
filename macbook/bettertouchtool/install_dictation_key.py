#!/usr/bin/env python3
"""Install F16 as a dictation toggle everywhere except Brave, through BTT's local socket API.

The key presses the frontmost app's Edit > Start Dictation (or Stop Dictation) item, which
sends DictationIM an explicit start that skips the checks that drop a Globe double-tap.
Brave keeps F16 for the Van TV key. No dictation setting is changed.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from btt_common import current_database, records
from btt_guard.installer_checkpoint import after_install, before_install
from editing_key_ids import BRAVE_BUNDLE, DICTATION_KEY_ID as TRIGGER, DICTATION_SCOPE_CONDITION as CONDITION
from text_editing_conditions import evaluate
import trigger_install as triggers

DIRECTORY = Path(__file__).resolve().parent
BACKUPS = DIRECTORY / '.local/dictation-key-backups'
LABEL = 'dictation key triggers'
# dictation_menu.js uses text_selection.js's selectionAttribute.
RUNTIME = tuple(str(DIRECTORY / name) for name in ('text_selection.js', 'dictation_menu.js'))
# The Van TV key owns F16 in Brave; the runtime also refuses Brave itself, so it is
# given the bundle id rather than retyping it.
RUNTIME_OPTIONS = {'brave': BRAVE_BUNDLE}
CONDITION_CASES = ((BRAVE_BUNDLE, False), ('com.apple.TextEdit', True), ('com.apple.finder', True), ('', True))


def action():
    return triggers.runtime_action('toggleDictation', 'runDictationMenu', RUNTIME_OPTIONS, 'Dictation key stopped', RUNTIME)


def definitions():
    """Wire records for add_new_trigger; the trigger is created disabled.

    It is global (add_new_trigger files every new trigger under Global), so the
    condition keeps it out of Brave.
    """
    return [triggers.keyboard_trigger(TRIGGER, triggers.F16, triggers.FUNCTION, CONDITION,
                                      'Dictation: F16 starts or stops dictation through the Edit menu outside Brave',
                                      action())]


def condition_errors():
    results = evaluate(CONDITION, [{'BTTActiveAppBundleIdentifier': app} for app, _ in CONDITION_CASES])['results']
    return ['condition %s in %r' % ('fires' if fired else 'misses', app or 'no app')
            for (app, fires), fired in zip(CONDITION_CASES, results) if fired != fires]


def dry_run():
    """Runs the runtime for the frontmost app without pressing anything; returns its JSON line."""
    sources = '\n'.join(Path(path).read_text(encoding='utf-8') for path in RUNTIME)
    script = sources + '\nrunDictationMenu(%s);\n' % json.dumps({**RUNTIME_OPTIONS, 'dryRun': True})
    output = subprocess.run(['/usr/bin/osascript', '-l', 'JavaScript', '-'], input=script,
                            capture_output=True, text=True, timeout=30)
    if output.returncode:
        raise RuntimeError('The dictation runtime failed: ' + output.stderr.strip())
    outcome = json.loads(output.stdout)
    if not outcome['ok']:
        raise RuntimeError(outcome['error'])
    return outcome['result']


def inspect(database, plan):
    record = records(database).get(TRIGGER)
    state = 'missing' if not record else 'enabled' if record['ZENABLEDNEW'] == 1 else 'disabled'
    print('%-9s %s (%s)' % (state, plan[0]['BTTGestureNotes'], TRIGGER))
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
    mode.add_argument('--disable', action='store_true', help='turn the key off, keeping it saved')
    mode.add_argument('--inspect', action='store_true', help='show saved state (default)')
    mode.add_argument('--dry-run', action='store_true',
                      help='print what the key would press in the frontmost app, pressing nothing')
    parser.add_argument('--no-checkpoint', action='store_true', help='do not advance BTT Guard after verification')
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.dry_run:
        print(dry_run())
        return 0
    database, plan = current_database(), definitions()
    if not (args.apply or args.disable):
        inspect(database, plan)
        return 0
    errors = condition_errors()
    if errors:
        raise RuntimeError('The trigger condition failed its truth table; no changes made:\n' + '\n'.join(errors))
    if args.apply and triggers.conflicts(database, plan):
        raise RuntimeError('Another enabled shortcut uses F16; no changes made. Run without --apply to inspect.')
    if args.apply and triggers.peer_scope_errors(database, plan):
        raise RuntimeError('The Van TV key overlaps this one; no changes made. Run without --apply to inspect.')
    baseline = before_install(no_checkpoint=args.no_checkpoint)
    if args.disable:
        touched = triggers.set_enabled(plan, 0)
        triggers.wait_disabled(database, plan, LABEL)
        print('Dictation key disabled.' if touched else 'Dictation key was already disabled or not installed.')
    else:
        touched = triggers.install(database, plan, LABEL, BACKUPS, 'dictation-key-')
        print('Verified saved dictation key.' if touched else 'Dictation key already installed, saved and enabled.')
    after_install(baseline, touched, 'install_dictation_key', wrote=bool(touched))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
