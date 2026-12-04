"""CoreGraphics callback and polling runtime for the display dimmer."""
import os
import time

import tool_settings

from .model import MONITOR_NAME, PlugTracker, target_identity_unknown

TOOL = "display-cab-dimmer"
FALLBACK_POLL_SECONDS = 20.0
INITIAL_RETRY_SECONDS = 5.0
RUN_LOOP_SECONDS = 1.0
BEGIN_CONFIGURATION_FLAG = 1


def _reload_settings(reloader, settings, ignored_error, logger):
    result = reloader.poll()
    if result.error is not None:
        if result.error != ignored_error:
            logger(f"settings ignored, keeping {settings}: {result.error}")
        return settings, result.error
    if result.changed:
        enabled = "on" if result.values["enabled"] else "off"
        logger(
            f"settings reloaded; enabled {enabled}; brightness {result.values['brightness']}%; "
            f"settle_seconds {result.values['settle_seconds']:g}"
        )
    return result.values, None


class UnreliableReading(RuntimeError):
    """A display reading that must not be compared with the baseline."""


def reliable_displays(online_displays):
    displays = online_displays()
    if target_identity_unknown(displays):
        raise UnreliableReading(f"{MONITOR_NAME} is online but its EDID serial is unknown")
    return displays


class SkipLog:
    """Log a repeated skip reason once, until a reading succeeds."""

    def __init__(self, logger):
        self._logger = logger
        self._last = None

    def skipped(self, message: str) -> None:
        if message != self._last:
            self._logger(message)
            self._last = message

    def recovered(self) -> None:
        self._last = None


def initial_displays(online_displays, logger, *, sleep=time.sleep,
                     retry_seconds=INITIAL_RETRY_SECONDS):
    """Retry in-process until a reliable baseline reading, so launchd never crash-loops."""
    skips = SkipLog(logger)
    while True:
        try:
            return reliable_displays(online_displays)
        except Exception as error:
            skips.skipped(f"baseline display check failed, retrying: {type(error).__name__}: {error}")
        sleep(retry_seconds)


def _observe_sleep(tracker, runtime, light_watch):
    """Pause plug-in checks across system sleep; return what to unregister."""
    from AppKit import NSWorkspace
    from Foundation import NSObject

    class WorkspaceObserver(NSObject):
        def sleep_(self, _notification):
            tracker.will_sleep()
            light_watch.reset()

        def wake_(self, _notification):
            tracker.did_wake(time.monotonic(), runtime["settle_seconds"])

    observer = WorkspaceObserver.alloc().init()
    notifications = NSWorkspace.sharedWorkspace().notificationCenter()
    notifications.addObserver_selector_name_object_(
        observer, "sleep:", "NSWorkspaceWillSleepNotification", None)
    notifications.addObserver_selector_name_object_(
        observer, "wake:", "NSWorkspaceDidWakeNotification", None)
    return observer, notifications


def watch(*, online_displays, matching_snapshot, matching_monitor_names,
          update_state, handle_plug_in, light_watch, logger):
    import Quartz

    reloader = tool_settings.Reloader(TOOL)
    settings = reloader.poll().values
    baseline_displays = initial_displays(online_displays, logger)
    initial_snapshot = matching_snapshot(baseline_displays)
    monitors = matching_monitor_names(baseline_displays)
    tracker = PlugTracker(initial_snapshot)
    connected = bool(initial_snapshot)
    runtime = {"settle_seconds": float(settings["settle_seconds"])}
    started_at = time.time()
    update_state({"agent": {"pid": os.getpid(), "started_at": started_at},
                  "monitors": monitors, "monitors_at": started_at})

    def reconfigured(_display, flags, _info):
        if int(flags) & BEGIN_CONFIGURATION_FLAG:
            return
        tracker.schedule(time.monotonic(), runtime["settle_seconds"])

    observer, notifications = _observe_sleep(tracker, runtime, light_watch)
    callback_error = Quartz.CGDisplayRegisterReconfigurationCallback(reconfigured, None)
    if callback_error != 0:
        notifications.removeObserver_(observer)
        raise RuntimeError(f"display callback registration failed with error {callback_error}")

    ignored_error = None
    skips = SkipLog(logger)
    next_poll = time.monotonic() + FALLBACK_POLL_SECONDS
    logger(f"watching for {MONITOR_NAME}; baseline has {len(initial_snapshot)} matching display(s)")
    try:
        while True:
            Quartz.CFRunLoopRunInMode(Quartz.kCFRunLoopDefaultMode, RUN_LOOP_SECONDS, True)
            settings, ignored_error = _reload_settings(reloader, settings, ignored_error, logger)
            runtime["settle_seconds"] = float(settings["settle_seconds"])
            now = time.monotonic()
            # Only a settled, reliable reading showing the monitor authorizes light writes.
            active = connected and not tracker.pending and not tracker.asleep
            light_watch.tick(now, active=active and bool(settings["enabled"]),
                             brightness=int(settings["brightness"]))
            fallback = now >= next_poll
            if not tracker.due(now) and not fallback:
                continue
            if fallback:
                next_poll = now + FALLBACK_POLL_SECONDS
            if tracker.asleep:
                continue
            try:
                displays = reliable_displays(online_displays)
                snapshot = matching_snapshot(displays)
                current_monitors = matching_monitor_names(displays)
            except Exception as error:
                # The baseline stays put; the next fallback poll compares again.
                tracker.abandon_pending_check()
                connected = False
                skips.skipped(f"display check skipped: {type(error).__name__}: {error}")
                continue
            skips.recovered()
            plugged_in = tracker.evaluate(snapshot, now, fallback=fallback)
            connected = bool(snapshot)
            if current_monitors != monitors:
                monitors = current_monitors
                update_state({"monitors": monitors, "monitors_at": time.time()})
            if plugged_in:
                handle_plug_in(settings)
                light_watch.reset()  # lights on now were just dimmed; take a fresh baseline
    finally:
        Quartz.CGDisplayRemoveReconfigurationCallback(reconfigured, None)
        notifications.removeObserver_(observer)
