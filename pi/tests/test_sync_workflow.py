import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

from pi.tests.test_python_deployment_consumers import (
    ABSENT_SHOW, BASE, CUT_OVER_UNIT, OLD_DROPIN, QUOTED_UNIT, SCRIPTS_ERA_UNIT, SHOW, show_state)


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPOSITORY_ROOT / "sync_workflow.sh"
SYNC_SCRIPT = REPOSITORY_ROOT / "sync_scripts.sh"
PHASES = ("sync_preflight", "sync_non_python", "sync_python_packages", "sync_compute")
FAILURE_STATUS = 23


class SyncWorkflowTests(unittest.TestCase):
    def test_preflight_guards_stop_sync_before_any_mutation(self):
        definitions = SYNC_SCRIPT.read_text().split('source "$dsc/pi/sync_workflow.sh"')[0]
        temporary = tempfile.TemporaryDirectory(prefix="sync-compute-checkout-")
        self.addCleanup(temporary.cleanup)
        checkout = Path(temporary.name)
        installer = checkout / "macbook/scripts/install_van_compute_worker.zsh"
        installer.parent.mkdir(parents=True)
        installer.write_text("#!/bin/zsh\nexit 0\n", encoding="utf-8")
        installer.chmod(0o700)
        for dashboard, status in (("absent", 0), ("absent", 1), ("scripts-era", 0)):
            with self.subTest(dashboard=dashboard, status=status):
                harness = definitions + f'''
# Every external operation is a fake; only the actual preflight/workflow run.
dsc={shlex.quote(str(REPOSITORY_ROOT.parent))}
VAN_COMPUTE_CHECKOUT={shlex.quote(str(checkout))}
BACKUP_SYNC_REMOTE_BOUNDARY=/tmp/vanpi-sync-check.ABC123/backup_deploy_sync.py
ssh() {{
  if [[ "$*" == *activated.json* ]]; then
    printf 'activation-check\\n'
    return {status}
  fi
  [[ "$*" == *'git hash-object'* ]] && git -C "$dsc" hash-object pi/.bashrc
  return 0
}}
# The dashboard check itself is covered by DashboardCutOverGuardTests.
python3() {{
  if [[ "$*" == *--check-consumers* ]]; then
    [[ {dashboard} == absent ]] && return 0
    echo "docs/cutover.md" >&2
    return 1
  fi
  [[ "$*" == *--list-units* ]] && printf 'video-library.service\\n'
  return 0
}}
sync_non_python() {{ printf 'non-python-write\\n'; }}
sync_python_packages() {{ printf 'package-write\\n'; }}
sync_compute() {{ printf 'compute-write\\n'; }}
source {shlex.quote(str(WORKFLOW))}
run_sync_workflow
'''
                result = subprocess.run(['/bin/bash', '-c', harness],
                                        capture_output=True, text=True)
                if dashboard == "scripts-era":
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("docs/cutover.md", result.stderr)
                    continue
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(result.stdout.splitlines(), ['activation-check'] + (
                    ['non-python-write', 'package-write', 'compute-write'] if status == 0 else []))
                if status:
                    self.assertIn("activation preflight failed", result.stderr)

    def test_bootstrap_sender_executes_receiver_gate_before_uploads(self):
        definitions = SYNC_SCRIPT.read_text().split('source "$dsc/pi/sync_workflow.sh"')[0]
        with tempfile.TemporaryDirectory(prefix='sync-bootstrap-') as directory:
            root = Path(directory)
            installer = root / 'macbook/scripts/install_van_compute_worker.zsh'
            installer.parent.mkdir(parents=True)
            installer.write_text('#!/bin/sh\nexit 0\n')
            installer.chmod(0o700)
            state = root / 'deploy-state'
            harness = definitions + f'''
export VANPI_BACKUP_DEPLOY_STATE_DIR={shlex.quote(str(state))}
export VANPI_BOOTSTRAP_ROOT={shlex.quote(str(root / 'host'))}
BACKUP_SYNC_REMOTE_BOUNDARY=/tmp/vanpi-sync-check.ABC123/backup_deploy_sync.py
dsc={shlex.quote(str(REPOSITORY_ROOT.parent))}
VAN_COMPUTE_CHECKOUT={shlex.quote(str(root))}
ssh() {{
  if [[ "$*" == *backup_deploy_sync.py* ]]; then
    /usr/bin/python3 -B "$dsc/pi/scripts/backup/backup_deploy_sync.py" check
  elif [[ "$*" == *'git hash-object'* ]]; then
    git -C "$dsc" hash-object pi/.bashrc
  fi
}}
python3() {{ [[ "$*" != *--list-units* ]] || printf 'video-library.service\\n'; }}
sync_non_python() {{ printf 'non-python-write\\n'; }}
sync_python_packages() {{ printf 'package-write\\n'; }}
sync_compute() {{ printf 'compute-write\\n'; }}
source {shlex.quote(str(WORKFLOW))}
run_sync_workflow
'''
            for present in (False, True):
                if present:
                    state.mkdir()
                result = subprocess.run(['/bin/bash', '-c', harness], capture_output=True, text=True)
                self.assertEqual(result.returncode, int(present), result.stderr)
                if present:
                    self.assertEqual(result.stdout, '')
                    self.assertIn('no unrelated upload was made', result.stderr)
                else:
                    self.assertEqual(result.stdout.splitlines(),
                                     ['non-python-write', 'package-write', 'compute-write'])

    def test_missing_compute_installer_stops_before_any_remote_probe(self):
        definitions = SYNC_SCRIPT.read_text().split('source "$dsc/pi/sync_workflow.sh"')[0]
        with tempfile.TemporaryDirectory(prefix="sync-missing-compute-") as directory:
            missing = Path(directory) / "absent"
            harness = definitions + f'''
VAN_COMPUTE_CHECKOUT={shlex.quote(str(missing))}
ssh() {{ printf 'unexpected-remote-probe\\n'; }}
sync_preflight
'''
            result = subprocess.run(
                ['/bin/bash', '-c', harness], capture_output=True, text=True
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")

    def _run_harness(self, failing_phase=None):
        with tempfile.TemporaryDirectory(prefix="sync-workflow-") as directory:
            root = Path(directory)
            events = root / "events"
            harness = root / "harness.sh"
            fail_value = failing_phase or ""
            harness.write_text(
                "\n".join(
                    (
                        "#!/bin/bash",
                        f"events_file={shlex.quote(str(events))}",
                        f"fail_phase={shlex.quote(fail_value)}",
                        "record_phase() {",
                        '  printf \'%s\\n\' "$1" >> "$events_file"',
                        '  if [[ "$1" == "$fail_phase" ]]; then',
                        f"    return {FAILURE_STATUS}",
                        "  fi",
                        "  return 0",
                        "}",
                        "sync_preflight() { record_phase sync_preflight; }",
                        "sync_non_python() { record_phase sync_non_python; }",
                        "sync_python_packages() { record_phase sync_python_packages; }",
                        "sync_compute() { record_phase sync_compute; }",
                        f"source {shlex.quote(str(WORKFLOW))}",
                        "run_sync_workflow",
                        "status=$?",
                        'printf \'status=%s\\n\' "$status" >> "$events_file"',
                        "exit \"$status\"",
                        "",
                    )
                ),
                encoding="utf-8",
            )
            result = subprocess.run(
                ["/bin/bash", str(harness)],
                check=False,
                capture_output=True,
                text=True,
            )
            recorded = events.read_text(encoding="utf-8").splitlines()
            return result, recorded

    def test_failure_in_each_phase_stops_later_phases_and_propagates(self):
        for index, failing_phase in enumerate(PHASES):
            with self.subTest(failing_phase=failing_phase):
                result, recorded = self._run_harness(failing_phase)

                self.assertEqual(result.returncode, FAILURE_STATUS, result.stderr)
                self.assertEqual(
                    recorded,
                    [*PHASES[: index + 1], f"status={FAILURE_STATUS}"],
                )


class DashboardCutOverGuardTests(unittest.TestCase):
    """Broad sync must not ship a release the scripts-era dashboard unit still runs from.

    The preflight runs the real deploy_python.py --check-consumers; a fake ssh
    executes its receiver locally against a stub systemctl and a unit folder.
    """

    # Python, not bash: pattern substitution over the 30 KB receiver is quadratic in bash 3.2.
    FAKE_SSH = """#!/usr/bin/env python3
import os, shlex, sys
if os.environ["FAKE_SSH_FAIL"]:
    sys.exit(255)
units = os.environ["FAKE_UNITS"]
arguments = shlex.split(sys.argv[-1])
arguments[0] = os.environ["FAKE_PYTHON"]
arguments[2] = (arguments[2].replace("/usr/bin/systemctl", units + "/systemctl")
                .replace("/etc/systemd/system", units))
os.execv(arguments[0], arguments)
"""

    def check(self, show=None, unit_text=None, dropin=None, unreachable=False):
        definitions = SYNC_SCRIPT.read_text().split('source "$dsc/pi/sync_workflow.sh"')[0]
        with tempfile.TemporaryDirectory(prefix="sync-dashboard-unit-") as directory:
            root = Path(directory)
            (root / "bin").mkdir()
            (root / "bin/ssh").write_text(self.FAKE_SSH)
            (root / "bin/ssh").chmod(0o755)
            units = root / "units"
            units.mkdir()
            if unit_text is not None:
                (units / "van-dashboard.service").write_bytes(unit_text)
            if dropin is not None:
                (units / "van-dashboard.service.d").mkdir()
                (units / "van-dashboard.service.d/old.conf").write_bytes(dropin)
            stub = units / "systemctl"
            stub.write_text("#!/bin/sh\n" + ("exit 1\n" if show is None else
                f"cat <<'EOF'\n{show.replace(BASE, str(units / 'van-dashboard.service'))}EOF\n"))
            stub.chmod(0o755)
            harness = definitions + f"""
dsc={shlex.quote(str(REPOSITORY_ROOT.parent))}
check_dashboard_cut_over
"""
            env = {**os.environ, "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
                   "FAKE_UNITS": str(units), "FAKE_PYTHON": sys.executable,
                   "FAKE_SSH_FAIL": "1" if unreachable else ""}
            return subprocess.run(["/bin/bash", "-c", harness], capture_output=True, text=True, env=env)

    def show(self, module="van_dashboard", load="loaded", fragment=BASE, reload="no"):
        raw = show_state() if module == "van_dashboard" else SHOW
        if load == "not-found":
            raw = ABSENT_SHOW
        return show_state(raw, LoadState=load, FragmentPath=fragment, DropInPaths="", NeedDaemonReload=reload)

    def assertRefused(self, result, reason):
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertRegex(result.stderr, reason)
        self.assertIn("docs/cutover.md", result.stderr)

    def test_scripts_era_launch_refuses(self):
        self.assertRefused(self.check(self.show("pi.apps.van_dashboard"), SCRIPTS_ERA_UNIT),
                           "unsupported launch.*pi.apps.van_dashboard.*allowlist")

    def test_new_unit_file_with_pending_reload_refuses(self):
        self.assertRefused(self.check(self.show("pi.apps.van_dashboard", reload="yes"), CUT_OVER_UNIT),
                           "pending a daemon-reload")

    def test_old_command_dropin_refuses(self):
        self.assertRefused(self.check(self.show(), CUT_OVER_UNIT, dropin=OLD_DROPIN),
                           "unsupported launch.*pi.apps.van_dashboard.*allowlist")

    def test_missing_base_file_with_loaded_old_unit_refuses(self):
        self.assertRefused(self.check(self.show("pi.apps.van_dashboard")), "cannot verify")

    def test_quoted_module_refuses(self):
        self.assertRefused(self.check(self.show(), QUOTED_UNIT),
                           "unsupported launch.*pi.apps.van_dashboard.*allowlist")

    def test_read_error_or_unreachable_pi_refuses(self):
        self.assertRefused(self.check(show=None, unit_text=CUT_OVER_UNIT), "cannot verify")
        self.assertRefused(self.check(self.show(), CUT_OVER_UNIT, unreachable=True), "Dashboard cutover check failed")

    def test_cut_over_or_absent_unit_passes(self):
        for show, unit_text in (
            (self.show(), CUT_OVER_UNIT + b"# formerly -m pi.apps.van_dashboard\n"),
            (self.show(load="not-found", fragment=""), None),
        ):
            with self.subTest(unit_text=unit_text):
                result = self.check(show, unit_text)
                self.assertEqual(result.returncode, 0, result.stderr)


class PiBashrcGuardTests(unittest.TestCase):
    """Broad sync must not install pi/.bashrc over a live copy it has never seen."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="sync-bashrc-guard-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.checkout = self.root / "checkout"
        (self.checkout / "pi").mkdir(parents=True)
        self.git("init", "-q")
        for version in ("one", "two"):
            (self.checkout / "pi/.bashrc").write_text(f"alias v='{version}'\n")
            self.git("add", "pi/.bashrc")
            self.git("-c", "user.name=test", "-c", "user.email=test@example.test",
                     "commit", "-q", "-m", version)
        (self.checkout / "pi/.bashrc").write_text("alias v='uncommitted'\n")

    def git(self, *arguments):
        subprocess.run(["git", "-C", str(self.checkout), *arguments], check=True)

    def guard(self, live_text, reachable=True):
        live = self.root / "live-bashrc"
        live.write_text(live_text)
        definitions = SYNC_SCRIPT.read_text().split('source "$dsc/pi/sync_workflow.sh"')[0]
        fake_ssh = f"git hash-object {shlex.quote(str(live))}" if reachable else "return 255"
        harness = definitions + f"""
dsc={shlex.quote(str(self.checkout))}
ssh() {{ {fake_ssh}; }}
check_pi_bashrc_known
"""
        return subprocess.run(["/bin/bash", "-c", harness], capture_output=True, text=True)

    def test_any_version_this_checkout_has_seen_may_be_replaced(self):
        for version in ("one", "two", "uncommitted"):
            with self.subTest(version=version):
                result = self.guard(f"alias v='{version}'\n")
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_unseen_or_unreadable_live_copy_refuses(self):
        unseen = self.guard("alias v='from a pi nfn'\n")
        self.assertEqual(unseen.returncode, 1)
        self.assertIn("pull --ff-only", unseen.stderr)
        unreachable = self.guard("alias v='one'\n", reachable=False)
        self.assertEqual(unreachable.returncode, 1)
        self.assertIn("couldn't read", unreachable.stderr)


class StagedServiceLinkTests(unittest.TestCase):
    def test_a_link_in_the_staged_services_is_refused_because_scp_follows_it(self):
        text = SYNC_SCRIPT.read_text()
        function = text[text.index("refuse_linked_services() {"):].split("\n}\n")[0] + "\n}\n"
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary) / "services"
            (stage / "user@1000.service.d").mkdir(parents=True)
            (stage / "a.service").write_text("[Service]\n")
            run = lambda: subprocess.run(
                ["/bin/bash", "-c", function + f"refuse_linked_services {shlex.quote(str(stage))}"],
                capture_output=True, text=True)
            self.assertEqual(run().returncode, 0)
            (stage / "linked.service.d").symlink_to(temporary)
            refused = run()
            self.assertEqual(refused.returncode, 1)
            self.assertIn("symlink in the staged services", refused.stderr)


if __name__ == "__main__":
    unittest.main()
