"""Fixture repository, release and install helpers shared by the Python deployment tests."""
import io
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
from contextlib import contextmanager
import unittest
from unittest import mock

from pi import deploy_python as deployment
from pi.tests.python_deployment_fixtures import FIXTURE_MODULES
from pi.tests.python_deployment_services import FakeSystemServices, package_unit


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_SCRIPT = REPOSITORY_ROOT / "pi" / "deploy_python.py"
# The unit transaction tests deploy when one service is enough.
SAMPLE = "video-library.service"
SAMPLE_MODULE = "pi/apps/video_library/video_library_server.py"


class PythonDeploymentHarness(unittest.TestCase):
    @staticmethod
    def _git(root, *args):
        return subprocess.run(
            ["/usr/bin/git", "-C", str(root), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    @classmethod
    def _commit_fixture(cls, root):
        cls._git(root, "init", "--quiet")
        cls._git(root, "config", "user.email", "fixture@example.invalid")
        cls._git(root, "config", "user.name", "Python deployment fixture")
        cls._git(root, "add", ".")
        cls._git(root, "commit", "--quiet", "-m", "fixture")

    @classmethod
    def _populate_fixture(cls, root, copy_script=False):
        for relative in deployment.INITIALIZERS:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("PACKAGE_MARKER = 'initializer'\n", encoding="utf-8")

        for directory, names in FIXTURE_MODULES.items():
            directory_path = root / directory
            directory_path.mkdir(parents=True, exist_ok=True)
            for name in names:
                value = f"{directory}/{name}"
                (directory_path / name).write_text(
                    f"SOURCE_MARKER = {value!r}\n", encoding="utf-8"
                )

        for relative in deployment.ASSETS:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"asset marker: {relative}\n", encoding="utf-8")

        unit_directory = root / "pi" / "services"
        unit_directory.mkdir(parents=True, exist_ok=True)
        for unit in deployment.SERVICES:
            (unit_directory / unit).write_bytes(package_unit(unit))

        if copy_script:
            destination = root / "pi" / "deploy_python.py"
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(DEPLOY_SCRIPT, destination)

        cls._commit_fixture(root)

    @classmethod
    @contextmanager
    def fixture(cls, copy_script=False):
        with tempfile.TemporaryDirectory(prefix="python-deployment-") as name:
            root = Path(name).resolve()
            cls._populate_fixture(root, copy_script=copy_script)
            yield root

    @staticmethod
    def _archive(plan, repo):
        output = io.BytesIO()
        deployment.make_archive(plan, repo, output)
        return output.getvalue()

    @staticmethod
    def _services(active=(SAMPLE,)):
        return FakeSystemServices(active=set(active))

    @staticmethod
    def _install(plan, repo, root, mode, services=None, selected=(SAMPLE,)):
        if services is not None and hasattr(services, "bind_release_root"):
            services.bind_release_root(root)
        stream = io.BytesIO(PythonDeploymentHarness._archive(plan, repo))
        return deployment.install_release(
            stream,
            root,
            mode,
            services=services,
            selected=selected,
        )

    @staticmethod
    def _current_snapshot(root):
        active = deployment.current_release(root)
        files = {
            path.relative_to(active).as_posix(): path.read_bytes()
            for path in active.rglob("*")
            if path.is_file()
        }
        return os.readlink(root / "current"), files

    @staticmethod
    def _manual_archive(manifest, repo, omit=(), replacements=None, extra=None, symlink=None):
        replacements = replacements or {}
        omit = set(omit)
        with io.BytesIO() as output:
            with tarfile.open(fileobj=output, mode="w") as archive:
                raw = deployment.encoded(manifest)
                member = tarfile.TarInfo("manifest.json")
                member.size = len(raw)
                member.mode = 0o644
                archive.addfile(member, io.BytesIO(raw))
                for relative in manifest["files"]:
                    if relative in omit:
                        continue
                    member = tarfile.TarInfo(relative)
                    member.mode = 0o644
                    if relative == symlink:
                        member.type = tarfile.SYMTYPE
                        member.linkname = "outside"
                        member.size = 0
                        archive.addfile(member)
                        continue
                    data = replacements.get(relative, (repo / relative).read_bytes())
                    member.size = len(data)
                    archive.addfile(member, io.BytesIO(data))
                if extra is not None:
                    name, data = extra
                    member = tarfile.TarInfo(name)
                    member.mode = 0o644
                    member.size = len(data)
                    archive.addfile(member, io.BytesIO(data))
            return output.getvalue()

    @staticmethod
    def _make_release(root, marker, mtime_ns=None):
        payload = f"RELEASE_MARKER = {marker!r}\n".encode()
        manifest = {"schema": 1, "files": {"payload.py": deployment.digest(payload)}}
        release_id = deployment.digest(deployment.encoded(manifest))[:24]
        release = root / "releases" / release_id
        release.mkdir(parents=True)
        (release / "payload.py").write_bytes(payload)
        (release / "manifest.json").write_bytes(deployment.encoded(manifest))
        if mtime_ns is not None:
            os.utime(release, ns=(mtime_ns, mtime_ns))
        return release

    @classmethod
    @contextmanager
    def _gc_root(cls, count=6):
        with tempfile.TemporaryDirectory(prefix="python-release-gc-") as name:
            root = Path(name).resolve() / "packages"
            (root / "releases").mkdir(parents=True)
            releases = [
                cls._make_release(root, f"seed-{index}", (index + 1) * 1_000_000_000)
                for index in range(count)
            ]
            services = FakeSystemServices(active=set())
            services.bind_release_root(root)
            yield root, releases, services

    @staticmethod
    def _collect_gc(root, services, installed, mount_points=None):
        import fcntl

        mounts = [Path("/")] if mount_points is None else mount_points
        if isinstance(mounts, BaseException):
            mount_patch = mock.patch.object(deployment, "mount_points", side_effect=mounts)
        else:
            mount_patch = mock.patch.object(deployment, "mount_points", return_value=mounts)
        with (root / ".install.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mount_patch:
                return deployment.collect_releases(root, lock, services, installed)

    @staticmethod
    def _network_poison(root):
        fake_bin = root / "poisoned-bin"
        fake_bin.mkdir()
        marker = root / "network-invocations"
        marker_literal = str(marker).replace("'", "'\\''")
        body = (
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$0\" >> '{marker_literal}'\n"
            "exit 97\n"
        )
        for name in ("ssh", "scp", "rsync", "curl", "wget", "systemctl", "launchctl"):
            executable = fake_bin / name
            executable.write_text(body, encoding="utf-8")
            executable.chmod(0o755)
        return fake_bin, marker
