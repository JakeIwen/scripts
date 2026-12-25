"""SystemServices queries of the units and the running-package record."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from pi import deploy_python as deployment
from pi.tests.python_deployment_services import flat_unit
from pi.tests.python_deployment_harness import (
    PythonDeploymentHarness,
    SAMPLE,
)


class PythonRuntimeTests(PythonDeploymentHarness):
    def test_system_services_service_state_parses_and_rejects_queries(self):
        services = deployment.SystemServices()
        completed = subprocess.CompletedProcess([], 0, stdout=(
            "ActiveState=active\nMainPID=4321\nInvocationID=0123456789abcdef0123456789abcdef\n"
        ))
        with mock.patch.object(deployment.subprocess, "run", return_value=completed):
            self.assertEqual(services.service_state("audiobooks.service"), {
                "ActiveState": "active", "MainPID": "4321",
                "InvocationID": "0123456789abcdef0123456789abcdef",
            })
        for output in (
            "ActiveState=active\nMainPID=4321\n",
            "ActiveState=active\nMainPID=4321\nInvocationID=abc\nOther=value\n",
        ):
            with self.subTest(output=output), mock.patch.object(
                deployment.subprocess, "run",
                return_value=subprocess.CompletedProcess([], 0, stdout=output),
            ):
                with self.assertRaises(ValueError):
                    services.service_state("audiobooks.service")

    def test_system_services_dropins_require_exact_local_effective_set(self):
        unit = "audiobooks.service"
        with tempfile.TemporaryDirectory() as name:
            units = Path(name).resolve()
            (units / unit).write_bytes(flat_unit(unit))
            directory = units / (unit + ".d")
            directory.mkdir()
            local = directory / "site.conf"
            local.write_bytes(b"[Service]\nRestartSec=17\n")
            services = deployment.SystemServices(units=units)
            good = subprocess.CompletedProcess([], 0, stdout=(
                f"FragmentPath={units / unit}\nDropInPaths={local}\n"
            ))
            with mock.patch.object(deployment.subprocess, "run", return_value=good):
                self.assertEqual(services.dropins(unit), {"site.conf": local.read_bytes()})
            for output in (
                f"FragmentPath=/usr/lib/systemd/system/{unit}\nDropInPaths={local}\n",
                f"FragmentPath={units / unit}\nDropInPaths=/run/systemd/system/foreign.conf\n",
                f"FragmentPath={units / unit}\n",
            ):
                with self.subTest(output=output), mock.patch.object(
                    deployment.subprocess, "run",
                    return_value=subprocess.CompletedProcess([], 0, stdout=output),
                ):
                    with self.assertRaises(ValueError):
                        services.dropins(unit)

    def test_dropin_launch_overrides_are_rejected(self):
        unit = SAMPLE
        dangerous = (
            "ExecStart", "ExecStartPre", "ExecStopPost", "EnvironmentFile",
            "UnsetEnvironment", "PassEnvironment", "RootDirectory", "RootImage",
            "User", "RuntimeDirectory", "RuntimeDirectoryMode",
        )
        for key in dangerous:
            with self.subTest(key=key), self.assertRaises(ValueError):
                deployment.validate_dropins(unit, {"override.conf": f"[Service]\n{key}=value\n".encode()})
        for variable in ("PYTHONPATH", "PYTHONHOME", "PYTHONDONTWRITEBYTECODE"):
            with self.subTest(variable=variable), self.assertRaises(ValueError):
                deployment.validate_dropins(
                    unit, {"override.conf": f"[Service]\nEnvironment={variable}=value\n".encode()}
                )
        deployment.validate_dropins(unit, {"safe.conf": b"[Service]\nRestartSec=20\n"})

    def test_system_services_save_legacy_preserves_unit_and_dropins_without_overwrite(self):
        unit = "audiobooks.service"
        with tempfile.TemporaryDirectory() as name:
            units = Path(name) / "units"
            units.mkdir()
            original = flat_unit(unit)
            (units / unit).write_bytes(original)
            destination = Path(name) / "backups" / (unit + ".backup")
            services = deployment.SystemServices(units=units)
            services.save_legacy(unit, destination, {"site.conf": b"drop-in original"})
            self.assertEqual((destination / unit).read_bytes(), original)
            self.assertEqual((destination / (unit + ".d/site.conf")).read_bytes(), b"drop-in original")
            (units / unit).write_bytes(b"new live unit")
            services.save_legacy(unit, destination, {"site.conf": b"new drop-in"})
            self.assertEqual((destination / unit).read_bytes(), original)
            self.assertEqual((destination / (unit + ".d/site.conf")).read_bytes(), b"drop-in original")

    def test_system_services_reads_unit_specific_running_record_and_rejects_symlink(self):
        unit = "audiobooks.service"
        with tempfile.TemporaryDirectory(prefix="running-record-") as name:
            run_root = Path(name).resolve()
            runtime = run_root / "audiobooks"
            runtime.mkdir()
            record_path = runtime / "package-release"
            record = {
                "package_path": "/packages/releases/" + "1" * 24 + "/pi",
                "pid": 4321,
                "invocation_id": "a" * 32,
            }
            record_path.write_bytes(deployment.encoded(record))
            services = deployment.SystemServices()
            real_path = Path
            with mock.patch.object(deployment, "Path", side_effect=lambda value: run_root if value == "/run" else real_path(value)):
                self.assertEqual(services.read_running_record(unit), record)
            target = runtime / "target"
            target.write_bytes(deployment.encoded(record))
            record_path.unlink()
            record_path.symlink_to(target)
            with mock.patch.object(deployment, "Path", side_effect=lambda value: run_root if value == "/run" else real_path(value)):
                with self.assertRaises(ValueError):
                    services.read_running_record(unit)

    def test_package_runtime_records_pinned_package_and_identity(self):
        from pi import package_runtime

        with tempfile.TemporaryDirectory(prefix="package-runtime-") as name:
            runtime = Path(name).resolve()
            release = runtime / "packages/releases" / ("1" * 24)
            (release / "pi").mkdir(parents=True)
            invocation_id = "a" * 32
            pi_package = sys.modules["pi"]
            with mock.patch.object(pi_package, "__path__", [str(release / "pi")]), mock.patch.dict(
                os.environ, {"INVOCATION_ID": invocation_id}, clear=False
            ):
                package_runtime.record_running_release(runtime)
            record = json.loads((runtime / "package-release").read_bytes())
            self.assertEqual(record, {
                "package_path": str(release / "pi"),
                "pid": os.getpid(),
                "invocation_id": invocation_id,
            })

    def test_package_runtime_warns_but_does_not_raise_when_publish_fails(self):
        from pi import package_runtime

        with tempfile.TemporaryDirectory(prefix="package-runtime-") as name:
            runtime = Path(name).resolve()
            stderr = io.StringIO()
            with mock.patch.object(os, "replace", side_effect=OSError("replace denied")), mock.patch(
                "sys.stderr", stderr
            ):
                package_runtime.record_running_release(runtime, warning_prefix="dashboard")
            self.assertTrue(stderr.getvalue())
            self.assertEqual(list(runtime.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
