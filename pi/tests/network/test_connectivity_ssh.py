"""The dashboard poll reuses one SSH login per device; nothing else does."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from pi.scripts import connectivity_status as connectivity

SCRIPT = Path(connectivity.__file__).resolve()


def ssh_calls(collect, runtime_directory):
    calls = []

    def command(args, timeout):
        calls.append(list(args))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with mock.patch.dict(os.environ):
        os.environ.pop("RUNTIME_DIRECTORY", None)
        if runtime_directory:
            os.environ["RUNTIME_DIRECTORY"] = runtime_directory
        collect(command)
    return [call for call in calls if call[0] == connectivity.SSH]


def poll(command):
    connectivity.collect_status(command=command)


class LoginReuseTests(unittest.TestCase):
    def test_dashboard_poll_shares_a_login_per_device(self):
        calls = ssh_calls(poll, "/run/van-dashboard")
        self.assertEqual([call[-2] for call in calls],
                         [connectivity.ROUTER_TARGET, connectivity.UBNT_TARGET])
        for call in calls:
            self.assertIn("ControlMaster=auto", call)
            # %C hashes the target, so each device gets its own socket.
            self.assertIn("ControlPath=/run/van-dashboard/cm-%C", call)

    def test_a_process_without_a_runtime_directory_logs_in_each_time(self):
        router, antenna = ssh_calls(poll, None)
        self.assertEqual(router[:-1], connectivity._ssh_args(connectivity.ROUTER_TARGET))
        self.assertEqual(antenna[:-1], connectivity._ssh_args(
            connectivity.UBNT_TARGET, connectivity.UBNT_IDENTITY))

    def test_shared_ssh_arguments_never_reuse_a_login(self):
        """The backup and metered collectors build on these and add their own options."""
        def other_callers(command):
            connectivity.collect_clients(command=command)
            connectivity.collect_ubnt_association(
                command, connectivity._ssh_args(connectivity.UBNT_TARGET))

        for call in ssh_calls(other_callers, "/run/vanpi-metered"):
            self.assertFalse(any(part.startswith("Control") for part in call))

    def test_flat_deployed_script_reuses_a_login_on_its_own(self):
        root = Path(tempfile.mkdtemp(prefix="cs-"))
        self.addCleanup(shutil.rmtree, root, True)
        shutil.copy(SCRIPT, root)
        log = root / "calls"
        ssh = root / "ssh"
        ssh.write_text('#!/bin/sh\nprintf "%%s\\n" "$*" >> "%s"\n' % log)
        ssh.chmod(0o700)
        env = dict(os.environ, RUNTIME_DIRECTORY=str(root), CONNECTIVITY_SSH=str(ssh),
                   CONNECTIVITY_PING="/usr/bin/true", PYTHONDONTWRITEBYTECODE="1")
        env.pop("PYTHONPATH", None)
        result = subprocess.run([sys.executable, str(root / SCRIPT.name)], env=env,
                                capture_output=True, text=True, timeout=30, check=True)
        self.assertTrue(json.loads(result.stdout)["router"]["reachable"])
        self.assertIn("ControlMaster=auto", log.read_text())


if __name__ == "__main__":
    unittest.main()
