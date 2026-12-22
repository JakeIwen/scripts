"""Daily, read-only schedule inspection with a separate bounded alert ledger."""
from contextlib import contextmanager
import fcntl
import os
import subprocess
import sys
import time

from backup_locks import TIME_MACHINE
from offsite_config import Config, SCHEMA
from offsite_control import load_intent, read_control
from offsite_repository import durable_json, private_directory
from offsite_schedule_state import INDEFINITE, BACKOFF, ORDER, TICK, TM_LIMIT, WEEK, Reason, active_hold
from offsite_schedule_state import load_progress, load_schedule
from offsite_tm_state import CAPACITY_ALERT, capacity_warning, mode
from protected_json import MISSING, read_protected_json

UNIT = 'vanpi-offsite-auto'
ALERT_FILE = 'schedule-alert.json'
STALE_SECONDS = WEEK + 86400
SYSTEMCTL_TIMEOUT = 5
NOTIFY_TIMEOUT = 20
TIMER_PROPERTIES = ('LoadState', 'UnitFileState', 'ActiveState')
STATIC_CODES = frozenset({'schedule-invalid', 'timer-without-opt-in', 'timer-inactive',
                          'service-failed', 'service-unknown', 'control-invalid',
                          'progress-invalid', 'source-intent-invalid', Reason.EXHAUSTED.value})
STATE_ERRORS = (OSError, RuntimeError, ValueError)
RETRY = (f'The timer wakes about a minute after the service becomes inactive. Network waits are checked '
         f'about once a minute; other skips can defer a full check up to {TICK // 60} minutes. '
         f'Recorded failures back off {", ".join(str(seconds // 60) for seconds in BACKOFF)} minutes in sequence; '
         'a source runs only when its admission checks pass.')


def systemd_properties(unit, properties):
    try:
        result = subprocess.run(
            ['/usr/bin/systemctl', 'show', '--no-pager', *(f'--property={p}' for p in properties), unit],
            capture_output=True, timeout=SYSTEMCTL_TIMEOUT, check=False,
        )
        rows = [line.split('=', 1) for line in result.stdout.decode('ascii').splitlines()]
        if len(rows) != len(properties) or any(len(row) != 2 for row in rows):
            return {}
        values = dict(rows)
        if values.keys() == set(properties) and (result.returncode == 0 or
                                                  values.get('LoadState') == 'not-found'):
            return values
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        pass
    return {}


def timer_armed(timer):
    return (timer.get('UnitFileState') in ('enabled', 'enabled-runtime') or
            timer.get('ActiveState') in ('active', 'activating', 'reloading'))


def inspect(cfg, now, unit_properties):
    """Return problems and whether to reconcile an existing alert ledger."""
    problems = {}
    try:
        schedule = load_schedule(cfg)
    except STATE_ERRORS:
        return {'schedule-invalid': 'Offsite schedule opt-in is invalid or unreadable; check state and clock before retrying.'}, True

    try:
        intent = load_intent(cfg, schedule)
    except STATE_ERRORS:
        problems['source-intent-invalid'] = 'Offsite source controls are invalid or mismatched; repair them before retrying.'
        intent = None
    timer = unit_properties(f'{UNIT}.timer', TIMER_PROPERTIES)
    if schedule is None or not schedule['enabled']:
        if timer_armed(timer):
            problems['timer-without-opt-in'] = ('Offsite timer is armed without an enabled opt-in; '
                                               'disable the timer or restore the opt-in before retrying.')
        # Reconcile a prior mismatch only when the timer was actually observed.
        # The healthy old-host path never creates a ledger or state directory.
        return problems, bool(problems or timer)

    if (timer.get('LoadState'), timer.get('UnitFileState'), timer.get('ActiveState')) != ('loaded', 'enabled', 'active'):
        problems['timer-inactive'] = 'Cannot confirm the offsite timer is enabled and active; inspect it before retrying.'
    service = unit_properties(f'{UNIT}.service', ('LoadState', 'Result'))
    if service.get('LoadState') != 'loaded' or not service.get('Result'):
        problems['service-unknown'] = 'Cannot confirm the offsite service result; inspect the unit before retrying.'
    elif service['Result'] not in ('success', 'exec-condition'):
        problems['service-failed'] = ('The offsite service failed outside its recorded outcomes; '
                                      'inspect the service journal before retrying.')

    try:
        control = read_control(cfg, schedule['label'])
        if control is None or control['repo_id'] != schedule['repo_id']:
            raise ValueError('Offsite control does not match the schedule')
        paused = control['paused']
    except STATE_ERRORS:
        problems['control-invalid'] = 'Offsite remote control is missing, invalid or for another repository; repair it before retrying.'
        paused = False

    try:
        progress = load_progress(cfg, schedule)
    except STATE_ERRORS:
        problems['progress-invalid'] = 'Offsite schedule progress is invalid, unreadable or ahead of the clock; check state and clock before retrying.'
    else:
        problems.update(source_problems(schedule, progress, now, paused=paused, intent=intent))
        if problems and not paused:
            add_retry_context(problems, progress, now)
    if paused and problems:
        problems['control-paused'] = 'Remote offsite is paused; explicit manual resume is required before any source can retry.'
    return problems, True


