"""Quick control and login-session expiry loop; the CLI owns all recovery state."""
import logging
import threading

from light_mode_contract import LightModeStatus, Source, lease_path
from cli_runner import json_result
from panel_contracts import ApiError
from panel_paths import DEFAULT_PORT, HOME, PORT, PYTHON, ROOT
from wire_validation import field, object_fields

COMMAND = (str(PYTHON), '-B', str(ROOT / 'macbook/scripts/light_mode_control.py'))
ENV = {'PYTHONPATH': str(ROOT / 'shared/python')}
CHECK_SECONDS = 60
LOG = logging.getLogger(__name__)


class LightModeAdapter:
    def __init__(self, runner, port=PORT, home=HOME):
        self.runner = runner
        self.live = port == DEFAULT_PORT
        self.lease = lease_path(home)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._maintain, name='light-mode', daemon=True)

    def _call(self, command) -> LightModeStatus:
        # The CLI limits each Apple event to six seconds, including during rollback.
        result = self.runner.run((*COMMAND, command), timeout=45, env=ENV)
        if result.returncode == 4:
            raise ApiError(502, f'Allow {PYTHON.resolve()} to control System Events in '
                           'Privacy & Security → Automation, then retry.')
        if result.returncode == 1 and result.stderr.strip() and '\n' not in result.stderr.strip():
            raise ApiError(409, result.stderr.strip())
        value = json_result(result)
        object_fields(value, ('enabled', 'until', 'source', 'error'), status=502)
        enabled = field(value, 'enabled', bool)
        until = field(value, 'until', float, nullable=not enabled)
        error = field(value, 'error', str, nullable=True)
        try:
            source = Source(field(value, 'source', str))
        except ValueError:
            raise ApiError(502, 'Invalid light mode time source') from None
        return LightModeStatus(enabled=enabled, until=until, source=source, error=error)

    def read(self):
        return self._call('status')

    def save(self, body):
        object_fields(body, ('enabled',))
        enabled = field(body, 'enabled', bool, status=400)
        if not self.live:
            raise ApiError(403, 'Use the installed Mac Panel to change light mode.')
        return self._call('on' if enabled else 'off')

    def start(self):
        if self.live:
            self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join()

    def _maintain(self):
        last_error = None
        while not self.stop.is_set():
            try:
                if self.lease.exists():
                    self._call('tick')
            except Exception as error:
                # A permission denial can last for days. Log transitions, not each retry.
                failure = (type(error), str(error))
                if failure != last_error:
                    LOG.exception('Light mode check failed; will retry')
                last_error = failure
            else:
                last_error = None
            self.stop.wait(CHECK_SECONDS)
