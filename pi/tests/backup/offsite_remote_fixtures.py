"""Remote CLI fixture: real subprocess boundary, synthetic admission evidence only."""
import base64
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import offsite_remote
import offsite_smb

from offsite_remote import remote_commands
from pi.tests.backup.offsite_fixtures import BOOTSTRAP, FAKE_SHEBANG, OffsiteFixture, command_double

SECRET = 'fixture-transport-secret-' + 'x' * 40
# A DSM password with characters JSON (\\ and ") and Go's encoder (<, >, &) escape.
SMB_PASSWORD = 'dsm-Pw<&>"\\' + 'q' * 12
SMB_TRANSPORT = {'schema': 1, 'kind': 'smb', 'address': '100.64.0.10', 'port': 445, 'share': 'Jake_Share',
                 'path': 'vanpi-restic', 'user': 'jake', 'password': SMB_PASSWORD}
GUARD_COMMAND = '''
import json,os,sys
from pathlib import Path
name=Path(sys.argv[0]).name
root=Path(os.environ['OFFSITE_FIXTURE']).parent
if name == 'metered':
    if sys.argv[1:] != ['admit','pi.offsite_backup']:
        raise SystemExit(2)
    # The real admit CLI reads evidence to EOF; exiting first races the parent's pipe write.
    json.load(sys.stdin)
if (root / (name + '.exit')).exists():
    print((root / (name + '.exit')).read_text())
    raise SystemExit(47)
if (root / (name + '.response')).exists():
    print((root / (name + '.response')).read_text())
    raise SystemExit(0)
if name == 'metered':
    print(json.dumps({'allowed': not (root/'denied').exists(), 'reason':'fixture'}))
elif name == 'route':
    print(json.dumps([{'dev':'eth0' if (root/'wrong-route').exists() else 'tailscale0'}]))
elif name == 'tailscale' and sys.argv[1:2] == ['ping']:
    # An offline fixture has no tunnel either, so its ping fails like the real CLI's.
    raise SystemExit(1 if (root/'offline').exists() else 0)
elif name == 'tailscale':
    online=not (root/'offline').exists()
    print(json.dumps({'BackendState':'Running','Self':{'Online':online},'Peer':{'nas':{'Online':online,'TailscaleIPs':['100.64.0.10']}}}))
else:
    if (root/'probe-failed').exists():
        raise SystemExit(1)
    print('not JSON' if (root/'probe-non-json').exists() else '{}')
'''
# Helpers a snapshot run executes from its own copy; the isolation tests install
# the command double over them in the fixture live tree.
SNAPSHOT_HELPERS = ('backup/offsite_mounts.sh', 'samba_share_control.sh', 'ntfy_send.sh')
LOG_EXECUTION = """
import json, os, sys
from pathlib import Path
with (Path(os.environ['OFFSITE_FIXTURE']).parent / 'executions.jsonl').open('a') as stream:
    stream.write(json.dumps({'name': 'uplink', 'args': sys.argv[1:], 'path': sys.argv[0], 'env': {}}) + '\\n')
"""


PULSE_PROGRAM = '''
import os, signal, subprocess, sys, time
from pathlib import Path
root = Path(__file__).parent
level = int(sys.argv[1]) if len(sys.argv) == 2 else 2
child = None

def stopped(*_):
    (root / f'term-{level}').touch()
    if child is not None:
        child.wait(timeout=10)
    sys.exit(0)

signal.signal(signal.SIGTERM, signal.SIG_IGN if (root / 'ignore-term').exists() else stopped)
if level:
    child = subprocess.Popen([sys.executable, __file__, str(level - 1)],
                             start_new_session=not (root / 'same-session').exists())
(root / f'pid-{level}').write_text(str(os.getpid()))
with (root / f'bytes-{level}').open('ab', buffering=0) as output:
    while not (root / 'finish-payload').exists():
        output.write((root / 'payload-input').read_bytes())
        time.sleep(0.01)
if child is not None:
    child.wait(timeout=10)
'''


