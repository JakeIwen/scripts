"""Dimming cab lights through the dashboard, and light-on watching."""
import contextlib
import io
from pathlib import Path
import socket
import tempfile
import unittest

from cab_dimmer import model
from macbook.tests.cab_dimmer_support import (
    dimmer,
    DashboardServer,
    lights_payload,
    light,
    cab,
    closed_port_url,
)


class DimmingActionTests(unittest.TestCase):
    def run_action(self, server, brightness=40):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = dimmer.dim_cab_lights(
                brightness, dashboard_url=server.url, timeout=0.5
            )
        return result, output.getvalue()

    def test_only_on_cab_lights_are_posted(self):
        payload = lights_payload([
            light("light.wiz_front_driver"),
            light("light.wiz_front_passenger", state="off"),
        ])
        with DashboardServer(payload) as server:
            result, output = self.run_action(server)
        self.assertEqual(result.outcome, dimmer.DimOutcome.DIMMED)
        self.assertEqual(result.changed, 1)
        self.assertEqual(
            server.posts,
            ["entity=light.wiz_front_driver&brightness=40"],
        )
        self.assertIn("light.wiz_front_driver: brightness set to 40%", output)
        self.assertIn("cab dimming complete: changed 1 light(s) to 40%", output)

    def test_light_already_at_target_gets_no_post(self):
        payload = lights_payload([light("light.wiz_front_driver", brightness=40)])
        with DashboardServer(payload) as server:
            result, output = self.run_action(server)
        self.assertEqual(result.outcome, dimmer.DimOutcome.NOTHING_TO_DO)
        self.assertEqual(result.changed, 0)
        self.assertEqual(server.posts, [])
        self.assertIn("cab dimming complete: changed 0 light(s) to 40%", output)

    def test_unavailable_cab_light_is_skipped(self):
        payload = lights_payload([
            light("light.wiz_front_driver", state="unavailable", brightness=None, available=False)
        ])
        with DashboardServer(payload) as server:
            result, _output = self.run_action(server)
        self.assertEqual(result.outcome, dimmer.DimOutcome.NOTHING_TO_DO)
        self.assertEqual(server.posts, [])

    def test_get_502_is_logged_without_raising_or_posting(self):
        with DashboardServer({"ok": False, "error": "Home Assistant unavailable"}, 502) as server:
            result, output = self.run_action(server)
        self.assertEqual(result.outcome, dimmer.DimOutcome.FAILED)
        self.assertEqual(result.changed, 0)
        self.assertEqual(server.posts, [])
        self.assertEqual(output.count("cab dimming skipped:"), 1)

    def test_connection_refused_is_logged_without_raising(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = dimmer.dim_cab_lights(
                40, dashboard_url=f"http://127.0.0.1:{port}", timeout=0.2
            )
        self.assertEqual(result.outcome, dimmer.DimOutcome.FAILED)
        self.assertEqual(output.getvalue().count("cab dimming skipped:"), 1)


class LightOnTrackerTests(unittest.TestCase):
    def setUp(self):
        self.tracker = model.LightOnTracker()

    def ids(self, lights):
        return [light.entity_id for light in lights]

    def test_first_reading_is_only_a_baseline(self):
        self.assertEqual(self.tracker.observe([cab("a"), cab("b", on=False)]), [])
        self.assertEqual(self.tracker.observe([cab("a"), cab("b", on=False)]), [])

    def test_off_or_unavailable_then_on_fires_once(self):
        self.tracker.observe([cab("a", on=False)])
        self.assertEqual(self.ids(self.tracker.observe([cab("a")])), ["a"])
        self.assertEqual(self.tracker.observe([cab("a")]), [])

    def test_missing_light_keeps_its_last_state(self):
        self.tracker.observe([cab("a", on=False), cab("b")])
        self.tracker.observe([cab("b")])
        self.assertEqual(self.ids(self.tracker.observe([cab("a"), cab("b")])), ["a"])

    def test_light_new_since_baseline_does_not_fire(self):
        self.tracker.observe([cab("a")])
        self.assertEqual(self.tracker.observe([cab("a"), cab("new")]), [])

    def test_failed_dim_is_retried_up_to_the_attempt_limit(self):
        self.tracker.observe([cab("a", on=False)])
        fired = 0
        for _ in range(model.LIGHT_ON_ATTEMPTS + 2):
            if self.tracker.observe([cab("a")]):
                fired += 1
                self.tracker.dim_failed(cab("a"))
        self.assertEqual(fired, model.LIGHT_ON_ATTEMPTS)

    def test_turning_off_restarts_the_attempt_count(self):
        self.tracker.observe([cab("a", on=False)])
        for _ in range(model.LIGHT_ON_ATTEMPTS):
            self.tracker.observe([cab("a")])
            self.tracker.dim_failed(cab("a"))
        self.tracker.observe([cab("a", on=False)])
        self.assertEqual(self.ids(self.tracker.observe([cab("a")])), ["a"])

    def test_unknown_state_is_not_a_power_change(self):
        self.tracker.observe([cab("a", brightness=80)])
        self.assertEqual(self.tracker.observe([cab("a", on=None, brightness=None)]), [])
        self.assertEqual(self.tracker.observe([cab("a", brightness=80)]), [])

    def test_retry_is_dropped_when_the_brightness_changes(self):
        self.tracker.observe([cab("a", on=False)])
        self.tracker.dim_failed(self.tracker.observe([cab("a")])[0])
        self.assertEqual(self.tracker.observe([cab("a", brightness=75)]), [])
        self.assertEqual(self.tracker.observe([cab("a", brightness=100)]), [])


class LightOnWatcherTests(unittest.TestCase):
    def setUp(self):
        self.readings = []
        self.handled = []
        self.failures = []
        self.logs = []
        self.watcher = dimmer.LightOnWatcher(
            read_cab_lights=self.read, handle_light_on=self.handle,
            logger=self.logs.append, poll_seconds=5.0)

    def read(self):
        reading = self.readings.pop(0)
        if isinstance(reading, Exception):
            raise reading
        return reading

    def handle(self, brightness, lights):
        self.handled.append((brightness, [light.entity_id for light in lights]))
        return list(self.failures)

    def tick(self, now, active=True):
        self.watcher.tick(now, active=active, brightness=40)

    def test_light_turned_on_while_active_is_dimmed(self):
        self.readings = [[cab("a", on=False)], [cab("a")]]
        self.tick(0)
        self.tick(5)
        self.assertEqual(self.handled, [(40, ["a"])])

    def test_polls_wait_for_the_interval(self):
        self.readings = [[cab("a", on=False)], [cab("a")]]
        self.tick(0)
        self.tick(4.9)
        self.assertEqual(len(self.readings), 1)
        self.tick(5)
        self.assertEqual(self.readings, [])

    def test_inactive_ticks_drop_the_baseline_and_do_not_read(self):
        self.readings = [[cab("a", on=False)], [cab("a")]]
        self.tick(0)
        self.tick(1, active=False)
        self.tick(2)  # a fresh baseline: the light already on is left alone
        self.assertEqual(self.handled, [])
        self.assertEqual(self.readings, [])

    def test_light_already_at_target_is_not_handled(self):
        self.readings = [[cab("a", on=False)], [cab("a", brightness=40)]]
        self.tick(0)
        self.tick(5)
        self.assertEqual(self.handled, [])

    def test_read_failure_is_logged_once_and_keeps_the_last_states(self):
        error = dimmer.DashboardError("502")
        self.readings = [[cab("a", on=False)], error, error, [cab("a")]]
        for now in (0, 5, 10, 15):
            self.tick(now)
        self.assertEqual(len(self.logs), 1)
        self.assertIn("cab light check skipped", self.logs[0])
        self.assertEqual(self.handled, [(40, ["a"])])

    def test_failed_dim_is_retried_on_the_next_reading(self):
        self.failures = ["a"]
        self.readings = [[cab("a", on=False)], [cab("a")], [cab("a")]]
        for now in (0, 5, 10):
            self.tick(now)
        self.assertEqual(self.handled, [(40, ["a"]), (40, ["a"])])

    def test_handler_error_is_contained_and_not_retried(self):
        def explode(_brightness, _lights):
            raise OSError("log write failed")
        self.watcher._handle = explode
        self.readings = [[cab("a", on=False)], [cab("a")], [cab("a")]]
        for now in (0, 5, 10):
            self.tick(now)
        self.assertEqual(len(self.logs), 1)
        self.assertIn("cab light dimming stopped: OSError", self.logs[0])

    def test_each_distinct_read_error_is_logged_once(self):
        timeout, refused = TimeoutError("slow"), ConnectionRefusedError("down")
        self.readings = [timeout, refused, timeout, refused]
        for now in (0, 5, 10, 15):
            self.tick(now)
        self.assertEqual(len(self.logs), 2)

    def test_failing_logger_does_not_escape(self):
        def broken_logger(_message):
            raise OSError("disk full")
        self.watcher._logger = broken_logger
        self.readings = [dimmer.DashboardError("502")]
        self.tick(0)


class LightOnDashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state_dir = Path(self.temp.name)

    def test_read_cab_lights_normalizes_the_cab_group(self):
        payload = lights_payload([
            light("light.wiz_front_driver"),
            light("light.wiz_front_passenger", state="unavailable", brightness=None, available=False),
            light("light.missing", state="unknown", brightness=None, available=False),
            {"label": "no entity", "state": "on"},
        ])
        with DashboardServer(payload) as server:
            lights = dimmer.read_cab_lights(dashboard_url=server.url, timeout=0.5)
        self.assertEqual(lights, [cab("light.wiz_front_driver"),
                                  cab("light.wiz_front_passenger", on=False, brightness=None),
                                  cab("light.missing", on=None, brightness=None)])

    def test_handle_light_on_dims_and_records_the_run(self):
        with DashboardServer(lights_payload([])) as server, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            failed = dimmer.handle_light_on(
                40, [cab("light.wiz_front_driver")], dashboard_url=server.url,
                timeout=0.5, state_dir=self.state_dir, now=1760000000.0)
        self.assertEqual(failed, [])
        self.assertEqual(server.posts, ["entity=light.wiz_front_driver&brightness=40"])
        self.assertIn("light.wiz_front_driver: came on; brightness set to 40%", output.getvalue())
        state = dimmer.read_state(self.state_dir)
        self.assertEqual(state["last_run"]["trigger"], "light-on")
        self.assertEqual(state["last_run"]["outcome"], "dimmed")
        self.assertNotIn("last_plug_in", state)
        record = dimmer.automation_status(
            {"enabled": True, "brightness": 40, "settle_seconds": 3}, state_dir=self.state_dir)
        last_run = next(f for f in record["fields"] if f["label"] == "Last run")
        self.assertEqual(last_run["value"], "Dimmed 1 light (light-on)")

    def test_light_that_went_off_before_its_turn_is_left_alone(self):
        payload = lights_payload([light("light.wiz_front_driver"),
                                  light("light.wiz_front_passenger", state="off")])
        with DashboardServer(payload) as server, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            failed = dimmer.handle_light_on(
                40, [cab("light.wiz_front_driver"), cab("light.wiz_front_passenger")],
                dashboard_url=server.url, timeout=0.5, state_dir=self.state_dir)
        self.assertEqual(failed, [])
        self.assertEqual(server.posts, ["entity=light.wiz_front_driver&brightness=40"])
        self.assertIn("light.wiz_front_passenger: went off before it was dimmed", output.getvalue())
        self.assertEqual(dimmer.read_state(self.state_dir)["last_run"]["changed"], 1)

    def test_handle_light_on_returns_failures_and_records_them(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            failed = dimmer.handle_light_on(
                40, [cab("light.wiz_front_driver")], dashboard_url=closed_port_url(),
                timeout=0.2, state_dir=self.state_dir, now=1760000000.0)
        self.assertEqual(failed, ["light.wiz_front_driver"])
        self.assertIn("came on; dimming failed", output.getvalue())
        self.assertEqual(dimmer.read_state(self.state_dir)["last_run"]["outcome"], "failed")


if __name__ == "__main__":
    unittest.main()
