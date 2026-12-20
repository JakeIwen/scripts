"""Display plug-in tracking, state, status, and cab-light writes."""
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

import tool_automation
from cab_dimmer import model, runtime

SOURCE = Path(__file__).resolve().parents[1] / "scripts/display_cab_dimmer.py"
SPEC = importlib.util.spec_from_file_location("display_cab_dimmer", SOURCE)
dimmer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = dimmer  # dataclasses resolve annotations through sys.modules
SPEC.loader.exec_module(dimmer)

SERIAL = dimmer.MONITOR_SERIAL
TARGET_ONE = dimmer.DisplayInfo(2, "Q24h-10 (1)", False, 12462, 26280, 1, edid_serial=SERIAL)
TARGET_TWO = dimmer.DisplayInfo(3, "Q24h-10 (2)", False, 12462, 26280, 2, edid_serial=SERIAL)
BUILT_IN = dimmer.DisplayInfo(1, "Built-in Retina Display", True, 1552, 41055, 1)
TV = dimmer.DisplayInfo(4, "SAMSUNG", False, 19501, 1, 1)


class PlugTrackerTests(unittest.TestCase):
    def setUp(self):
        self.empty = dimmer.matching_snapshot([BUILT_IN])
        self.one = dimmer.matching_snapshot([BUILT_IN, TARGET_ONE])
        self.two = dimmer.matching_snapshot([BUILT_IN, TARGET_ONE, TARGET_TWO])

    def test_starting_snapshot_is_only_a_baseline(self):
        tracker = dimmer.PlugTracker(self.one)
        self.assertFalse(tracker.evaluate(self.one, 0, fallback=True))

    def test_a_display_appearing_fires_once(self):
        tracker = dimmer.PlugTracker(self.empty)
        tracker.schedule(0, 3)
        self.assertFalse(tracker.evaluate(self.one, 2.9))
        self.assertTrue(tracker.evaluate(self.one, 3))
        self.assertFalse(tracker.evaluate(self.one, 23, fallback=True))

    def test_two_displays_appearing_within_one_window_fire_once(self):
        tracker = dimmer.PlugTracker(self.empty)
        tracker.schedule(0, 3)
        tracker.schedule(1, 3)
        self.assertFalse(tracker.evaluate(self.two, 3))
        self.assertTrue(tracker.evaluate(self.two, 4))
        self.assertFalse(tracker.evaluate(self.two, 24, fallback=True))

    def test_removal_then_readd_fires_again(self):
        tracker = dimmer.PlugTracker(self.one)
        tracker.schedule(0, 1)
        self.assertFalse(tracker.evaluate(self.empty, 1))
        tracker.schedule(2, 1)
        self.assertTrue(tracker.evaluate(self.one, 3))

    def test_repeated_callbacks_push_the_deadline(self):
        tracker = dimmer.PlugTracker(self.empty)
        tracker.schedule(0, 3)
        tracker.schedule(2.5, 3)
        self.assertFalse(tracker.evaluate(self.one, 3))
        self.assertFalse(tracker.evaluate(self.one, 5.4))
        self.assertTrue(tracker.evaluate(self.one, 5.5))

    def test_sleep_then_wake_with_same_set_does_not_fire(self):
        tracker = dimmer.PlugTracker(self.one)
        tracker.will_sleep()
        self.assertFalse(tracker.evaluate(self.empty, 100, fallback=True))
        tracker.did_wake(100, 3)
        self.assertFalse(tracker.evaluate(self.one, 104.9))
        self.assertFalse(tracker.evaluate(self.one, 105))

    def test_sleep_then_wake_with_extra_display_fires(self):
        tracker = dimmer.PlugTracker(self.one)
        tracker.will_sleep()
        tracker.did_wake(100, 3)
        self.assertTrue(tracker.evaluate(self.two, 105))

    def test_nonmatching_external_display_never_fires(self):
        tracker = dimmer.PlugTracker(self.empty)
        tracker.schedule(0, 1)
        snapshot = dimmer.matching_snapshot([BUILT_IN, TV])
        self.assertFalse(tracker.evaluate(snapshot, 1))