class RemoteFixture(OffsiteFixture):
    # Real receipt/readback commands perform several key derivations on the Pi.
    command_timeout = 180

    def __init__(self):
        super().__init__()
        guard = command_double(GUARD_COMMAND)
        for name in remote_commands():
            path = self.bin / name
            os.link(guard, path)
            self.cfg.commands[name] = str(path)
        self.config_file.write_text(json.dumps(asdict(self.cfg), default=str))
        self.remote_config = self.cfg.state / 'remote.json'
        self.remote_config.write_text(json.dumps({'schema': 1, 'address': '100.64.0.10', 'port': 8088,
                                                  'transport_password': SECRET}))
        self.remote_config.chmod(0o600)
        self.loopback = None

    def install_stub_helpers(self):
        """Replace the live tree's device-facing helpers with the command double before a snapshot."""
        fake = Path(__file__).with_name('offsite_fake_command.py').read_text()
        for relative in SNAPSHOT_HELPERS:
            (self.live / relative).write_text(FAKE_SHEBANG + fake)
        (self.live / 'backup' / 'icloud_uplink.py').write_text(FAKE_SHEBANG + LOG_EXECUTION
                                                                + GUARD_COMMAND)
        for relative in (*SNAPSHOT_HELPERS, 'backup/icloud_uplink.py'):
            (self.live / relative).chmod(0o755)

    def start(self, *args, **kwargs):
        # Production bounds each admission command to 5-35 s, sized for the Pi. A process that
        # must start while the whole suite runs in parallel can exceed that, and the run would
        # then report an admission denial instead of what the test provokes. Raise only the
        # floor here; the production values are asserted nowhere.
        setup = '''
import offsite_repository
_execute = offsite_repository.Commands.execute
_step_clock = (Path(os.environ['OFFSITE_FIXTURE']).parent / 'step-clock-on-denial').exists()
_clock_step = 0

def _loaded_host_execute(self, name, *args, timeout=60, **kwargs):
    global _clock_step
    result = _execute(self, name, *args, timeout=None if timeout is None else max(timeout, 180), **kwargs)
    if _step_clock and name == 'metered' and json.loads(result[1]).get('allowed') is False:
        _clock_step = 3600
    return result
'''
        patches = "patch('offsite_repository.Commands.execute', _loaded_host_execute)"
        if (self.root / 'step-clock-on-denial').exists():
            setup += '''
import time
# Step only the evidence timestamp clock; command deadlines and other logic stay real.
_evidence_clock = SimpleNamespace(**vars(time))
_evidence_clock.time = lambda: time.time() - _clock_step
'''
            patches += (", patch('offsite_run.time', _evidence_clock), patch('offsite_receipts.time', _evidence_clock)"
                        ", patch('offsite_dashboard.time', _evidence_clock)")
        after_verify = self.root / 'metered.after-verify'
        if after_verify.exists():
            setup += f'''
from pathlib import Path
from offsite_remote import RemoteRepository
_verify = RemoteRepository.verify
def _fail_admission_after_verify(self):
    result = _verify(self)
    pending = Path({str(after_verify)!r})
    pending.replace(pending.with_name('metered.response'))
    return result
'''
            patches += ", patch.object(RemoteRepository, 'verify', _fail_admission_after_verify)"
        if self.loopback:
            # The production parser still validates the Tailscale-only endpoint.
            # This fixture alone redirects transport to a random loopback port.
            setup += '''
from offsite_remote import RemoteRepository
class LoopbackRepository(RemoteRepository):
    def configure(self):
        super().configure()
        self.path=os.environ['OFFSITE_LOOPBACK']
'''
            patches += ", patch('offsite_remote.RemoteRepository',LoopbackRepository)"
        code = BOOTSTRAP.replace('with context:', setup + "\nwith context, " + patches + ":")
        return super().start(*args, code=code, env={'OFFSITE_LOOPBACK': self.loopback or ''}, **kwargs)


