"""What the release receiver refuses, and collection of old releases."""
import io
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest
from unittest import mock

from pi import deploy_python as deployment
from pi.tests.python_deployment_services import FakeSystemServices
from pi.tests.python_deployment_harness import (
    PythonDeploymentHarness,
    SAMPLE,
)


SAMPLE_MODULE = "pi/apps/video_library/video_library_server.py"


class InterruptedArchive(io.BytesIO):
    def __init__(self, data, cutoff):
        super().__init__(data)
        self.cutoff = cutoff

    def read(self, size=-1):
        position = self.tell()
        if position >= self.cutoff:
            raise OSError("simulated interrupted archive stream")
        if size < 0 or position + size > self.cutoff:
            size = self.cutoff - position
        return super().read(size)

    def readinto(self, buffer):
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)


class PythonReleaseSafetyTests(PythonDeploymentHarness):
    def test_invalid_archives_never_change_current(self):
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name) / "packages"
            services = self._services()
            plan = deployment.build_plan(repo)
            self._install(plan, repo, root, "activate", services=services)
            before = self._current_snapshot(root)
            manifest = plan["manifest"]
            first_relative = next(iter(manifest["files"]))
            last_relative = next(reversed(manifest["files"]))
            invalid_inputs = (
                ("corrupt", io.BytesIO(self._manual_archive(
                    manifest, repo, replacements={first_relative: b"not expected"})), (ValueError,)),
                ("traversal", io.BytesIO(self._manual_archive(
                    manifest, repo, extra=("../outside.py", b"escape"))), (ValueError,)),
                ("symlink", io.BytesIO(self._manual_archive(
                    manifest, repo, symlink=first_relative)), (ValueError,)),
                ("incomplete", io.BytesIO(self._manual_archive(
                    manifest, repo, omit=(last_relative,))), (ValueError,)),
                ("interrupted", InterruptedArchive(
                    self._archive(plan, repo), max(1024, len(self._archive(plan, repo)) // 2)),
                 (OSError, tarfile.TarError)),
            )
            for label, stream, errors in invalid_inputs:
                with self.subTest(label=label):
                    with self.assertRaises(errors):
                        deployment.install_release(stream, root, "update", services=services,
                                                   selected=[SAMPLE])
                    self.assertEqual(self._current_snapshot(root), before)

    def test_unsupported_current_path_is_refused_without_changes(self):
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name) / "packages"
            releases = root / "releases"
            releases.mkdir(parents=True)
            (root / "current").symlink_to("releases/not-a-release")
            with self.assertRaises(ValueError):
                self._install(deployment.build_plan(repo), repo, root, "update", services=self._services())
            self.assertEqual(os.readlink(root / "current"), "releases/not-a-release")
            self.assertEqual(list(releases.iterdir()), [])

    def test_receiver_refuses_symlinked_release_directories(self):
        with self.fixture() as repo:
            plan = deployment.build_plan(repo)
            for component in ("root", "releases", "release"):
                with self.subTest(component=component), tempfile.TemporaryDirectory() as name:
                    base = Path(name)
                    root = base / "packages"
                    outside = base / "outside"
                    outside.mkdir()
                    if component == "root":
                        root.symlink_to(outside, target_is_directory=True)
                    else:
                        root.mkdir()
                        if component == "releases":
                            (root / "releases").symlink_to(outside, target_is_directory=True)
                        else:
                            (root / "releases").mkdir()
                            (root / "releases" / plan["release"]).symlink_to(outside, target_is_directory=True)
                    with self.assertRaises(ValueError):
                        self._install(plan, repo, root, "stage", selected=None)
                    self.assertEqual(list(outside.iterdir()), [])
                    self.assertFalse((root / "current").exists())

    def test_mount_points_keeps_same_device_mounts_and_decodes_paths(self):
        mountinfo = (
            "36 25 0:31 / / rw,relatime - apfs /dev/disk1s1 rw\n"
            "37 36 0:31 /bind /tmp/same\\040device rw - apfs /dev/disk1s1 rw\n"
        )
        with mock.patch.object(Path, "read_text", return_value=mountinfo):
            self.assertEqual(deployment.mount_points(), [Path("/"), Path("/tmp/same device")])
        for label, value in (
            ("empty", ""), ("malformed", "too few fields\n"),
            ("nonabsolute", "37 36 0:31 /bind relative rw - apfs disk rw\n"),
        ):
            with self.subTest(label=label), mock.patch.object(Path, "read_text", return_value=value):
                with self.assertRaises(ValueError):
                    deployment.mount_points()
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("mountinfo unreadable")):
            with self.assertRaises(PermissionError):
                deployment.mount_points()

    def test_collect_releases_retains_four_independent_running_releases(self):
        with self._gc_root(count=13) as (root, releases, services):
            (root / "current").symlink_to(f"releases/{releases[0].name}")
            (root / "previous").symlink_to(f"releases/{releases[1].name}")
            installed = releases[2]
            for unit, release in zip(deployment.SERVICES, releases[3:7]):
                services.active.add(unit)
                services.set_running_release(unit, release)
            result = self._collect_gc(root, services, installed)
            expected = {
                release.name for release in
                [*releases[0:7], *releases[-deployment.RETAIN_NEWEST:]]
            }
            actual = {path.name for path in (root / "releases").iterdir()}
            self.assertEqual(result["status"], "ok")
            self.assertEqual(actual, expected)
            self.assertEqual(set(result["kept"]), expected)

    def test_stage_activate_and_update_success_collect_old_releases(self):
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve() / "packages"
            old = [self._make_release(root, f"old-{index}", (index + 1) * 1_000_000_000)
                   for index in range(5)]
            backup = root / "backups/operator-copy"
            backup.parent.mkdir()
            backup.write_bytes(b"backup sentinel")
            services = self._services()
            with mock.patch.object(deployment, "mount_points", return_value=[Path("/")]):
                staged = self._install(deployment.build_plan(repo), repo, root, "stage",
                                       services=FakeSystemServices(active=set()), selected=None)
                self.assertEqual(staged["gc"]["status"], "ok")
                self.assertFalse(old[0].exists())
                first = deployment.build_plan(repo)
                activated = self._install(first, repo, root, "activate", services=services)
                self.assertEqual(activated["gc"]["status"], "ok")
                (repo / SAMPLE_MODULE).write_text("SOURCE_MARKER = 'gc update'\n")
                second = deployment.build_plan(repo)
                updated = self._install(second, repo, root, "update", services=services)
            self.assertEqual(updated["gc"]["status"], "ok")
            self.assertEqual(os.readlink(root / "current"), f"releases/{second['release']}")
            self.assertEqual(os.readlink(root / "previous"), f"releases/{first['release']}")
            self.assertEqual(backup.read_bytes(), b"backup sentinel")

    def test_collect_releases_skips_unsafe_filesystem_ambiguity(self):
        cases = (
            "same-device-mount", "mountinfo-error", "release-symlink", "nested-symlink",
            "unexpected-name", "invalid-manifest", "foreign-file", "writable-node",
            "hardlinked-node", "foreign-owner", "different-device", "missing-previous-target",
        )
        for case in cases:
            with self.subTest(case=case), self._gc_root() as (root, releases, services):
                candidate = releases[0]
                mounts = [Path("/")]
                outside_sentinels = []
                if case == "same-device-mount":
                    mounts.append(root / "releases" / releases[1].name / "bind")
                elif case == "mountinfo-error":
                    mounts = PermissionError("mountinfo unreadable")
                elif case == "release-symlink":
                    outside = root / "outside-release"
                    outside.mkdir()
                    sentinel = outside / "sentinel"
                    sentinel.write_bytes(b"outside")
                    outside_sentinels.append((sentinel, b"outside"))
                    shutil.rmtree(candidate)
                    candidate.symlink_to(outside, target_is_directory=True)
                elif case == "nested-symlink":
                    outside = root / "outside.py"
                    outside.write_bytes(b"outside")
                    outside_sentinels.append((outside, b"outside"))
                    (candidate / "payload.py").unlink()
                    (candidate / "payload.py").symlink_to(outside)
                elif case == "unexpected-name":
                    (root / "releases/backup-copy").mkdir()
                elif case == "invalid-manifest":
                    (candidate / "manifest.json").write_bytes(b"{not json")
                elif case == "foreign-file":
                    (candidate / "operator-notes.txt").write_bytes(b"keep me")
                elif case == "writable-node":
                    (candidate / "payload.py").chmod(0o666)
                elif case == "hardlinked-node":
                    outside = root / "outside-hardlink.py"
                    payload = candidate / "payload.py"
                    os.link(payload, outside)
                    outside_sentinels.append((outside, payload.read_bytes()))
                elif case == "missing-previous-target":
                    (root / "previous").symlink_to("releases/" + "f" * 24)

                backup = root / "backups/sentinel"
                backup.parent.mkdir(exist_ok=True)
                backup.write_bytes(b"untouched")
                before = {path.name for path in (root / "releases").iterdir()}
                if case in ("foreign-owner", "different-device"):
                    original_lstat = Path.lstat

                    def ambiguous_lstat(path, *args, **kwargs):
                        info = original_lstat(path, *args, **kwargs)
                        if path == candidate:
                            fields = list(info)
                            fields[4 if case == "foreign-owner" else 2] += 1
                            return os.stat_result(fields)
                        return info

                    with mock.patch.object(Path, "lstat", ambiguous_lstat):
                        result = self._collect_gc(root, services, releases[-1], mount_points=mounts)
                else:
                    result = self._collect_gc(root, services, releases[-1], mount_points=mounts)
                self.assertEqual(result["status"], "skipped")
                self.assertEqual(result["removed"], [])
                self.assertEqual({path.name for path in (root / "releases").iterdir()}, before)
                self.assertEqual(backup.read_bytes(), b"untouched")
                for sentinel, expected in outside_sentinels:
                    self.assertEqual(sentinel.read_bytes(), expected)

    def test_collect_releases_skips_ambiguous_records_for_every_service(self):
        cases = (
            "missing-record", "unreadable-record", "pid-mismatch", "invocation-mismatch",
            "package-mismatch", "transitional-state", "service-query-error",
        )
        for unit in (*deployment.SERVICES, *deployment.EXTERNAL_CONSUMERS):
            for case in cases:
                with self.subTest(unit=unit, case=case), self._gc_root() as (root, releases, services):
                    services.active.add(unit)
                    services.set_running_release(unit, releases[0])
                    valid_state = services.service_state(unit)
                    if case == "missing-record":
                        services.running_records[unit] = None
                    elif case == "unreadable-record":
                        services.running_record_errors[unit] = PermissionError("record unreadable")
                    elif case == "pid-mismatch":
                        services.state_overrides[unit] = valid_state
                        services.running_records[unit]["pid"] += 1
                    elif case == "invocation-mismatch":
                        services.state_overrides[unit] = valid_state
                        services.running_records[unit]["invocation_id"] = "f" * 32
                    elif case == "package-mismatch":
                        services.running_records[unit]["package_path"] = str(root / "outside/pi")
                    elif case == "transitional-state":
                        services.state_overrides[unit] = {
                            "ActiveState": "activating",
                            "MainPID": valid_state["MainPID"],
                            "InvocationID": valid_state["InvocationID"],
                        }
                    elif case == "service-query-error":
                        services.state_errors[unit] = RuntimeError("systemctl unavailable")
                    before = {path.name for path in (root / "releases").iterdir()}
                    result = self._collect_gc(root, services, releases[-1])
                    self.assertEqual(result["status"], "skipped")
                    self.assertEqual(result["removed"], [])
                    self.assertEqual({path.name for path in (root / "releases").iterdir()}, before)

    def test_collect_releases_skips_absent_unheld_or_replaced_lock(self):
        import fcntl

        for case in ("absent", "unheld", "replaced"):
            with self.subTest(case=case), self._gc_root() as (root, releases, services):
                lock_path = root / ".install.lock"
                lock = lock_path.open("a")
                try:
                    if case != "unheld":
                        fcntl.flock(lock, fcntl.LOCK_EX)
                    if case == "absent":
                        lock_path.unlink()
                    elif case == "replaced":
                        lock_path.unlink()
                        lock_path.write_bytes(b"replacement")
                    before = {path.name for path in (root / "releases").iterdir()}
                    with mock.patch.object(deployment, "mount_points", return_value=[Path("/")]):
                        result = deployment.collect_releases(root, lock, services, releases[-1])
                finally:
                    lock.close()
                self.assertEqual(result["status"], "skipped")
                self.assertEqual(result["removed"], [])
                self.assertEqual({path.name for path in (root / "releases").iterdir()}, before)

    def test_gc_deletion_error_does_not_undo_activation_or_restart(self):
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve() / "packages"
            backup = root / "backups/operator-copy"
            backup.parent.mkdir(parents=True)
            backup.write_bytes(b"backup sentinel")
            services = self._services()
            with mock.patch.object(deployment, "mount_points", return_value=[Path("/")]):
                first = deployment.build_plan(repo)
                self._install(first, repo, root, "activate", services=services)
                candidates = [self._make_release(root, f"delete-error-{index}",
                                                 (index + 1) * 1_000_000_000)
                              for index in range(5)]
                (repo / SAMPLE_MODULE).write_text("SOURCE_MARKER = 'restart before gc error'\n")
                second = deployment.build_plan(repo)
                services.restart_calls.clear()
                real_rmtree = shutil.rmtree

                def fail_candidate(path, *args, **kwargs):
                    if Path(path) == candidates[0]:
                        raise OSError("simulated release deletion failure")
                    return real_rmtree(path, *args, **kwargs)

                with mock.patch.object(deployment.shutil, "rmtree", side_effect=fail_candidate):
                    result = self._install(second, repo, root, "update", services=services)
            self.assertEqual(result["restarted"], [SAMPLE])
            self.assertEqual(result["gc"]["status"], "skipped")
            self.assertEqual(deployment.current_release(root).name, second["release"])
            self.assertTrue(candidates[0].is_dir())
            self.assertEqual(backup.read_bytes(), b"backup sentinel")

    def test_gc_tracks_actual_runtime_across_unrelated_updates_and_external_restart(self):
        with self.fixture() as repo, tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve() / "packages"
            services = self._services()
            audiobook = repo / "pi/apps/audiobooks/audiobook_server.py"
            with mock.patch.object(deployment, "mount_points", return_value=[Path("/")]):
                first = deployment.build_plan(repo)
                self._install(first, repo, root, "activate", services=services)
                original_runtime = root / "releases" / first["release"]
                services.restart_calls.clear()
                for index in range(6):
                    audiobook.write_text(f"SOURCE_MARKER = 'unrelated-{index}'\n")
                    result = self._install(deployment.build_plan(repo), repo, root, "update", services=services)
                    self.assertEqual(result["restarted"], [])
                self.assertTrue(original_runtime.is_dir())
                external_runtime = deployment.current_release(root)
                services.restart(SAMPLE)
                services.restart_calls.clear()
                for index in range(6, 12):
                    audiobook.write_text(f"SOURCE_MARKER = 'unrelated-{index}'\n")
                    result = self._install(deployment.build_plan(repo), repo, root, "update", services=services)
                    self.assertEqual(result["restarted"], [])
            self.assertFalse(original_runtime.exists())
            self.assertTrue(external_runtime.is_dir())
            self.assertNotEqual(deployment.current_release(root), external_runtime)


if __name__ == "__main__":
    unittest.main()