class DisplayMatchingTests(unittest.TestCase):
    def test_monitors_match_by_edid_identity_not_screen_name(self):
        renamed = dimmer.DisplayInfo(5, "Some other name", False, 12462, 26280, 3, edid_serial=SERIAL)
        lookalike = dimmer.DisplayInfo(6, "Q24h-10", False, 19501, 1, 4, edid_serial=SERIAL)
        self.assertEqual(dimmer.matching_snapshot([renamed, lookalike]), frozenset({renamed.key}))

    def test_only_the_pinned_unit_matches(self):
        other_unit = dimmer.DisplayInfo(5, "Q24h-10", False, 12462, 26280, 3, edid_serial="V1ABCDEF")
        unpaired = dimmer.DisplayInfo(6, "Q24h-10", False, 12462, 26280, 4)
        self.assertEqual(dimmer.matching_snapshot([other_unit, unpaired]), frozenset())

    def test_edid_serial_pairs_with_the_one_display_of_its_model(self):
        bare = dimmer.DisplayInfo(3, "Q24h-10", False, 12462, 26280, 2)
        builtin = dimmer.DisplayInfo(1, "Built-in Retina Display", True, 1552, 41055, 0)
        paired = dimmer.with_edid_serials(
            [builtin, bare, TV], [(1552, 41055, ""), (12462, 26280, SERIAL)])
        self.assertEqual([d.edid_serial for d in paired], ["", SERIAL, None])
        self.assertEqual(dimmer.matching_snapshot(paired), frozenset({bare.key}))

    def test_identical_models_with_different_serials_stay_unpaired(self):
        first = dimmer.DisplayInfo(3, "Q24h-10 (1)", False, 12462, 26280, 2)
        second = dimmer.DisplayInfo(4, "Q24h-10 (2)", False, 12462, 26280, 3)
        paired = dimmer.with_edid_serials(
            [first, second], [(12462, 26280, SERIAL), (12462, 26280, "V1ABCDEF")])
        self.assertEqual([d.edid_serial for d in paired], [None, None])
        self.assertTrue(dimmer.target_identity_unknown(paired))

    def test_builtin_display_never_enters_snapshot(self):
        builtin_with_target_ids = dimmer.DisplayInfo(5, "Q24h-10", True, 12462, 26280, 3, edid_serial=SERIAL)
        self.assertEqual(dimmer.matching_snapshot([builtin_with_target_ids]), frozenset())

    def test_turning_mirroring_off_is_not_a_plug_in(self):
        # A mirrored monitor has no NSScreen name; when mirroring stops it gains one.
        edids = [(12462, 26280, SERIAL)]
        mirrored = dimmer.with_edid_serials(
            [BUILT_IN, dimmer.DisplayInfo(2, dimmer.MIRROR_NAME, False, 12462, 26280, 1)], edids)
        extended = dimmer.with_edid_serials(
            [BUILT_IN, dimmer.DisplayInfo(2, "Q24h-10", False, 12462, 26280, 1)], edids)
        tracker = dimmer.PlugTracker(dimmer.matching_snapshot(mirrored))
        self.assertTrue(dimmer.matching_snapshot(mirrored))
        tracker.schedule(0, 3)
        self.assertFalse(tracker.evaluate(dimmer.matching_snapshot(extended), 3))

    def test_mirror_is_labelled_with_the_monitor_name(self):
        mirrored = dimmer.DisplayInfo(2, dimmer.MIRROR_NAME, False, 12462, 26280, 1, edid_serial=SERIAL)
        self.assertEqual(dimmer.matching_monitor_names([TARGET_TWO, mirrored]), ["Q24h-10 (2)", "Q24h-10 (mirror)"])

    def test_matching_monitor_names_are_sorted(self):
        self.assertEqual(
            dimmer.matching_monitor_names([TARGET_TWO, BUILT_IN, TARGET_ONE]),
            ["Q24h-10 (1)", "Q24h-10 (2)"],
        )


