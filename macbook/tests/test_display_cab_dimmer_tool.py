"""The cab dimmer as a tool: settings, state, status and declaration."""
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import stat
import tempfile
import unittest
from unittest import mock

import tool_automation
from macbook.tests.cab_dimmer_support import (
    dimmer,
    SOURCE,
    TARGET_TWO,
    BUILT_IN,
    DashboardServer,
    lights_payload,
    light,
)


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
