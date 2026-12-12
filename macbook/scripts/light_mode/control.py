"""One private, crash-recoverable light-mode lease across all panel tabs."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import date
from enum import Enum
import fcntl
import json
import math
from pathlib import Path
import time

from light_mode_contract import LightModeStatus, Source, lease_path
from tool_settings import write_private_json
from . import editors
from .appearance import Appearance, AppearanceError, appearance
from .sun import daylight


class Phase(str, Enum):
    APPLYING = 'applying'
    ACTIVE = 'active'
    RESTORING = 'restoring'


class ControlError(RuntimeError):
    pass


@dataclass
class Lease:
    day: str
    until: float
    source: Source
    dark: bool
    themes: dict[str, dict]
    phase: Phase = Phase.APPLYING

    @classmethod
    def read(cls, path: Path):
        try:
            value = json.loads(path.read_bytes())
        except FileNotFoundError:
            return None
        except ValueError:
            raise ControlError('Unreadable light mode recovery file; no changes made.') from None
        try:
            lease = cls(**value)
            lease.phase = Phase(value['phase'])
            lease.source = Source(lease.source)
            if (type(lease.dark) is not bool or type(lease.until) not in (int, float)
                    or not math.isfinite(lease.until) or date.fromisoformat(lease.day).isoformat() != lease.day
                    or not isinstance(lease.themes, dict)
                    or not all(isinstance(record, dict) for record in lease.themes.values())):
                raise ValueError
            return lease
        except (TypeError, KeyError, ValueError, OverflowError):
            raise ControlError('Invalid light mode recovery file; no changes made.') from None


@contextmanager
def exclusive(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a+b') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ControlError('Light mode is busy. Retry shortly.') from None
        yield


class Controller:
    def __init__(self, home: Path, clock=time.time, sun=daylight, native=appearance):
        self.home = home
        self.path = lease_path(home)
        self.clock, self.sun, self.native = clock, sun, native

    def status(self) -> LightModeStatus:
        lease = Lease.read(self.path)
        if lease:
            error = None
            if lease.phase != Phase.ACTIVE:
                error = ('Finishing a change. If this persists, turn off to retry recovery.'
                         if lease.phase == Phase.APPLYING else
                         'Restoration pending. Check System Events access and editor settings, or retry Off.')
            return LightModeStatus(enabled=True, until=lease.until, source=lease.source, error=error)
        now = self.clock()
        sun = self.sun(now)
        until = sun.sunset if sun.sunrise <= now < sun.sunset else None
        return LightModeStatus(enabled=False, until=until, source=sun.source, error=None)

    def change(self, command: str) -> LightModeStatus:
        with exclusive(self.path):
            lease = Lease.read(self.path)
            now = self.clock()
            if command == 'off':
                if lease:
                    self._restore(lease)
            elif lease:
                # Never refresh yesterday's lease into a new day, even after a long sleep.
                if lease.phase != Phase.ACTIVE or now >= lease.until:
                    self._restore(lease)
                else:
                    self._maintain(lease, now)
            elif command == 'on':
                self._enable(now)
            return self.status()

    def _maintain(self, lease, now):
        sun = self.sun(now)
        if lease.day != sun.day or not sun.sunrise <= now < sun.sunset:
            self._restore(lease)
        elif sun.sunset < lease.until:
            lease.until, lease.source = sun.sunset, sun.source
            write_private_json(self.path, asdict(lease))

    def _enable(self, now):
        sun = self.sun(now)
        if not sun.sunrise <= now < sun.sunset:
            raise ControlError('Light mode is available from sunrise until sunset.')
        previous = self.native()
        if previous == Appearance.AUTO:
            raise ControlError('Mac appearance is set to Auto. Choose Light or Dark first.')
        try:
            themes = editors.plan(self.home)
        except (ValueError, OSError):
            raise ControlError('Cannot safely edit Cursor or VS Code settings. Check their user settings.') from None
        lease = Lease(sun.day, sun.sunset, sun.source, previous == Appearance.DARK, themes)
        write_private_json(self.path, asdict(lease))
        try:
            if lease.dark:
                self.native(Appearance.LIGHT)
            for app, record in themes.items():
                editors.apply(self.home, app, record)
            lease.phase = Phase.ACTIVE
            write_private_json(self.path, asdict(lease))
        except Exception as error:
            self._restore(lease)
            if isinstance(error, AppearanceError):
                raise
            raise ControlError('Could not apply light mode. Changes rolled back; check editor settings.') from None

    def _restore(self, lease):
        lease.phase = Phase.RESTORING
        write_private_json(self.path, asdict(lease))
        # A locked editor must not keep the Mac (or the other editor) light.
        # Drop completed targets so a later retry never reclaims them.
        native_error = None
        if lease.dark:
            try:
                self.native(Appearance.DARK)
            except AppearanceError as error:
                native_error = error
            else:
                lease.dark = False
                write_private_json(self.path, asdict(lease))
        for app, record in list(lease.themes.items()):
            try:
                editors.restore(self.home, app, record)
            except (OSError, ValueError):
                continue
            del lease.themes[app]
            write_private_json(self.path, asdict(lease))
        if native_error:
            raise native_error
        if lease.themes:
            raise ControlError('Could not restore all editor themes. Check user settings; recovery will retry.')
        self.path.unlink()