def fake_obscured(password):
    """What the rclone double's `obscure -` prints for password."""
    return base64.urlsafe_b64encode(bytes(16) + password.encode()).decode().rstrip('=')


class SmbFixture(RemoteFixture):
    """remote.json of kind smb; runs freeze the rclone double and restic receives its RCLONE_* values."""

    def __init__(self, password=SMB_PASSWORD):
        super().__init__()
        self.rclone = self.bin / 'fake-rclone'
        # In-process repositories run the double directly; CLI runs use the snapshot's copy.
        self.cfg.commands['rclone'] = str(self.rclone)
        self.write_config()
        self.transport = {**SMB_TRANSPORT, 'password': password}
        self.write_transport(self.transport)
        self.state.update(installed_rclone=str(self.rclone), snapshot_commands=['rclone'])
        self.save()

    def write_transport(self, value):
        self.remote_config.write_text(json.dumps(value))
        self.remote_config.chmod(0o600)


class RetryClock:
    """Deterministic timing and diagnostic sink for admission retry tests."""

    write_diagnostics = staticmethod(offsite_remote._write_diagnostics)

    @property
    def diagnostics_text(self):
        return ''.join(line + '\n' for line in self.lines)

    def capture_diagnostics(self, lines):
        self.lines.extend(lines)

    def write_with_failed_sink(self, lines, failure):
        with patch('offsite_repository.sys.stderr') as stderr, patch('offsite_repository.sys.platform', 'linux'):
            stderr.fileno.side_effect = failure
            self.write_diagnostics(lines)
            stderr.fileno.assert_called_once_with()

    def start_real_payload(self):
        self.repo.verify()
        root = self.fixture.root
        payload = root / 'restic-pulse'
        payload.write_text(f'#!{sys.executable}\n' + PULSE_PROGRAM)
        payload.chmod(0o700)
        (root / 'payload-input').write_bytes(b'x')
        self.commands.cfg.commands.update(restic=str(payload), stall=sys.executable)
        return root

    def wait_for_payload(self, predicate):
        deadline = time.monotonic() + 8
        while not predicate():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def queue_paused_payload_work(self, root, counters):
        for level in range(len(counters)):
            pid = (root / f'pid-{level}').read_text()
            state = (Path('/proc') / pid / 'stat').read_bytes().rsplit(b')', 1)[1].split()[0]
            self.assertEqual(state, b'T')
        sizes = [path.stat().st_size for path in counters]
        (root / 'payload-input').write_bytes(b'queued')
        return sizes

    def fake_clock(self, *, after_sleep=None, after_pause=None, paused=True):
        # A fractional host uptime can lose a fraction of a second at a power-of-two
        # boundary. Keep whole-second retry sleeps exact on young Linux VMs too.
        clock = SimpleNamespace(now=float(int(time.monotonic())), wall_offset=0, sleeps=[], events=[])

        def sleep(seconds):
            self.assertGreater(seconds, 0)
            self.assertLessEqual(seconds, 1)
            clock.sleeps.append(seconds)
            clock.now += seconds
            if after_sleep is not None:
                after_sleep()

        def pause(_allowed):
            clock.events.append('paused' if paused else 'pause-failed')
            if after_pause is not None:
                after_pause(clock)
            if paused:
                return offsite_smb.PauseOutcome(offsite_smb.PauseResult.CONFIRMED)
            return offsite_smb.PauseOutcome(offsite_smb.PauseResult.THREADS_RUNNING, (('D', 2), ('R', 1)))

        times = SimpleNamespace(time=lambda: time.time() + clock.wall_offset, monotonic=lambda: clock.now, sleep=sleep)
        for module in ('offsite_remote', 'offsite_repository', 'offsite_unlimited'):
            self.enterContext(patch(f'{module}.time', times))
        if paused is not None:
            payload = SimpleNamespace(pause=pause, resume=lambda: clock.events.append('resumed'))
            self.enterContext(patch.object(self.commands, '_payload', payload))
        return clock
