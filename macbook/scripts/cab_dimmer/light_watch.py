"""Dim cab lights that come on while the monitor is connected."""
from .model import LightOnTracker

LIGHT_POLL_SECONDS = 5.0
MAX_REMEMBERED_MESSAGES = 20


class LightOnWatcher:
    """Poll the cab lights while active and hand the ones that came on to a dimmer.

    `handle_light_on(brightness, lights)` dims them and returns the entity ids it failed to
    dim. Inactive ticks (monitor gone or unconfirmed, a display change pending,
    dimming disabled, Mac asleep) drop the baseline, so the first active reading
    never dims a light already on.
    """

    def __init__(self, *, read_cab_lights, handle_light_on, logger,
                 poll_seconds: float = LIGHT_POLL_SECONDS):
        self._read = read_cab_lights
        self._handle = handle_light_on
        self._logger = logger
        self._poll_seconds = poll_seconds
        self._tracker = LightOnTracker()
        self._next_poll: float | None = None
        self._logged: set[str] = set()

    def reset(self) -> None:
        self._tracker.reset()
        self._next_poll = None

    def tick(self, now: float, *, active: bool, brightness: int) -> None:
        """Never raises: the agent's loop must keep running."""
        if not active:
            self.reset()
            return
        if self._next_poll is not None and now < self._next_poll:
            return
        self._next_poll = now + self._poll_seconds
        try:
            lights = self._read()
        except Exception as error:
            # Keep the last states: a light that came on meanwhile is seen on recovery.
            self._log_once(f"cab light check skipped: {type(error).__name__}: {error}")
            return
        self._logged.clear()
        targets = [light for light in self._tracker.observe(lights) if light.brightness != brightness]
        if not targets:
            return
        try:
            failed = set(self._handle(brightness, targets))
        except Exception as error:
            # Some writes may have landed, so nothing is marked for a retry.
            self._log_once(f"cab light dimming stopped: {type(error).__name__}: {error}")
            return
        for light in targets:
            if light.entity_id in failed:
                self._tracker.dim_failed(light)

    def _log_once(self, message: str) -> None:
        """Log each distinct problem once until a reading succeeds."""
        if message in self._logged:
            return
        if len(self._logged) >= MAX_REMEMBERED_MESSAGES:
            self._logged.clear()
        self._logged.add(message)
        try:
            self._logger(message)
        except Exception:
            pass