def source_problems(schedule, progress, now, *, paused, intent=None):
    problems = {}
    for name, row in progress['sources'].items():
        if name == TIME_MACHINE and row['tm_deadlines'] == TM_LIMIT:
            problems[Reason.EXHAUSTED.value] = (f'Time Machine reached {TM_LIMIT} scheduled run deadlines; '
                                                'an explicit admin reset is required before another scheduled attempt.')
        last = row['last_ok'] if row['last_ok'] is not None else schedule['enabled_at']
        if now - last <= STALE_SECONDS:
            continue
        hold = active_hold(intent['sources'][name], now) if intent else None
        if hold == INDEFINITE:
            problems[f'held-{name}'] = (f'Offsite {name} remains paused indefinitely and has no verified '
                                        'scheduled backup in more than 8 days; resume its schedule when ready.')
        elif hold is None and not paused:
            message = f'Offsite {name} is overdue: no verified scheduled backup in more than 8 days.'
            if name == TIME_MACHINE:
                message += (' For a new capture the image must close naturally. With staging enabled, a sealed '
                            'image can upload while the Mac uses the share; freshness then follows capture time.')
                if row['retry_at'] > now and row['tm_deadlines'] < TM_LIMIT:
                    hours = (row['retry_at'] - now + 3599) // 3600
                    message += f' The current reservation has about {hours} hour(s) left.'
            problems[f'stale-{name}'] = message
    return problems


def add_retry_context(problems, progress, now):
    if progress['last_reason'] not in (None, Reason.OK):
        problems['last-reason'] = f"Last recorded schedule reason: {progress['last_reason']}."
    if progress['next_at'] > now:
        minutes = (progress['next_at'] - now + 59) // 60
        if progress['last_reason'] == Reason.NETWORK:
            problems['backoff'] = f'At this check, the network retry floor had {minutes} minute(s) left.'
        else:
            problems['backoff'] = f'At this check, global backoff still had {minutes} minute(s) left.'


@contextmanager
def alert_directory(cfg):
    private_directory(cfg.state, cfg.owner)
    fd = os.open(cfg.state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        # No extra lock file or job lock: only simultaneous watchdogs compete.
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def load_alert(path, allowed):
    record = read_protected_json(path, 'Unsafe offsite alert ledger')
    if record is MISSING:
        return set(), None
    if (not isinstance(record, dict) or set(record) != {'schema', 'keys', 'sent_at'}
            or type(record['schema']) is not int or record['schema'] != SCHEMA
            or not isinstance(record['keys'], list) or len(record['keys']) > len(allowed)
            or any(not isinstance(key, str) or key not in allowed for key in record['keys'])
            or len(set(record['keys'])) != len(record['keys'])
            or type(record['sent_at']) is not int or record['sent_at'] < 0):
        raise ValueError('Invalid offsite alert ledger')
    return set(record['keys']), record['sent_at']


def alert(cfg, problems, notify, now, *, filename=ALERT_FILE, codes=STATIC_CODES):
    path = cfg.state / filename
    if not problems and not (path.exists() or path.is_symlink()):
        return
    allowed = codes | {f'{prefix}-{name}' for prefix in ('stale', 'held') for name in ORDER}
    keys = problems.keys() & allowed
    with alert_directory(cfg) as locked:
        if not locked:
            return
        previous, sent_at = load_alert(path, allowed)
        if keys and (keys - previous or sent_at is None or now - sent_at >= WEEK):
            notify('\n'.join([*problems.values(), RETRY]))
            sent_at = now
        elif previous == keys:
            return
        durable_json(path, {'schema': SCHEMA, 'keys': sorted(keys), 'sent_at': sent_at})


def check_staging(cfg, notify, now):
    # The legacy watchdog rejects unknown alert keys; preserve rollback compatibility.
    schedule = load_schedule(cfg)
    if not schedule or not schedule['enabled']:
        return
    problems = {}
    try:
        mode(cfg, schedule, load_progress(cfg, schedule))
        if capacity_warning(cfg, schedule):
            problems['capacity'] = ('Time Machine staging ran short of space on bigboi. Direct NAS backup remains '
                                    'enabled; it can restart checking after a drive. Review free space and reset '
                                    'staging before re-enabling it.')
    except STATE_ERRORS:
        problems['checkpoint'] = ('Time Machine staging state is unreadable, resetting or inconsistent. '
                                  'Inspect the private checkpoint before retrying; do not discard a saved capture.')
    for message in problems.values():
        print('  offsite: ' + message)
    alert(cfg, problems, notify, now, filename=CAPACITY_ALERT, codes=frozenset({'capacity', 'checkpoint'}))


def check(cfg, notify, *, now, unit_properties=systemd_properties):
    problems, participate = inspect(cfg, now, unit_properties)
    for message in problems.values():
        print(f'  offsite: {message}')
    if participate:
        alert(cfg, problems, notify, now)
        if not problems.keys() & {'schedule-invalid', 'progress-invalid'}:
            check_staging(cfg, notify, now)


def main(notifier):
    def notify(body):
        subprocess.run([notifier, 'vanpi offsite schedule watchdog', body, 'high', 'rotating_light'],
                       timeout=NOTIFY_TIMEOUT, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    try:
        check(Config.from_environment(), notify, now=int(time.time()))
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
        print('  offsite: watchdog could not read state, record an alert or send the notification.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
