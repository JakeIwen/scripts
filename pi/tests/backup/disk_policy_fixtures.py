"""Shared fixtures for the disk-policy reader tests: policy directories, script
copies, route recording and outcome classes compared with the real CLI."""
from collections import Counter
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import unittest
from unittest import mock

import disk_policy
import icloud_backup as backup

REPO = Path(__file__).resolve().parents[3]
POLICYCTL = REPO / 'pi/scripts/policyctl'


def policy_text(disks=True, torrents=True, version=2, **extra):
    value = {'version': version, 'disks_enabled': disks, 'torrents_enabled': torrents, **extra}
    return json.dumps(value, sort_keys=True)


def legacy_text(disks=True):
    return json.dumps({'version': 1, 'disks_enabled': disks, 'torrents_enabled': True,
                       'allow_starlink_torrents': False})


class RecordingCapture:
    """The worker's real capture(); a call means the CLI route answered."""

    def __init__(self):
        self.calls = []

    def __call__(self, args, timeout):
        self.calls.append(list(args))
        return backup.capture(args, timeout=timeout)


class CountingOpener:
    """The reader's os.open seam, counting opens per path."""

    def __init__(self, before=None):
        self.paths = Counter()
        self.before = before

    def __call__(self, path, flags, mode=0o777):
        path = os.fspath(path)
        self.paths[path] += 1
        if self.before is not None:
            self.before(path)
        return os.open(path, flags, mode)


def cli_answer(script, timeout):
    """What check_parked concluded before the reader: run the CLI, match its output."""
    output = backup.capture([os.fspath(script), 'read'], timeout=timeout)
    return disk_policy.DISKS_ON_OUTPUT.fullmatch(output.strip()) is not None


def outcome(call):
    """The outcome class: on, off, or the exception type the caller sees."""
    try:
        return 'on' if call() else 'off'
    except Exception as exc:  # the class is what the callers dispatch on
        return type(exc).__name__


class PolicyDirectory:
    """One independent policy/lock pair under its own directory."""

    def __init__(self, root):
        self.root = Path(root)
        self.config = self.root / 'config'
        self.config.mkdir(parents=True)
        self.policy = self.config / 'policy.json'
        self.lock = self.config / 'policy.lock'

    def environment(self):
        return {'VANPI_POLICY_PATH': str(self.policy), 'VANPI_POLICY_LOCK_PATH': str(self.lock)}

    def write(self, text, encoding='utf-8'):
        self.policy.write_bytes(text.encode(encoding) if isinstance(text, str) else text)

    def replace(self, text):
        temporary = self.config / '.policy.new'
        temporary.write_text(text)
        os.replace(temporary, self.policy)

    def script_copy(self, transform=None, mode=0o755):
        script = self.root / 'policyctl'
        data = POLICYCTL.read_text()
        script.write_text(transform(data) if transform else data)
        script.chmod(mode)
        return script


class ReaderTestCase(unittest.TestCase):
    def directory(self):
        return PolicyDirectory(self.enterContext(tempfile.TemporaryDirectory()))

    def use_environment(self, directory):
        self.enterContext(mock.patch.dict(os.environ, directory.environment()))

    def lstat_kind(self, path):
        try:
            return stat.S_IFMT(os.lstat(path).st_mode)
        except FileNotFoundError:
            return None


def require_unprivileged(case):
    if os.geteuid() == 0:
        case.skipTest('permission rows need an unprivileged owner; root bypasses file modes')


def copy_policyctl(destination):
    shutil.copy2(POLICYCTL, destination)
    return Path(destination)
