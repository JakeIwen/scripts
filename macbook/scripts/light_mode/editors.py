"""Temporary theme-only edits to the default Cursor and VS Code user settings."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import secrets
import stat
from typing import TypedDict

from .jsonc import JsoncObject


_THEMES = {"Cursor": "Cursor Light", "Code": "Light 2026"}
_THEME = "workbench.colorTheme"
_AUTO = "window.autoDetectColorScheme"
_FILENAME = "settings.json"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class ThemeRecord(TypedDict):
    # Keep the original JSON string token, not just its value, to restore escapes.
    original: str | None


def _validate(app: str, record: dict) -> tuple[str, str | None]:
    if not isinstance(app, str) or app not in _THEMES:
        raise ValueError("Unknown editor")
    if not isinstance(record, dict) or record.keys() != {"original"}:
        raise ValueError("Invalid editor theme record")
    original = record["original"]
    if original is not None:
        if not isinstance(original, str) or not original.startswith('"'):
            raise ValueError("Invalid original editor theme")
        try:
            value, end = json.JSONDecoder().raw_decode(original)
        except ValueError:
            raise ValueError("Invalid original editor theme") from None
        if end != len(original) or value == _THEMES[app]:
            raise ValueError("Invalid original editor theme")
        try:
            original.encode("utf-8")
        except UnicodeError:
            raise ValueError("Invalid original editor theme") from None
    return _THEMES[app], original


@contextmanager
def _settings_dir(home: Path, app: str):
    try:
        with ExitStack() as stack:
            directory = None
            try:
                for part in (home, "Library", "Application Support", app, "User"):
                    directory = os.open(part, _DIR_FLAGS, dir_fd=directory)
                    stack.callback(os.close, directory)
            except FileNotFoundError:
                yield None
            else:
                yield directory
    except OSError as error:
        # OS exceptions can contain a full path; never expose it to panel callers.
        raise OSError(error.errno, "Editor settings I/O failed") from None


def _version(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_uid,
            info.st_gid, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True)
class _Snapshot:
    raw: bytes
    info: os.stat_result


def _read(directory: int | None) -> _Snapshot | None:
    if directory is None:
        return None
    try:
        initial = os.stat(_FILENAME, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1 or initial.st_uid != os.geteuid():
        raise ValueError("Editor settings must be a regular user-owned file with one link")
    descriptor = os.open(_FILENAME, _FILE_FLAGS, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as stream:
        if _version(initial) != _version(os.fstat(descriptor)):
            raise ValueError("Editor settings changed while reading")
        raw = stream.read()
        if _version(initial) != _version(os.fstat(descriptor)):
            raise ValueError("Editor settings changed while reading")
    return _Snapshot(raw, initial)


def _check_current(directory: int | None, initial_dir: int, initial: _Snapshot) -> None:
    if directory is None or not os.path.samestat(os.fstat(directory), os.fstat(initial_dir)):
        raise ValueError("Editor settings directory changed before replacement")
    current = _read(directory)
    if current is None or _version(current.info) != _version(initial.info) or current.raw != initial.raw:
        raise ValueError("Editor settings changed before replacement")
    info = os.stat(_FILENAME, dir_fd=directory, follow_symlinks=False)
    if _version(info) != _version(initial.info):
        raise ValueError("Editor settings changed before replacement")


def _replace(home: Path, app: str, directory: int, initial: _Snapshot, text: str) -> None:
    # Use a private sibling so the final rename is atomic, and anchor both names
    # to verified directory descriptors instead of following new symlinks.
    name = f".{_FILENAME}.{secrets.token_hex(16)}.tmp"
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(text.encode("utf-8"))
            stream.flush()
            if os.fstat(descriptor).st_gid != initial.info.st_gid:
                os.fchown(descriptor, -1, initial.info.st_gid)
            os.fchmod(descriptor, stat.S_IMODE(initial.info.st_mode))
            os.fsync(descriptor)
        with _settings_dir(home, app) as current_dir:
            _check_current(current_dir, directory, initial)
            os.replace(name, _FILENAME, src_dir_fd=directory, dst_dir_fd=current_dir)
    finally:
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass


def _automatic(settings: JsoncObject) -> bool:
    member = settings.members.get(_AUTO)
    if member is None:
        return False
    if not isinstance(member.value, bool):
        raise ValueError("Invalid automatic editor theme setting")
    return member.value


def plan(home: Path) -> dict[str, ThemeRecord]:
    """Return only editors needing an override, without mutating their files."""
    records = {}
    for app, target in _THEMES.items():
        with _settings_dir(home, app) as directory:
            initial = _read(directory)
        if initial is None:
            continue
        settings = JsoncObject.parse(initial.raw)
        if _automatic(settings):
            continue
        theme = settings.members.get(_THEME)
        if theme is not None:
            if not isinstance(theme.value, str):
                raise ValueError("Invalid editor theme setting")
            if theme.value == target:
                continue
        records[app] = ThemeRecord(original=settings.token(_THEME))
    return records


def apply(home: Path, app: str, record: dict) -> None:
    """Install the override if the original theme still matches the plan."""
    target, original = _validate(app, record)
    token = json.dumps(target)
    with _settings_dir(home, app) as directory:
        initial = _read(directory)
        if directory is None or initial is None:
            raise FileNotFoundError(errno.ENOENT, "Editor settings no longer exist")
        settings = JsoncObject.parse(initial.raw)
        if _automatic(settings):
            raise ValueError("Automatic editor theme enabled since planning")
        theme = settings.members.get(_THEME)
        if theme is not None and theme.value == target:
            return
        if settings.token(_THEME) != original:
            raise ValueError("Editor theme changed since planning")
        _replace(home, app, directory, initial, settings.with_value(_THEME, token))


def restore(home: Path, app: str, record: dict) -> None:
    """Restore the saved theme only while the current value matches our override."""
    target, original = _validate(app, record)
    with _settings_dir(home, app) as directory:
        initial = _read(directory)
        if directory is None or initial is None:
            return
        settings = JsoncObject.parse(initial.raw)
        theme = settings.members.get(_THEME)
        if theme is None or theme.value != target:
            return
        restored = (settings.with_value(_THEME, original) if original is not None
                    else settings.without_key(_THEME, json.dumps(target)))
        _replace(home, app, directory, initial, restored)
