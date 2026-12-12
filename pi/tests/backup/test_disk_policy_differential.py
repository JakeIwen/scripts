"""The disk-policy reader against the real `policyctl read`, row by row.

Each row builds two independent fixtures from the same recipe: one is read
by executing the CLI as check_parked did before the reader, the other through
DiskPolicyReader. Both must give the same outcome class, and the reader must
answer by the route the row names (fast: in-process; cli: the real CLI).
"""
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import sys

import disk_policy
from shared.tests.process_state import require_ps
from pi.tests.backup.disk_policy_fixtures import (
    POLICYCTL, CountingOpener, ReaderTestCase, RecordingCapture, cli_answer, legacy_text, outcome,
    policy_text, require_unprivileged, tighten_read_policy, wait_until)

CLI_TIMEOUT = 10  # covers interpreter start and macOS's first-run check of fresh script copies
FIFO_TIMEOUT = 2  # the CLI blocks on a policy FIFO with no writer until this expires
# Announces on stdout that its next system call is the FIFO open, then makes it.
FIFO_WRITER = ('import os, sys\n'
               'path, data = sys.argv[1], sys.argv[2].encode()\n'
               'os.write(1, b"r")\n'
               'descriptor = os.open(path, os.O_WRONLY)\n'
               'os.write(descriptor, data)\n')


def valid_on(case, d):
    d.write(policy_text())


def sleeping(pid):
    """Whether the process is in an interruptible wait (ps state S, or I on macOS after 20 s)."""
    state = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout
    return state.strip()[:1] in ('S', 'I')


def fifo_writer(case, d):
    """A one-shot writer already blocked in open() before the read starts.

    The writer process announces that its next system call is the open, then
    makes it; once it has announced and is asleep, the only call it can be
    asleep in is that open, waiting for a reader.
    """
    require_ps()
    os.mkfifo(d.policy)
    writer = subprocess.Popen([sys.executable, '-c', FIFO_WRITER, str(d.policy), policy_text()],
                              stdout=subprocess.PIPE)
    case.addCleanup(writer.wait, 10)
    case.addCleanup(writer.kill)
    case.addCleanup(writer.stdout.close)
    case.assertEqual(writer.stdout.read(1), b'r')
    wait_until(lambda: sleeping(writer.pid), 'the FIFO writer is blocked in open()')


def lock_symlink(case, d):
    valid_on(case, d)
    target = d.root / 'elsewhere.lock'
    target.write_text('')
    d.lock.symlink_to(target)


def lock_fifo(case, d):
    valid_on(case, d)
    os.mkfifo(d.lock)


def policy_symlink(case, d):
    target = d.root / 'elsewhere.json'
    target.write_text(policy_text())
    d.policy.symlink_to(target)


def unreadable_policy(case, d):
    require_unprivileged(case)
    valid_on(case, d)
    d.policy.chmod(0)
    case.addCleanup(d.policy.chmod, 0o600)


def lock_mode(mode):
    def setup(case, d):
        require_unprivileged(case)
        valid_on(case, d)
        d.lock.write_text('')
        d.lock.chmod(mode)
        case.addCleanup(d.lock.chmod, 0o600)
    return setup


def policy(text, encoding='utf-8'):
    return lambda case, d: d.write(text, encoding)


def without_validate_policy(marker):
    def transform(source):
        assert 'validate_policy' in source
        # A module-body side effect only a non-CLI load would trigger.
        loaded = f'if __name__ != "__main__":\n    Path({str(marker)!r}).write_text("loaded")\n\n\n'
        return source.replace('validate_policy', 'check_policy').replace('\n\nclass PolicyError', '\n\n' + loaded + 'class PolicyError', 1)
    return transform


def script(transform=None, mode=0o755):
    def setup(case, d):
        valid_on(case, d)
        return d.script_copy(transform, mode)
    return setup


def missing_script(case, d):
    valid_on(case, d)
    return d.root / 'absent-policyctl'


def script_symlink(case, d):
    valid_on(case, d)
    link = d.root / 'policyctl'
    link.symlink_to(POLICYCTL)
    return link


def unreadable_script(case, d):
    require_unprivileged(case)
    valid_on(case, d)
    return d.script_copy(mode=0o111)


def missing_interpreter(source):
    return source.replace('#!/usr/bin/python3\n', '#!/nonexistent/python3\n', 1)


def unknown_marker(d):
    return d.root / 'loaded-marker'


