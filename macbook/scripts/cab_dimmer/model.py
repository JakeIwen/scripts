"""Pure display identity and plug-in decisions."""
from dataclasses import dataclass, replace
from enum import Enum
import re

MONITOR_NAME = "Q24h-10"
MONITOR_VENDOR = 12462
MONITOR_MODEL = 26280
# EDID AlphanumericSerialNumber of Jacob's own Q24h-10: only this unit dims the
# cab, not any monitor of the same model. Its numeric EDID serial is 0.
MONITOR_SERIAL = "U5HFC5NF"
MIRROR_NAME = "mirror"
WAKE_SETTLE_SECONDS = 5.0
_DISPLAY_NUMBER_SUFFIX = re.compile(r" \(\d+\)$")
DisplayKey = tuple[int, int, int]
EdidIdentity = tuple[int, int, str]  # vendor, model, alphanumeric serial


class DimOutcome(str, Enum):
    DIMMED = "dimmed"
    NOTHING_TO_DO = "nothing-to-do"
    DISABLED = "disabled"
    FAILED = "failed"


class RunTrigger(str, Enum):
    PLUG_IN = "plug-in"
    MANUAL = "manual"
    LIGHT_ON = "light-on"


@dataclass(frozen=True)
class CabLight:
    entity_id: str
    on: bool | None  # None: the dashboard reported an unknown state
    brightness: int | None


@dataclass(frozen=True)
class DimResult:
    outcome: DimOutcome
    changed: int
    detail: str


@dataclass(frozen=True)
class DisplayInfo:
    display_id: int
    name: str
    built_in: bool
    vendor: int
    model: int
    unit: int
    serial: int = 0
    edid_serial: str | None = ""  # None: unknown (see with_edid_serials)

    @property
    def key(self) -> DisplayKey:
        return (self.vendor, self.model, self.unit)

    @property
    def matches_target(self) -> bool:
        return (not self.built_in
                and (self.vendor, self.model) == (MONITOR_VENDOR, MONITOR_MODEL)
                and self.edid_serial == MONITOR_SERIAL)

    @property
    def label(self) -> str:
        return self.name if display_name_matches(self.name) else f"{MONITOR_NAME} ({self.name})"


def display_name_matches(name: str) -> bool:
    return _DISPLAY_NUMBER_SUFFIX.sub("", name) == MONITOR_NAME


def with_edid_serials(displays: list[DisplayInfo],
                      edids: list[EdidIdentity]) -> list[DisplayInfo]:
    """Give each external display the EDID serial of the one EDID with its model.

    IOKit's EDID records carry no CoreGraphics display id, so a serial is paired
    only when exactly one external display and one EDID share a vendor and model.
    Otherwise (no EDID yet, or identical-model monitors) the serial is None:
    unknown, which is not the same as a different unit.
    """
    def count(pairs, wanted):
        return sum(1 for pair in pairs if pair == wanted)

    external = [(d.vendor, d.model) for d in displays if not d.built_in]
    edid_models = [(vendor, model) for vendor, model, _serial in edids]
    paired = []
    for display in displays:
        wanted = (display.vendor, display.model)
        serial: str | None = ""
        if not display.built_in:
            serial = None
            if count(external, wanted) == 1 and count(edid_models, wanted) == 1:
                serial = next(s for v, m, s in edids if (v, m) == wanted)
        paired.append(replace(display, edid_serial=serial))
    return paired


def target_identity_unknown(displays: list[DisplayInfo]) -> bool:
    """True when a monitor of the target model is online but its unit is unknown.

    Such a reading must not move the plug-in baseline: treating the target as
    absent would make the next identified reading look like a plug-in.
    """
    return any(
        not d.built_in and (d.vendor, d.model) == (MONITOR_VENDOR, MONITOR_MODEL)
        and d.edid_serial is None
        for d in displays
    )


def matching_snapshot(displays: list[DisplayInfo]) -> frozenset[DisplayKey]:
    return frozenset(display.key for display in displays if display.matches_target)


def matching_monitor_names(displays: list[DisplayInfo]) -> list[str]:
    return sorted(display.label for display in displays if display.matches_target)


class PlugTracker:
    """Decide whether a settled matching-display snapshot is a plug-in event."""

    def __init__(self, initial_snapshot: frozenset[DisplayKey]):
        self._baseline = frozenset(initial_snapshot)
        self._deadline: float | None = None
        self._asleep = False

    @property
    def asleep(self) -> bool:
        return self._asleep

    def schedule(self, now: float, settle_seconds: float) -> None:
        if self._asleep:
            return
        candidate = now + settle_seconds
        self._deadline = candidate if self._deadline is None else max(self._deadline, candidate)

    def will_sleep(self) -> None:
        self._asleep = True
        self._deadline = None

    def did_wake(self, now: float, settle_seconds: float) -> None:
        self._asleep = False
        self.schedule(now, max(settle_seconds, WAKE_SETTLE_SECONDS))

    @property
    def pending(self) -> bool:
        """A display reconfiguration is waiting to settle and be checked."""
        return self._deadline is not None

    def due(self, now: float) -> bool:
        return not self._asleep and self._deadline is not None and now >= self._deadline

    def evaluate(self, snapshot: frozenset[DisplayKey], now: float, *, fallback: bool = False) -> bool:
        if self._asleep:
            return False
        if self._deadline is not None:
            if now < self._deadline:
                return False
            self._deadline = None
        elif not fallback:
            return False
        current = frozenset(snapshot)
        plugged_in = bool(current - self._baseline)
        self._baseline = current
        return plugged_in

    def abandon_pending_check(self) -> None:
        self._deadline = None



LIGHT_ON_ATTEMPTS = 3


class LightOnTracker:
    """Pick the cab lights that came on since the previous reading.

    The first reading (after the monitor connects, the agent starts or wakes,
    dimming is re-enabled or a plug-in dim) is only a baseline, so a light already
    on keeps whatever brightness Jacob gave it. A light counts as coming on when a
    reading shows it on after one that showed it off or unavailable. A light
    missing from a reading, or whose state is unknown (on is None), keeps its last
    known state: neither says anything about its power.

    A failed dim is retried on the next readings while the light stays on at the
    brightness it had when the dim failed, at most LIGHT_ON_ATTEMPTS attempts per
    time it comes on. Any other brightness means someone (or a write whose reply
    was lost) changed it, so the retry is dropped.
    """

    def __init__(self):
        self._on: dict[str, bool] | None = None
        self._retries: dict[str, tuple[int, int | None]] = {}  # failures, brightness seen

    def reset(self) -> None:
        self._on = None
        self._retries = {}

    def observe(self, lights: list[CabLight]) -> list[CabLight]:
        known = [light for light in lights if light.on is not None]
        if self._on is None:
            self._on = {light.entity_id: light.on for light in known}
            return []
        picked = []
        for light in known:
            was_on = self._on.get(light.entity_id)
            self._on[light.entity_id] = light.on
            if not light.on:
                self._retries.pop(light.entity_id, None)
            elif was_on is False:
                picked.append(light)
            elif light.entity_id in self._retries:
                failures, seen = self._retries[light.entity_id]
                if light.brightness == seen and failures < LIGHT_ON_ATTEMPTS:
                    picked.append(light)
                else:
                    del self._retries[light.entity_id]
        return picked

    def dim_failed(self, light: CabLight) -> None:
        failures = self._retries.get(light.entity_id, (0, None))[0] + 1
        self._retries[light.entity_id] = (failures, light.brightness)
