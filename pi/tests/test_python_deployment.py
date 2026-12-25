"""Release planning, staging, activation and update transactions of pi/deploy_python.py."""
import io
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from pi import deploy_python as deployment
from pi.tests.python_deployment_fixtures import FIXTURE_MODULES
from pi.tests.python_deployment_services import (
    FakeSystemServices,
    flat_unit,
    package_unit,
)
from pi.tests.python_deployment_harness import (
    PythonDeploymentHarness,
    REPOSITORY_ROOT,
    DEPLOY_SCRIPT,
    SAMPLE,
)


SAMPLE_MODULE = "pi/apps/video_library/video_library_server.py"


class PythonDeploymentTests(PythonDeploymentHarness):
    def test_source_files_build_plan_and_archive_are_allowlisted(self):
        with self.fixture() as repo:
            files = deployment.source_files(repo)
            expected = set(deployment.INITIALIZERS) | set(deployment.ASSETS)
            expected.update(f"pi/services/{unit}" for unit in deployment.SERVICES)
            expected.update(
                f"{directory}/{name}"
                for directory, names in FIXTURE_MODULES.items()
                for name in names
            )
            self.assertEqual(set(files), expected)
            self.assertTrue(all(not Path(path).is_absolute() for path in files))

            plan = deployment.build_plan(repo, mode="stage")
            self.assertEqual(set(plan["manifest"]["services"]), set(deployment.SERVICES))
            self.assertEqual(plan["manifest"]["files"], {
                relative: deployment.digest((repo / relative).read_bytes())
                for relative in sorted(expected)
            })
            self.assertEqual(plan["manifest"]["provenance"]["checkout"], str(repo))
            self.assertTrue(all(
                Path(item["source"]).is_relative_to(repo)
                and Path(item["source"]) == repo / item["relative"]
                for item in plan["sources"]
            ))

            archive_bytes = self._archive(plan, repo)
            with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as archive:
                members = archive.getmembers()
                self.assertEqual(members[0].name, "manifest.json")
                self.assertEqual({member.name for member in members}, {"manifest.json"} | expected)
                self.assertEqual(json.loads(archive.extractfile(members[0]).read()), plan["manifest"])

            changed = repo / "pi/apps/audiobooks/audiobook_server.py"
            changed.write_text("SOURCE_MARKER = 'changed after planning'\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                deployment.make_archive(plan, repo, io.BytesIO())

    def test_service_digests_cover_only_each_services_runtime_dependencies(self):
        cases = {
            "pi/apps/media_organizer/records.py": set(),
            "pi/apps/media_organizer/config.py": set(),
            "pi/apps/media_organizer/cli.py": set(),
            "pi/apps/video_library/players/vlc_player.py": {"video-library.service"},
            "pi/apps/video_library/static/video_library.js": {"video-library.service"},
            "shared/python/sonos_tasks.py": {"video-library.service"},
            "shared/__init__.py": {"video-library.service", "vanpi-metered.service"},
            "shared/python/__init__.py": {"video-library.service", "vanpi-metered.service"},
            "pi/apps/audiobooks/audiobook_server.py": {"audiobooks.service"},
            "pi/apps/bme280/bme280_mqtt.py": {"bme280-mqtt.service"},
            "pi/package_runtime.py": set(deployment.SERVICES),
            "pi/__init__.py": set(deployment.SERVICES),
            "pi/apps/__init__.py": set(deployment.SERVICES),
            "pi/scripts/__init__.py": set(),
        }
        for relative, expected in cases.items():
            with self.subTest(relative=relative), self.fixture() as repo:
                before = deployment.build_plan(repo)["manifest"]["services"]
                path = repo / relative
                path.write_text(path.read_text() + "CHANGED = True\n")
                after = deployment.build_plan(repo)["manifest"]["services"]
                changed = {unit for unit in deployment.SERVICES if before[unit] != after[unit]}
                self.assertEqual(changed, expected)

    def test_source_files_rejects_symlinked_source(self):
        with self.fixture() as repo:
            outside = repo / "outside.py"
            outside.write_text("SOURCE_MARKER = 'outside'\n", encoding="utf-8")
            (repo / "pi/scripts/python/unsafe.py").symlink_to(outside)
            with self.assertRaises(ValueError):
                deployment.source_files(repo)

    def test_minimal_checkout_dry_run_is_local_and_legacy_is_frozen(self):
        with self.fixture(copy_script=True) as repo:
            fake_bin, marker = self._network_poison(repo)
            environment = os.environ.copy()
            environment["PATH"] = f"{fake_bin}:/usr/bin:/bin"
            script = str(repo / "pi/deploy_python.py")
            result = subprocess.run(
                [sys.executable, script, "--dry-run"], cwd=repo, env=environment,
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            plan = json.loads(result.stdout)
            self.assertEqual(plan["manifest"]["provenance"]["checkout"], str(repo))
            self.assertFalse(marker.exists())

            legacy = subprocess.run(
                [sys.executable, script, "--dry-run", "--legacy-flatten"],
                cwd=repo, env=environment, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(legacy.returncode, 0)
            self.assertIn("retired", legacy.stderr)
            self.assertFalse(marker.exists())

            for option, expected_mode in (("--activate", "activate"), ("--update", "update")):
                mode_result = subprocess.run(
                    [sys.executable, script, "--dry-run", option, "--service", SAMPLE],
                    cwd=repo, env=environment, capture_output=True, text=True, check=False,
                )
                self.assertEqual(mode_result.returncode, 0, mode_result.stderr)
                mode_plan = json.loads(mode_result.stdout)
                self.assertEqual(mode_plan["mode"], expected_mode)
                self.assertIn("not selected", mode_plan["units"]["audiobooks.service"])
                self.assertFalse(marker.exists())

    def test_actual_repository_dry_run_contains_only_direct_allowlisted_sources(self):
        with tempfile.TemporaryDirectory(prefix="python-deployment-network-") as name:
            fake_bin, marker = self._network_poison(Path(name))
            environment = os.environ.copy()
            environment["PATH"] = f"{fake_bin}:/usr/bin:/bin"
            result = subprocess.run(
                [sys.executable, str(DEPLOY_SCRIPT), "--dry-run"],
                cwd=REPOSITORY_ROOT, env=environment, capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            plan = json.loads(result.stdout)
            expected_python = {
                f"{directory}/{path.name}"
                for directory in deployment.MODULE_DIRS
                for path in (REPOSITORY_ROOT / directory).glob("*.py")
            }
            expected = (
                expected_python | set(deployment.INITIALIZERS) | set(deployment.ASSETS)
                | {f"pi/services/{unit}" for unit in deployment.SERVICES}
            )
            self.assertEqual(set(plan["manifest"]["files"]), expected)
            self.assertEqual(set(deployment.source_files(REPOSITORY_ROOT)), expected)
            for relative in expected:
                parts = PurePosixPath(relative).parts
                for excluded in ("van_compute", "tests", "secrets", "frontend", "node_modules", "__pycache__", ".pytest_cache"):
                    self.assertNotIn(excluded, parts)
            self.assertFalse(marker.exists())

    def test_stage_leaves_flat_sentinel_untouched_and_has_no_current(self):
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name) / "packages"
            sentinel = Path(name) / "audiobook_server.py"
            sentinel.write_bytes(b"old flat sentinel")
            plan = deployment.build_plan(repo, mode="stage")
            result = self._install(plan, repo, root, "stage", selected=None)
            self.assertEqual(result["restarted"], [])
            self.assertFalse((root / "current").exists())
            self.assertEqual(sentinel.read_bytes(), b"old flat sentinel")
            self.assertTrue((root / "releases" / plan["release"] / "manifest.json").is_file())

    def test_first_activation_is_explicit_and_saves_unit_and_state(self):
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name) / "packages"
            services = self._services()
            plan = deployment.build_plan(repo)
            archive = self._archive(plan, repo)
            with self.assertRaises(ValueError):
                deployment.install_release(io.BytesIO(archive), root, "update", services=services,
                                           selected=[SAMPLE])
            self.assertFalse((root / "current").exists())
            self.assertFalse((root / "pre-package-units").exists())
            self.assertEqual(services.restart_calls, [])

            result = deployment.install_release(
                io.BytesIO(archive), root, "activate", services=services,
                selected=[SAMPLE],
            )
            backup = root / "pre-package-units" / (SAMPLE + ".backup")
            self.assertEqual(result["restarted"], [SAMPLE])
            self.assertEqual((backup / SAMPLE).read_bytes(), flat_unit(SAMPLE))
            self.assertEqual(
                json.loads((root / "service-state" / (SAMPLE + ".json")).read_bytes()),
                {"release": plan["release"], "digest": plan["manifest"]["services"][SAMPLE]},
            )
            self.assertEqual(json.loads((root / "activated.json").read_bytes()), {"release": plan["release"]})
            self.assertFalse((root / "pending-restarts" / (SAMPLE + ".json")).exists())

    def test_all_four_activation_saves_each_unit_and_restarts_only_active(self):
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name) / "packages"
            active = {SAMPLE, "audiobooks.service"}
            services = self._services(active=active)
            plan = deployment.build_plan(repo)
            services.bind_release_root(root)
            result = deployment.install_release(
                io.BytesIO(self._archive(plan, repo)), root, "activate", services=services
            )
            self.assertEqual(result["restarted"], [
                unit for unit in deployment.SERVICES if unit in active
            ])
            self.assertEqual(set(services.units), set(deployment.SERVICES))
            for unit in deployment.SERVICES:
                backup = root / "pre-package-units" / (unit + ".backup")
                if deployment.SERVICES[unit]['flat'] is not None:
                    self.assertEqual((backup / unit).read_bytes(), flat_unit(unit))
                else:
                    self.assertFalse(backup.exists())
                state = json.loads((root / "service-state" / (unit + ".json")).read_bytes())
                self.assertEqual(state, {
                    "release": plan["release"],
                    "digest": plan["manifest"]["services"][unit],
                })
                self.assertEqual(services.units[unit], package_unit(unit))

    def test_all_four_noop_update_repeats_without_install_or_restart(self):
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name) / "packages"
            units = list(deployment.SERVICES)
            services = self._services(active=set(units))
            plan = deployment.build_plan(repo)
            services.bind_release_root(root)
            deployment.install_release(
                io.BytesIO(self._archive(plan, repo)), root, "activate", services=services
            )
            services.install_calls.clear()
            services.restart_calls.clear()

            result = deployment.install_release(
                io.BytesIO(self._archive(plan, repo)), root, "update", services=services
            )
            self.assertEqual(result["restarted"], [])
            self.assertEqual(services.install_calls, [])
            self.assertEqual(services.restart_calls, [])
            self.assertFalse(any((root / "pending-restarts").glob("*.json")))
            for unit in units:
                self.assertEqual(
                    json.loads((root / "service-state" / (unit + ".json")).read_bytes()),
                    {
                        "release": plan["release"],
                        "digest": plan["manifest"]["services"][unit],
                    },
                )

    def test_scoped_activation_can_be_routinely_updated(self):
        unit = "video-library.service"
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name) / "packages"
            services = self._services(active=(unit,))
            first = deployment.build_plan(repo, selected=[unit])
            self._install(first, repo, root, "activate", services=services, selected=[unit])
            services.restart_calls.clear()
            player = repo / "pi/apps/video_library/players/vlc_player.py"
            player.write_text(player.read_text() + "CHANGED = True\n")
            second = deployment.build_plan(repo, selected=[unit])
            result = self._install(second, repo, root, "update", services=services, selected=[unit])
            self.assertEqual(result["restarted"], [unit])
            self.assertEqual(services.restart_calls, [unit])
            self.assertFalse((root / "service-state" / "audiobooks.service.json").exists())

    def test_scoped_module_and_unit_changes_restart_only_selected_service(self):
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name) / "packages"
            services = self._services()
            first = deployment.build_plan(repo)
            self._install(first, repo, root, "activate", services=services)
            services.restart_calls.clear()
            services.install_calls.clear()
            module = repo / SAMPLE_MODULE
            module.write_text("SOURCE_MARKER = 'sample v2'\n")
            second = deployment.build_plan(repo)
            result = self._install(second, repo, root, "update", services=services)
            self.assertEqual(result["restarted"], [SAMPLE])
            self.assertEqual(services.install_calls, [])

            services.restart_calls.clear()
            unit_path = repo / "pi/services" / SAMPLE
            unit_path.write_bytes(package_unit(SAMPLE, "fixture package v2"))
            third = deployment.build_plan(repo)
            self.assertEqual(second["manifest"]["services"][SAMPLE],
                             third["manifest"]["services"][SAMPLE])
            result = self._install(third, repo, root, "update", services=services)
            self.assertEqual(result["restarted"], [SAMPLE])
            self.assertEqual([call[0] for call in services.install_calls], [SAMPLE])

    def test_all_selected_intents_are_journaled_before_switch_and_complete_incrementally(self):
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name) / "packages"
            units = list(deployment.SERVICES)
            services = self._services(active={"video-library.service", "audiobooks.service", "bme280-mqtt.service"})
            services.restart_failures["audiobooks.service"] = 1
            plan = deployment.build_plan(repo)
            real_replace = deployment.replace_link
            checked = False

            def assert_journaled(root_arg, link_name, target):
                nonlocal checked
                if link_name == "current":
                    checked = True
                    for selected in units:
                        pending = json.loads((root / "pending-restarts" / (selected + ".json")).read_bytes())
                        self.assertEqual(pending["release"], plan["release"])
                        self.assertEqual(
                            pending["digest"], plan["manifest"]["services"][selected]
                        )
                        self.assertIsInstance(pending["restart"], bool)
                return real_replace(root_arg, link_name, target)

            with mock.patch.object(deployment, "replace_link", side_effect=assert_journaled):
                with self.assertRaises(RuntimeError):
                    self._install(plan, repo, root, "activate", services=services, selected=units)
            self.assertTrue(checked)
            self.assertTrue((root / "service-state" / (units[0] + ".json")).is_file())
            self.assertFalse((root / "pending-restarts" / (units[0] + ".json")).exists())
            for unit in units[1:]:
                self.assertTrue((root / "pending-restarts" / (unit + ".json")).is_file())
                self.assertFalse((root / "service-state" / (unit + ".json")).exists())

            services.restart_calls.clear()
            self._install(plan, repo, root, "activate", services=services,
                          selected=["audiobooks.service"])
            self.assertEqual(services.restart_calls, ["audiobooks.service"])
            services.restart_calls.clear()
            self._install(plan, repo, root, "activate", services=services,
                          selected=["bme280-mqtt.service"])
            self.assertEqual(services.restart_calls, ["bme280-mqtt.service"])
            services.restart_calls.clear()
            self._install(plan, repo, root, "activate", services=services,
                          selected=["vanpi-metered.service"])
            self.assertEqual(services.restart_calls, [])
            self.assertFalse(any((root / "pending-restarts").glob("*.json")))
            self.assertEqual({p.name for p in (root / "service-state").glob("*.json")},
                             {unit + ".json" for unit in units})

    def test_pending_reload_failure_reinstalls_unit_before_retry(self):
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name) / "packages"
            services = self._services()
            plan = deployment.build_plan(repo)
            original = services.install_unit

            def fail_after_copy(unit, source):
                original(unit, source)
                raise RuntimeError("simulated daemon-reload failure")

            services.install_unit = fail_after_copy
            with self.assertRaises(RuntimeError):
                self._install(plan, repo, root, "activate", services=services)
            pending = json.loads((root / "pending-restarts" / (SAMPLE + ".json")).read_bytes())
            self.assertTrue(pending["restart"])
            services.install_unit = original
            self._install(plan, repo, root, "activate", services=services)
            self.assertEqual(len(services.install_calls), 2)
            self.assertEqual(services.restart_calls, [SAMPLE])

    def test_inactive_service_pending_reload_retry_does_not_start_it(self):
        unit = "audiobooks.service"
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name) / "packages"
            services = self._services(active=set())
            plan = deployment.build_plan(repo, selected=[unit])
            original = services.install_unit

            def fail_after_copy(selected, source):
                original(selected, source)
                raise RuntimeError("simulated inactive daemon-reload failure")

            services.install_unit = fail_after_copy
            with self.assertRaises(RuntimeError):
                self._install(plan, repo, root, "activate", services=services, selected=[unit])
            pending_path = root / "pending-restarts" / (unit + ".json")
            pending = json.loads(pending_path.read_bytes())
            self.assertEqual(pending, {
                "release": plan["release"],
                "digest": plan["manifest"]["services"][unit],
                "restart": False,
            })
            self.assertNotIn(unit, services.active)
            self.assertEqual(services.restart_calls, [])

            services.install_unit = original
            result = self._install(plan, repo, root, "activate", services=services, selected=[unit])
            self.assertEqual(result["restarted"], [])
            self.assertEqual(len(services.install_calls), 2)
            self.assertEqual(services.restart_calls, [])
            self.assertNotIn(unit, services.active)
            self.assertFalse(pending_path.exists())
            self.assertTrue((root / "service-state" / (unit + ".json")).is_file())

    def test_update_preserves_intentionally_inactive_service(self):
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name) / "packages"
            services = self._services()
            self._install(deployment.build_plan(repo), repo, root, "activate", services=services)
            services.active.remove(SAMPLE)
            services.restart_calls.clear()
            (repo / SAMPLE_MODULE).write_text("CHANGED = True\n")
            plan = deployment.build_plan(repo)
            result = self._install(plan, repo, root, "update", services=services)
            self.assertEqual(result["restarted"], [])
            self.assertEqual(services.restart_calls, [])

    def test_foreign_unit_or_overriding_dropin_refuses_all_selected_before_cutover(self):
        for case in ("foreign-unit", "dropin"):
            with self.subTest(case=case), self.fixture() as repo, tempfile.TemporaryDirectory() as name:
                root = Path(name) / "packages"
                services = self._services(active=set())
                selected = ["audiobooks.service", "video-library.service"]
                if case == "foreign-unit":
                    services.units["video-library.service"] = b"[Service]\nExecStart=/bin/foreign\n"
                else:
                    services.dropins_by_unit["video-library.service"] = {
                        "override.conf": b"[Service]\nExecStart=\nExecStart=/bin/foreign\n"
                    }
                before = dict(services.units)
                with self.assertRaises(ValueError):
                    self._install(deployment.build_plan(repo), repo, root, "activate",
                                  services=services, selected=selected)
                self.assertFalse((root / "current").exists())
                self.assertFalse((root / "pre-package-units").exists())
                self.assertFalse((root / "pending-restarts").exists())
                self.assertEqual(services.units, before)
                self.assertEqual(services.install_calls, [])
                self.assertEqual(services.restart_calls, [])

    def test_update_refuses_each_service_after_flat_rollback_even_with_backup(self):
        for unit in deployment.SERVICES:
            with self.subTest(unit=unit), self.fixture() as repo, tempfile.TemporaryDirectory() as name:
                root = Path(name) / "packages"
                services = self._services(active=set())
                self._install(deployment.build_plan(repo), repo, root, "activate",
                              services=services, selected=list(deployment.SERVICES))
                state = root / "service-state" / (unit + ".json")
                state.unlink()
                services.units[unit] = flat_unit(unit, "operator rollback")
                before_link = os.readlink(root / "current")
                before_unit = services.units[unit]
                with self.assertRaises(ValueError):
                    self._install(deployment.build_plan(repo), repo, root, "update",
                                  services=services, selected=[unit])
                self.assertEqual(os.readlink(root / "current"), before_link)
                self.assertEqual(services.units[unit], before_unit)
                self.assertEqual(services.restart_calls, [])


if __name__ == "__main__":
    unittest.main()

