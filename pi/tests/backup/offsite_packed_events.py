"""Scripted restic progress lines and status waits for the packed-bytes counter tests.

The counter reads restic's per-item `verbose_status` lines (backup --verbose=2).
Every line built here names a sentinel path in `item`, so a test can prove the
path reaches no output, state, history or notification.
"""
import json
import time


KEY = 'packed_bytes_finished_items'
SENTINEL = 'SENTINEL-packed-item'
ITEM = f'/media/{SENTINEL}/private folder/name.txt'


def finished(action, data, metadata):
    """One verbose_status line as restic 0.19.1 writes it for a finished file or folder."""
    return {'message_type': 'verbose_status', 'action': action, 'item': ITEM, 'duration': 0.25,
            'data_size': data * 3, 'data_size_in_repo': data, 'metadata_size': metadata * 2,
            'metadata_size_in_repo': metadata, 'total_files': 1}


def status(done):
    return {'message_type': 'status', 'bytes_done': done, 'total_bytes': 10_000, 'seconds_elapsed': 5}


def scan_finished():
    """The scanner's own verbose_status line: zero counters and an empty item."""
    return {'message_type': 'verbose_status', 'action': 'scan_finished', 'item': '', 'duration': 0.5,
            'data_size': 0, 'data_size_in_repo': 0, 'metadata_size': 0, 'metadata_size_in_repo': 0,
            'total_files': 3}


def malformed():
    """Lines a counter must skip: each would add 1000 or more if it were counted."""
    good = finished('new', 1000, 1000)
    rows = []
    for field in ('data_size_in_repo', 'metadata_size_in_repo'):
        # True is an int to isinstance(), and 1.5 or '5' sum without raising in some code.
        rows.extend({**good, field: value} for value in (True, -1, 1.5, {}, [], '5', None))
        rows.append({key: value for key, value in good.items() if key != field})
    rows.extend({**good, 'action': value} for value in ({}, [], None, 'New'))
    rows.append({key: value for key, value in good.items() if key != 'action'})
    rows.append(finished('removed', 1000, 1000))
    return rows


def read_status(f):
    try:
        return json.loads((f.cfg.state / 'status.json').read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def wait_for_status(case, f, child, predicate, message, timeout=60):
    """Poll status.json until predicate holds; fail at once if the run exits first."""
    deadline = time.monotonic() + timeout
    while True:
        state = read_status(f)
        if state is not None and predicate(state):
            return state
        if child.poll() is not None:
            case.fail(message + ': ' + ''.join(child.communicate()))
        case.assertLess(time.monotonic(), deadline, message)
        time.sleep(0.05)


def stop_on_cleanup(case, child, release=None):
    """A failing test never leaves a held fake restic or a running CLI behind."""
    def stop():
        if release is not None:
            release.touch()
        if child.poll() is None:
            child.kill()
            child.communicate()
    case.addCleanup(stop)


def latest(f, name):
    return json.loads((f.cfg.state / 'history.json').read_text())[f.label][name]['latest']
