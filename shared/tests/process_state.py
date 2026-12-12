"""Process observations for tests that start real children."""
import os
import subprocess
import unittest

PS = '/bin/ps'


def require_ps():
    """Skip only where the host denies execution of the process inspector."""
    try:
        subprocess.run([PS, '-o', 'stat=', '-p', str(os.getpid())],
                       capture_output=True, check=True)
    except PermissionError as error:
        raise unittest.SkipTest('The sandbox denies ps, required to inspect process state') from error


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie still answers kill(0). When ps is denied, wait for reaping
    # before reporting exit so a live child cannot pass a cleanup check.
    try:
        result = subprocess.run([PS, '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True)
    except PermissionError:
        return True
    return bool(result.stdout.strip()) and not result.stdout.strip().startswith('Z')
