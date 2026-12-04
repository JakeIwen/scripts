"""Idle shutdown: stop the lane's VM once nothing has used it for a while.

Every `up`, `test` and `shell` records its use under the lane lock and arms one
detached reaper before touching the VM; the reaper stops the VM after
IDLE_SECONDS without use, so a finished (or killed) run doesn't keep 8 CPUs
and 8 GiB reserved for days.
"""
import fcntl
import subprocess
import sys
import time
from pathlib import Path

from . import lima

STATE_DIR = Path.home() / '.local/state/linux-test-lane'
LAST_USED = STATE_DIR / 'last-used'
REAPER_LOCK = STATE_DIR / 'reaper.lock'
REAPER_LOG = STATE_DIR / 'reaper.log'
REAPER_LOG_MAX_BYTES = 64 * 1024
IDLE_SECONDS = 10 * 60
# The reaper wakes this often to see open shells; a shell's idle window therefore
# starts at most this long before the shell closed.
POLL_SECONDS = 60
MAX_RETRY_SECONDS = 10 * 60


def mark_used(now=time.time):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LAST_USED.write_text(f'{now():.0f}\n')


def last_used():
    try:
        return float(LAST_USED.read_text())
    except (OSError, ValueError):
        return 0.0


def spawn_reaper(launcher):
    """Start a detached reaper; it exits at once when another is already waiting."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if REAPER_LOG.exists() and REAPER_LOG.stat().st_size > REAPER_LOG_MAX_BYTES:
            REAPER_LOG.write_text('')
        with open(REAPER_LOG, 'a') as log:
            subprocess.Popen([str(launcher), 'reap'], stdin=subprocess.DEVNULL, stdout=log,
                             stderr=log, start_new_session=True)
    except OSError as error:
        # A missing reaper only costs idle VM time; never fail the lane command for it.
        print(f'linux-test-lane: could not arm the idle reaper ({error}); '
              '`linux-test-lane stop` stops the VM', file=sys.stderr)


def is_lane_shell(argv):
    """`limactl [flags] shell [flags] <this instance>`, any limactl path."""
    if not argv or Path(argv[0]).name != lima.LIMACTL or 'shell' not in argv:
        return False
    return lima.INSTANCE in argv[argv.index('shell') + 1:]


def lane_shell_open():
    """Best effort for shells started outside the wrapper; an unreadable process list counts as open."""
    try:
        listing = subprocess.run(['ps', '-Ao', 'command='], capture_output=True, text=True,
                                 check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return True
    return any(is_lane_shell(line.split()) for line in listing.splitlines())


def try_lock(stream):
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def log(message):
    print(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {message}', flush=True)


def reap(lane_lock, idle_seconds=IDLE_SECONDS, now=time.time, sleep=time.sleep):
    """Wait until the lane has been idle for idle_seconds, then stop a running VM."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(REAPER_LOCK, 'a') as guard:
        if not try_lock(guard):
            return 0
        retry = POLL_SECONDS
        while True:
            if lane_shell_open():
                mark_used(now)
            remaining = last_used() + idle_seconds - now()
            if remaining > 0:
                sleep(min(remaining, POLL_SECONDS))
                continue
            with open(lane_lock, 'a') as lane:
                # While this holds the lane lock no lane command can start or run, so
                # one that was killed mid-run is the only way to find it unlocked and busy.
                if not try_lock(lane):
                    sleep(POLL_SECONDS)
                    continue
                if lane_shell_open():
                    mark_used(now)
                    continue
                try:
                    info = lima.instance_info()
                    if info is None or info.get('status') != 'Running':
                        return 0
                    log(f'stopping idle {lima.INSTANCE}')
                    lima.stop()
                    return 0
                except (OSError, ValueError, subprocess.CalledProcessError) as error:
                    log(f'limactl failed ({error}); retrying in {retry}s')
            sleep(retry)
            retry = min(retry * 2, MAX_RETRY_SECONDS)
