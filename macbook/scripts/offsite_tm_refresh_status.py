"""Confirm that the Pi's offsite status describes the Time Machine run offsite_tm_refresh.zsh started.

Reads `offsite_backup.sh status` JSON on stdin; args: LABEL TARGET_KIND LAUNCHED_EPOCH (Pi clock).
A refused start (a remote pause, a busy job) leaves the previous run's status in place,
so a result counts only if it is newer than the launch and names this label, target and source.
Prints the result and cause; exits 0 only for a confirmed Time Machine success.
"""
import json
import sys

SOURCE = 'time-machine'


def main(stream, label, target_kind, launched):
    status = json.load(stream)
    cause = (status.get('last_result') or {}).get('cause', '')
    started = status.get('started')
    if not isinstance(started, (int, float)) or started < launched:
        earlier = f' (that earlier run ended: {cause})' if cause else ''
        print(f'unconfirmed: the Pi status is from an earlier run (started {started}); '
              f'this run did not start; see journalctl -u vanpi-offsite on the Pi{earlier}')
        return 1
    if status.get('label') != label or status.get('target_kind') != target_kind:
        print(f"unconfirmed: status names {status.get('label')} ({status.get('target_kind')}), "
              f'not {label} ({target_kind})')
        return 1
    source = (status.get('sources') or {}).get(SOURCE) or {}
    print(status.get('result'), source.get('result'), cause)
    return 0 if status.get('result') == 'ok' and source.get('result') == 'ok' else 1


if __name__ == '__main__':
    sys.exit(main(sys.stdin, sys.argv[1], sys.argv[2], float(sys.argv[3])))