# (name, route, setup, expected outcome or None to compare with the CLI only)
ROWS = (
    ('v2 on', 'fast', policy(policy_text(True)), 'on'),
    ('v2 off', 'fast', policy(policy_text(False)), 'off'),
    ('v1 legacy on', 'fast', policy(legacy_text(True)), 'on'),
    ('v1 legacy off', 'fast', policy(legacy_text(False)), 'off'),
    ('missing policy', 'cli', lambda case, d: None, 'CalledProcessError'),
    ('empty policy', 'cli', policy(''), 'CalledProcessError'),
    ('malformed JSON', 'cli', policy('{"version": 2,'), 'CalledProcessError'),
    ('non-object', 'cli', policy('[]'), 'CalledProcessError'),
    ('unknown field', 'cli', policy(policy_text(extra=True)), 'CalledProcessError'),
    ('missing field', 'cli', policy('{"version": 2, "disks_enabled": true}'), 'CalledProcessError'),
    ('wrong version', 'cli', policy(policy_text(version=3)), 'CalledProcessError'),
    ('non-boolean', 'cli', policy(policy_text(disks=1)), 'CalledProcessError'),
    ('UTF-8 BOM', 'cli', policy(b'\xef\xbb\xbf' + policy_text().encode()), 'CalledProcessError'),
    ('UTF-16', 'cli', policy(policy_text(), 'utf-16'), 'CalledProcessError'),
    ('valid policy over 64 KiB', 'cli',
     policy(policy_text()[:-1] + ' ' * 64 * 1024 + '}'), 'on'),
    ('policy FIFO with no writer', 'cli', lambda case, d: os.mkfifo(d.policy), 'TimeoutExpired'),
    ('policy FIFO with a blocked one-shot writer', 'cli', fifo_writer, 'on'),
    ('lock symlink', 'cli', lock_symlink, 'CalledProcessError'),
    ('lock FIFO beside a valid policy', 'cli', lock_fifo, None),
    ('policy symlink', 'cli', policy_symlink, 'on'),
    ('policy directory', 'cli', lambda case, d: d.policy.mkdir(), 'CalledProcessError'),
    ('unreadable policy', 'cli', unreadable_policy, 'CalledProcessError'),
    ('unreadable lock', 'cli', lock_mode(0), 'CalledProcessError'),
    ('lock readable but not writable', 'cli', lock_mode(0o400), 'CalledProcessError'),
    ('script missing', 'cli', missing_script, 'FileNotFoundError'),
    ('script not executable', 'cli', script(mode=0o644), 'PermissionError'),
    ('script symlink', 'cli', script_symlink, 'on'),
    ('script unreadable', 'cli', unreadable_script, None),
    ('shebang names a missing interpreter', 'cli', script(missing_interpreter), None),
    ('unknown digest tightening read_policy', 'cli', script(tighten_read_policy), 'CalledProcessError'),
)
ROW_TIMEOUTS = {'policy FIFO with no writer': FIFO_TIMEOUT}


def cli_timeout_does_not_latch(case, directory, reader):
    """The same reader after the CLI's own TimeoutExpired answers the next call."""
    directory.policy.unlink()
    directory.write(policy_text(False))
    capture = RecordingCapture()
    case.assertEqual(outcome(lambda: reader.disks_enabled(capture, CLI_TIMEOUT)), 'off')
    case.assertEqual(capture.calls, [])


# Second calls on the reader a row used, for rows whose claim spans calls.
ROW_FOLLOW_UPS = {'policy FIFO with no writer': cli_timeout_does_not_latch}