class UnknownIdentityTests(unittest.TestCase):
    """A target-model monitor whose EDID is unreadable never moves the baseline."""

    BARE = dimmer.DisplayInfo(3, "Q24h-10", False, 12462, 26280, 2)

    def reading(self, edids):
        return dimmer.with_edid_serials([BUILT_IN, self.BARE], edids)

    def test_missing_edid_reading_is_unreliable_not_absent(self):
        unknown = self.reading([])
        self.assertTrue(dimmer.target_identity_unknown(unknown))
        with self.assertRaises(runtime.UnreliableReading):
            runtime.reliable_displays(lambda: unknown)
        self.assertFalse(dimmer.target_identity_unknown(self.reading([(12462, 26280, "OTHER")])))
        self.assertFalse(dimmer.target_identity_unknown([BUILT_IN, TV]))

    def test_known_then_unknown_then_known_does_not_fire(self):
        known = self.reading([(12462, 26280, SERIAL)])
        tracker = dimmer.PlugTracker(dimmer.matching_snapshot(runtime.reliable_displays(lambda: known)))
        tracker.schedule(0, 1)
        with self.assertRaises(runtime.UnreliableReading):  # the watch loop abandons this check
            runtime.reliable_displays(lambda: self.reading([]))
        tracker.abandon_pending_check()
        self.assertFalse(tracker.evaluate(dimmer.matching_snapshot(known), 20, fallback=True))

    def test_initial_reading_retries_until_reliable_and_logs_each_reason_once(self):
        known = self.reading([(12462, 26280, SERIAL)])
        readings = iter([OSError("ioreg timed out"), OSError("ioreg timed out"),
                         self.reading([]), known])

        def online():
            item = next(readings)
            if isinstance(item, Exception):
                raise item
            return item

        logged, slept = [], []
        result = runtime.initial_displays(online, logged.append, sleep=slept.append,
                                          retry_seconds=2)
        self.assertEqual(result, known)
        self.assertEqual(slept, [2, 2, 2])
        self.assertEqual(len(logged), 2)
        self.assertIn("OSError: ioreg timed out", logged[0])
        self.assertIn("UnreliableReading", logged[1])


class _DashboardHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/api/lights":
            self.send_error(404)
            return
        self.server.gets += 1
        self._write_json(self.server.get_status, self.server.get_payload)

    def do_POST(self):
        if self.path != "/api/lights/brightness":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        self.server.posts.append(self.rfile.read(length).decode("ascii"))
        self._write_json(200, {
            "ok": True,
            "message": "Brightness set to 40%",
            "lighting": {},
        })

    def _write_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format, *_args):
        pass


class DashboardServer:
    def __init__(self, payload, status=200):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _DashboardHandler)
        self.server.get_payload = payload
        self.server.get_status = status
        self.server.gets = 0
        self.server.posts = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    @property
    def gets(self):
        return self.server.gets

    @property
    def posts(self):
        return self.server.posts

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


def lights_payload(lights):
    return {
        "ok": True,
        "lighting": {
            "state": "on",
            "on_count": 1,
            "available_count": len(lights),
            "total_count": len(lights),
            "groups": [
                {
                    "id": "galley",
                    "label": "Galley",
                    "state": "on",
                    "lights": [{
                        "entity_id": "light.not_cab",
                        "label": "Not cab",
                        "state": "on",
                        "available": True,
                        "brightness": 100,
                    }],
                },
                {
                    "id": "cab",
                    "label": "Cab",
                    "state": "on",
                    "lights": lights,
                    "power_switch": None,
                },
            ],
        },
    }


def light(entity, state="on", brightness=100, available=True):
    return {
        "entity_id": entity,
        "label": entity,
        "state": state,
        "available": available,
        "brightness": brightness,
    }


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


class ToolEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.declarations = self.root / "settings"
        self.config = self.root / "config"
        self.state_dir = self.root / "state"
        self.declarations.mkdir()
        declaration = {
            "tool": "display-cab-dimmer",
            "title": "Dim cab lights when the monitor is plugged in",
            "description": "Test declaration.",
            "settings": [
                {
                    "name": "enabled",
                    "label": "Enabled",
                    "type": "boolean",
                    "default": True,
                    "description": "Enable automatic dimming.",
                },
                {
                    "name": "brightness",
                    "label": "Cab brightness",
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 40,
                    "unit": "%",
                    "description": "Target brightness.",
                },
                {
                    "name": "settle_seconds",
                    "label": "Settle time",
                    "type": "number",
                    "minimum": 0.5,
                    "maximum": 30,
                    "step": 0.5,
                    "default": 3,
                    "unit": "s",
                    "description": "Display settle time.",
                },
            ],
        }
        (self.declarations / "display-cab-dimmer.json").write_text(
            json.dumps(declaration), encoding="utf-8"
        )
        self.environment = mock.patch.dict(os.environ, {
            "JACOBR_SETTINGS_DIR": str(self.declarations),
            "JACOBR_CONFIG_DIR": str(self.config),
            dimmer.STATE_DIR_ENV: str(self.state_dir),
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def save_enabled(self, enabled):
        self.config.mkdir(exist_ok=True)
        (self.config / "display-cab-dimmer.json").write_text(
            json.dumps({"enabled": enabled}), encoding="utf-8"
        )

    def write_running_state(self, *, monitors=None, last_run=None):
        changes = {
            "agent": {"pid": 12345, "started_at": 1000.0},
            "monitors": list(monitors or []),
            "monitors_at": 1001.0,
        }
        if last_run is not None:
            changes["last_run"] = last_run
        self.assertTrue(dimmer.update_state(changes))

    def validated_status(self):
        status_record = dimmer.automation_status()
        self.assertEqual(tool_automation.validate_status(status_record), status_record)
        return status_record

    def test_plug_in_enabled_dims_and_records_run(self):
        payload = lights_payload([light("light.wiz_front_driver")])
        settings = {"enabled": True, "brightness": 40, "settle_seconds": 3}
        with DashboardServer(payload) as server:
            result = dimmer.handle_plug_in(
                settings, dashboard_url=server.url, timeout=0.5, now=1760000000.0
            )
        self.assertEqual(result.outcome, dimmer.DimOutcome.DIMMED)
        self.assertEqual(server.posts, ["entity=light.wiz_front_driver&brightness=40"])
        state = dimmer.read_state()
        self.assertEqual(state["last_plug_in"], 1760000000.0)
        self.assertEqual(state["last_run"], {
            "trigger": "plug-in",
            "at": 1760000000.0,
            "outcome": "dimmed",
            "changed": 1,
            "detail": "changed 1 light(s) to 40%",
        })

    def test_plug_in_disabled_touches_no_lights_and_records_skip(self):
        payload = lights_payload([light("light.wiz_front_driver")])
        settings = {"enabled": False, "brightness": 40, "settle_seconds": 3}
        with DashboardServer(payload) as server:
            result = dimmer.handle_plug_in(
                settings, dashboard_url=server.url, timeout=0.5, now=1760000001.0
            )
        self.assertEqual(result.outcome, dimmer.DimOutcome.DISABLED)
        self.assertEqual(server.gets, 0)
        self.assertEqual(server.posts, [])
        state = dimmer.read_state()
        self.assertEqual(state["last_plug_in"], 1760000001.0)
        self.assertEqual(state["last_run"]["outcome"], "disabled")
        self.assertEqual(state["last_run"]["trigger"], "plug-in")

    def test_dim_now_failure_returns_one_and_records_failed_manual_run(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        with mock.patch.dict(
            os.environ, {dimmer.DASHBOARD_URL_ENV: f"http://127.0.0.1:{port}"}
        ), mock.patch.object(dimmer, "HTTP_TIMEOUT_SECONDS", 0.1):
            result = dimmer.main(["--dim-now"])
        self.assertEqual(result, 1)
        last_run = dimmer.read_state()["last_run"]
        self.assertEqual(last_run["trigger"], "manual")
        self.assertEqual(last_run["outcome"], "failed")
        self.assertIn("URLError", last_run["detail"])

    def test_dim_now_uses_settings_and_returns_zero(self):
        payload = lights_payload([light("light.wiz_front_driver")])
        with DashboardServer(payload) as server, mock.patch.dict(
            os.environ, {dimmer.DASHBOARD_URL_ENV: server.url}
        ):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = dimmer.main(["--dim-now"])
        self.assertEqual(result, 0)
        self.assertEqual(server.posts, ["entity=light.wiz_front_driver&brightness=40"])
        self.assertIn("cab dimming complete: changed 1 light(s) to 40%", output.getvalue())
        self.assertEqual(dimmer.read_state()["last_run"]["trigger"], "manual")

    def test_state_update_recovers_from_corrupt_file_and_sets_private_modes(self):
        self.state_dir.mkdir(mode=0o755)
        (self.state_dir / "state.json").write_text("not json", encoding="utf-8")
        self.assertTrue(dimmer.update_state({"last_plug_in": 123.0}))
        self.assertEqual(dimmer.read_state()["last_plug_in"], 123.0)
        self.assertEqual(stat.S_IMODE(self.state_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.state_dir / "state.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.state_dir / "state.lock").stat().st_mode), 0o600)

    def test_status_without_state_is_unknown(self):
        status_record = self.validated_status()
        self.assertEqual(status_record["level"], "unknown")
        self.assertEqual(status_record["summary"], "No activity recorded yet")

    def test_status_dead_agent_is_warn(self):
        self.write_running_state(monitors=["Q24h-10 (1)"])
        with mock.patch.object(os, "kill", side_effect=ProcessLookupError):
            status_record = self.validated_status()
        self.assertEqual(status_record["level"], "warn")
        self.assertEqual(status_record["summary"], "Agent is not running")
        self.assertEqual(status_record["fields"][-1]["value"], "Not running")

    def test_status_disabled_is_idle(self):
        self.save_enabled(False)
        self.write_running_state(monitors=["Q24h-10 (1)"])
        with mock.patch.object(os, "kill", return_value=None):
            status_record = self.validated_status()
        self.assertEqual(status_record["level"], "idle")
        self.assertEqual(
            status_record["summary"],
            "Disabled; plug-ins are recorded but the lights are left alone",
        )

    def test_status_running_is_ok_with_ordered_fields(self):
        self.write_running_state(monitors=["Q24h-10 (1)", "Q24h-10 (2)"])
        with mock.patch.object(os, "kill", return_value=None):
            status_record = self.validated_status()
        self.assertEqual(status_record["level"], "ok")
        self.assertEqual(status_record["summary"], "Watching 2 monitors")
        self.assertEqual(
            [field["label"] for field in status_record["fields"]],
            ["Enabled", "Brightness", "Monitors", "Last plug-in", "Last run", "Agent"],
        )
        self.assertEqual(status_record["fields"][2]["value"], "Q24h-10 (1), Q24h-10 (2)")

    def test_failed_last_run_warns_only_its_field(self):
        self.write_running_state(
            monitors=["Q24h-10 (1)"],
            last_run={
                "trigger": "manual",
                "at": 1760000000.0,
                "outcome": "failed",
                "changed": 0,
                "detail": "URLError: offline",
            },
        )
        with mock.patch.object(os, "kill", return_value=None):
            status_record = self.validated_status()
        self.assertEqual(status_record["level"], "ok")
        last_run = status_record["fields"][4]
        self.assertEqual(last_run["value"], "Failed: URLError: offline (manual)")
        self.assertEqual(last_run["level"], "warn")
        self.assertEqual(last_run["time"], 1760000000.0)

    def test_status_json_cli_prints_a_valid_record(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = dimmer.main(["--status", "--json"])
        self.assertEqual(result, 0)
        tool_automation.validate_status(json.loads(output.getvalue()))

    def test_list_prints_display_details_and_returns_zero(self):
        output = io.StringIO()
        with mock.patch.object(dimmer, "online_displays", return_value=[BUILT_IN, TARGET_TWO]):
            with contextlib.redirect_stdout(output):
                result = dimmer.main(["--list"])
        self.assertEqual(result, 0)
        rendered = output.getvalue()
        self.assertIn("id=1 name='Built-in Retina Display' built-in", rendered)
        self.assertIn("id=3 name='Q24h-10 (2)' external", rendered)
        self.assertIn("vendor=12462 model=26280 unit=2 edid_serial=U5HFC5NF matches=yes", rendered)


def cab(entity, on=True, brightness=100):
    return dimmer.CabLight(entity, on, brightness)


def closed_port_url():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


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


class PlugTrackerPendingTests(unittest.TestCase):
    def test_pending_lasts_from_a_callback_until_the_settled_check(self):
        tracker = dimmer.PlugTracker(frozenset())
        self.assertFalse(tracker.pending)
        tracker.schedule(0.0, 3.0)
        self.assertTrue(tracker.pending)
        tracker.evaluate(frozenset(), 3.0)
        self.assertFalse(tracker.pending)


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


class AutomationDeclarationTests(unittest.TestCase):
    def test_real_declaration_loads_and_references_existing_script(self):
        declaration = tool_automation.load_declaration("display-cab-dimmer")
        self.assertEqual(declaration.tool, "display-cab-dimmer")
        self.assertEqual(declaration.action("dim-now").confirm, True)
        self.assertEqual(Path(declaration.status.argv[4]), SOURCE)
        self.assertTrue(Path(declaration.status.argv[4]).is_file())
        self.assertTrue(Path(declaration.action("dim-now").command.argv[4]).is_file())


if __name__ == "__main__":
    unittest.main()
