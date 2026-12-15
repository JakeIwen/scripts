"""Remote CLI fixture: real subprocess boundary, synthetic admission evidence only."""
import base64
from dataclasses import asdict
import json
import os
from pathlib import Path
import shutil

from offsite_remote import remote_commands
from pi.tests.backup.offsite_fixtures import BOOTSTRAP, FAKE_SHEBANG, REPO_SCRIPTS, OffsiteFixture, command_double

SECRET = 'fixture-transport-secret-' + 'x' * 40
# A DSM password with characters JSON (\\ and ") and Go's encoder (<, >, &) escape.
SMB_PASSWORD = 'dsm-Pw<&>"\\' + 'q' * 12
SMB_TRANSPORT = {'schema': 1, 'kind': 'smb', 'address': '100.64.0.10', 'port': 445, 'share': 'Jake_Share',
                 'path': 'vanpi-restic', 'user': 'jake', 'password': SMB_PASSWORD}
GUARD_COMMAND = '''
import json,os,sys
from pathlib import Path
name=Path(sys.argv[0]).name
root=Path(sys.argv[0]).resolve().parents[1]
if name == 'uplink':
    with (root/'uplink-calls.jsonl').open('a') as stream:
        stream.write(json.dumps(sys.argv[1:]) + '\\n')
    if sys.argv[1:] != ['-u', 'pi', '--', '/usr/bin/python3', '-B', '/home/pi/scripts/backup/icloud_uplink.py']:
        raise SystemExit(2)
    if any(key in os.environ for key in ('OFFSITE_CONFIG', 'OFFSITE_ADMISSION', 'VANPI_BACKUP_JOB_LOCK_FD')):
        raise SystemExit(1)
    job = (root/'registry'/'job-offsite.lock').stat()
    for entry in Path('/dev/fd').iterdir():
        try:
            info = os.fstat(int(entry.name))
        except OSError:
            continue
        if (info.st_dev, info.st_ino) == (job.st_dev, job.st_ino):
            raise SystemExit(1)
    if (root/'probe-failed').exists():
        raise SystemExit(1)
    if not (root/'live'/'backup'/'icloud_uplink.py').is_file():
        raise SystemExit(1)
    print('not JSON' if (root/'probe-non-json').exists() else '{}')
elif name == 'metered':
    if sys.argv[1:] != ['admit','pi.offsite_backup']:
        raise SystemExit(2)
    # The real admit CLI reads evidence to EOF; exiting first races the parent's pipe write.
    json.load(sys.stdin)
    print(json.dumps({'allowed': not (root/'denied').exists(), 'reason':'fixture'}))
elif name == 'route':
    print(json.dumps([{'dev':'eth0' if (root/'wrong-route').exists() else 'tailscale0'}]))
elif name == 'tailscale':
    online=not (root/'offline').exists()
    print(json.dumps({'BackendState':'Running','Self':{'Online':online},'Peer':{'nas':{'Online':online,'TailscaleIPs':['100.64.0.10']}}}))
else:
    print('{}')
'''
# Helpers a snapshot run executes from its own copy; the isolation tests install
# the command double over them in the fixture live tree.
SNAPSHOT_HELPERS = ('backup/offsite_mounts.sh', 'samba_share_control.sh', 'ntfy_send.sh')
class RemoteFixture(OffsiteFixture):
    # Real receipt/readback commands perform several key derivations on the Pi.
    command_timeout = 180

    def __init__(self):
        super().__init__()
        shutil.copy2(REPO_SCRIPTS / 'backup/icloud_uplink.py', self.live / 'backup/icloud_uplink.py')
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
        for relative in SNAPSHOT_HELPERS:
            (self.live / relative).chmod(0o755)

    def start(self, *args, **kwargs):
        # Production bounds each admission command to 5-35 s, sized for the Pi. A process that
        # must start while the whole suite runs in parallel can exceed that, and the run would
        # then report an admission denial instead of what the test provokes. Raise only the
        # floor here; the production values are asserted nowhere.
        setup = '''
import offsite_repository
_execute = offsite_repository.Commands.execute
def _loaded_host_execute(self, name, *args, timeout=60, **kwargs):
    return _execute(self, name, *args, timeout=None if timeout is None else max(timeout, 180), **kwargs)
'''
        patches = "patch('offsite_repository.Commands.execute', _loaded_host_execute)"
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
