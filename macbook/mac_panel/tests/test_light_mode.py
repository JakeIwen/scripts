"""Light mode shares the panel guard, but does not depend on a page staying open."""
import json
from pathlib import Path
import tempfile
import threading
import unittest

from cli_runner import CommandResult
from light_mode_adapter import COMMAND, ENV, LightModeAdapter
from panel_contracts import ApiError
from panel_paths import DEFAULT_PORT
from panel_routes import PanelRoutes
from panel_test_support import FakeRunner, auth, json_command, request, running_server


ACTIVE = dict(enabled=True, until=1797123000.0, source='city', error=None)


class LightModeTests(unittest.TestCase):
    def test_guard_and_fixed_argv(self):
        runner = FakeRunner([json_command(ACTIVE), json_command(ACTIVE)])
        routes = PanelRoutes(runner, history=object())
        self.addCleanup(routes.close)
        with running_server(routes) as server:
            path = '/api/light-mode'
            headers = auth(server, post=True)
            status, _, raw = request(server, path, headers=auth(server))
            self.assertEqual((status, json.loads(raw)), (200, ACTIVE))
            self.assertEqual(request(server, path, 'POST', '{}', auth(server))[0], 403)
            for body in ({}, {'enabled': 1}, {'enabled': True, 'until': 300}):
                self.assertEqual(request(server, path, 'POST', json.dumps(body), headers)[0], 400)
            self.assertEqual(request(server, path, 'POST', '{"enabled":true}', headers)[0], 200)
        self.assertEqual([argv for argv, _ in runner.calls], [(*COMMAND, 'status'), (*COMMAND, 'on')])
        self.assertEqual(runner.envs, [ENV, ENV])

    def test_rejects_malformed_cli_state_and_reports_denial(self):
        runner = FakeRunner([json_command({**ACTIVE, 'until': None}),
                             json_command({**ACTIVE, 'source': 'unknown'}), CommandResult(4)])
        control = LightModeAdapter(runner)
        for _ in range(2):
            with self.assertRaises(ApiError):
                control.read()
        with self.assertRaisesRegex(ApiError, 'Automation'):
            control.save({'enabled': False})
        self.assertEqual(runner.calls[-1][0], (*COMMAND, 'off'))

    def test_recovery_runs_at_startup_without_any_page(self):
        completed = threading.Event()

        def tick():
            completed.set()
            return json_command(ACTIVE)

        with tempfile.TemporaryDirectory() as home:
            runner = FakeRunner([tick])
            adapter = LightModeAdapter(runner, home=Path(home))
            adapter.lease.parent.mkdir(parents=True)
            adapter.lease.touch()
            adapter.start()
            try:
                self.assertTrue(completed.wait(3))
            finally:
                adapter.close()
            self.assertEqual([argv for argv, _ in runner.calls], [(*COMMAND, 'tick')])

    def test_dev_panel_cannot_apply_or_maintain_the_live_override(self):
        runner = FakeRunner()
        adapter = LightModeAdapter(runner, port=DEFAULT_PORT + 1)
        adapter.start()
        self.assertIsNone(adapter.thread.ident)
        with self.assertRaises(ApiError):
            adapter.save({'enabled': True})
        adapter.close()
        self.assertFalse(runner.calls)
