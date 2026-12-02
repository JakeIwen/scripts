"""Which script the reader vouches for: the bytes it hashed and the execute
check must describe one file, and a cached classification still needs the
script and its interpreter to be executable on every call."""
import os
import unittest

import disk_policy
from pi.tests.backup.disk_policy_fixtures import (
    POLICYCTL, ReaderTestCase, RecordingCapture, cli_answer, outcome, policy_text, tighten_read_policy)

CLI_TIMEOUT = 10  # covers interpreter start and macOS's first-run check of fresh script copies
INTERPRETER = POLICYCTL.read_text().splitlines()[0][2:].split()[0]


class DenyingAccess:
    """The reader's os.access seam, refusing X_OK on chosen paths.

    It stands in for a noexec remount and a removed interpreter: remounting
    needs root and a mount the tests do not own, and the interpreter of a
    pinned script is a system file the tests cannot remove.
    """

    def __init__(self):
        self.denied = set()

    def __call__(self, path, mode):
        if mode & os.X_OK and os.fspath(path) in self.denied:
            return False
        return os.access(path, mode)


class ClassificationTests(ReaderTestCase):
    def setUp(self):
        self.policy_dir = self.directory()
        self.policy_dir.write(policy_text(True))
        self.use_environment(self.policy_dir)

    def route(self, reader):
        capture = RecordingCapture()
        answer = outcome(lambda: reader.disks_enabled(capture, CLI_TIMEOUT))
        return answer, 'cli' if capture.calls else 'fast'

    def test_a_script_swapped_during_classification_goes_to_the_cli(self):
        # Pinned bytes that are not executable, replaced after they are hashed
        # by an executable unpinned script that refuses `read`.
        script = self.policy_dir.script_copy(mode=0o644)
        swapped = []

        def access(path, mode):
            if os.fspath(path) == str(script) and not swapped:
                staged = self.policy_dir.root / 'policyctl.new'
                staged.write_text(tighten_read_policy(POLICYCTL.read_text()))
                staged.chmod(0o755)
                os.replace(staged, script)
                swapped.append(True)
            return os.access(path, mode)
        reader = disk_policy.DiskPolicyReader(script=str(script), access=access)
        self.assertEqual(self.route(reader), ('CalledProcessError', 'cli'))
        self.assertEqual(swapped, [True])
        self.assertEqual(outcome(lambda: cli_answer(script, CLI_TIMEOUT)), 'CalledProcessError')

    def test_a_script_that_stops_being_executable_goes_to_the_cli_each_call(self):
        script = self.policy_dir.script_copy()
        access = DenyingAccess()
        reader = disk_policy.DiskPolicyReader(script=str(script), access=access)
        self.assertEqual(self.route(reader), ('on', 'fast'))
        access.denied.add(str(script))  # as on a noexec remount: no key field changes
        self.assertEqual(self.route(reader), ('on', 'cli'))
        self.assertEqual(self.route(reader), ('on', 'cli'))
        access.denied.clear()
        self.assertEqual(self.route(reader), ('on', 'fast'))

    def test_an_unavailable_interpreter_goes_to_the_cli_each_call(self):
        self.assertTrue(INTERPRETER.startswith('/'))
        script = self.policy_dir.script_copy()
        access = DenyingAccess()
        reader = disk_policy.DiskPolicyReader(script=str(script), access=access)
        self.assertEqual(self.route(reader), ('on', 'fast'))
        access.denied.add(INTERPRETER)
        self.assertEqual(self.route(reader), ('on', 'cli'))
        access.denied.clear()
        self.assertEqual(self.route(reader), ('on', 'fast'))


if __name__ == '__main__':
    unittest.main()