class DifferentialTableTests(ReaderTestCase):
    def build(self, setup):
        directory = self.directory()
        script = setup(self, directory)
        return directory, script or POLICYCTL

    def irregular(self, directory, script):
        """Paths the reader must never open for this fixture: any that exist as
        something other than a regular file, and a missing policy."""
        paths = (directory.policy, directory.lock, Path(script))
        kinds = {path: self.lstat_kind(path) for path in paths}
        bad = [str(path) for path, kind in kinds.items() if kind is not None and kind != stat.S_IFREG]
        if kinds[directory.policy] is None:
            bad.append(str(directory.policy))
        return bad

    def run_row(self, name, route, setup, expected):
        timeout = ROW_TIMEOUTS.get(name, CLI_TIMEOUT)
        baseline_dir, baseline_script = self.build(setup)
        with self.subTest(route='cli baseline'):
            self.use_environment(baseline_dir)
            baseline = outcome(lambda: cli_answer(baseline_script, timeout))
        reader_dir, reader_script = self.build(setup)
        irregular = self.irregular(reader_dir, reader_script)
        self.use_environment(reader_dir)
        capture, opener = RecordingCapture(), CountingOpener()
        reader = disk_policy.DiskPolicyReader(script=str(reader_script), opener=opener)
        answered = outcome(lambda: reader.disks_enabled(capture, timeout))
        self.assertEqual(answered, baseline)
        if expected is not None:
            self.assertEqual(answered, expected)
        self.assertEqual('cli' if capture.calls else 'fast', route)
        self.assertLessEqual(len(capture.calls), 1)
        unopened = set(irregular)
        if set(irregular) & {str(reader_dir.policy), str(reader_dir.lock)}:
            # Routing by file type happens before anything is opened.
            unopened |= {str(reader_dir.policy), str(reader_dir.lock)}
        opened = {path: opener.paths[path] for path in unopened}
        self.assertEqual(opened, dict.fromkeys(opened, 0), 'the reader opened a path it must leave to the CLI')
        if name in ROW_FOLLOW_UPS:
            ROW_FOLLOW_UPS[name](self, reader_dir, reader)

    def test_each_row_matches_the_real_cli_and_its_route(self):
        for name, route, setup, expected in ROWS:
            with self.subTest(name):
                self.run_row(name, route, setup, expected)

    def test_unknown_digest_lacking_an_attribute_is_never_loaded(self):
        rows = []
        for _ in ('cli baseline', 'reader'):  # each gets its own copy and marker
            directory = self.directory()
            valid_on(self, directory)
            rows.append((directory, directory.script_copy(without_validate_policy(unknown_marker(directory)))))
        (baseline_dir, baseline_script), (reader_dir, reader_script) = rows
        self.use_environment(baseline_dir)
        baseline = outcome(lambda: cli_answer(baseline_script, CLI_TIMEOUT))
        self.use_environment(reader_dir)
        capture = RecordingCapture()
        reader = disk_policy.DiskPolicyReader(script=str(reader_script))
        self.assertEqual(outcome(lambda: reader.disks_enabled(capture, CLI_TIMEOUT)), baseline)
        self.assertEqual(baseline, 'on')
        self.assertEqual(len(capture.calls), 1)
        self.assertFalse(unknown_marker(reader_dir).exists(), 'the reader loaded an unknown policyctl')


class IdentityAndEnvironmentTests(ReaderTestCase):
    def test_replacing_the_script_routes_to_the_cli_and_back(self):
        directory = self.directory()
        valid_on(self, directory)
        self.use_environment(directory)
        script = directory.script_copy()
        reader = disk_policy.DiskPolicyReader(script=str(script))
        routes = []
        for replacement in (None, POLICYCTL.read_text() + '# edited\n', POLICYCTL.read_text()):
            if replacement is not None:
                staged = directory.root / 'policyctl.new'
                staged.write_text(replacement)
                staged.chmod(0o755)
                os.replace(staged, script)
            capture = RecordingCapture()
            self.assertTrue(reader.disks_enabled(capture, CLI_TIMEOUT))
            routes.append('cli' if capture.calls else 'fast')
        self.assertEqual(routes, ['fast', 'cli', 'fast'])

    def test_switching_the_path_variables_agrees_with_the_cli_each_time(self):
        enabled, disabled = self.directory(), self.directory()
        enabled.write(policy_text(True))
        disabled.write(policy_text(False))
        reader = disk_policy.DiskPolicyReader(script=str(POLICYCTL))
        for directory, answer in ((enabled, 'on'), (disabled, 'off'), (enabled, 'on')):
            self.use_environment(directory)
            capture = RecordingCapture()
            self.assertEqual(outcome(lambda: reader.disks_enabled(capture, CLI_TIMEOUT)), answer)
            self.assertEqual(capture.calls, [])
            self.assertEqual(outcome(lambda: cli_answer(POLICYCTL, CLI_TIMEOUT)), answer)


class DigestPinTests(ReaderTestCase):
    def test_the_tree_policyctl_is_a_pinned_version(self):
        # A policyctl edit fails here until its `read` semantics are re-checked
        # against disk_policy and the new digest is added in the same change.
        digest = hashlib.sha256(POLICYCTL.read_bytes()).hexdigest()
        self.assertIn(digest, disk_policy.KNOWN_POLICYCTL_SHA256)


if __name__ == '__main__':
    import unittest
    unittest.main()
