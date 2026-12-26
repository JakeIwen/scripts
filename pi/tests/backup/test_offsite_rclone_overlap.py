"""Exercise overlapping restic/rclone sessions against a loopback WebDAV origin."""
import json
import os
import socket
import subprocess
import unittest

from offsite_config import RCLONE_VERSION
from pi.tests.backup.offsite_overlap_fixtures import RESTIC, ConcurrentRemoteCase
from pi.tests.backup.offsite_remote_fixtures import SmbFixture

RCLONE = os.environ.get('OFFSITE_RCLONE')


@unittest.skipUnless(RESTIC and RCLONE, 'opt-in acceptance: set both OFFSITE_RESTIC and OFFSITE_RCLONE')
class RcloneConcurrentBackupTests(ConcurrentRemoteCase):
    fixture = SmbFixture

    def setUp(self):
        super().setUp()
        self.assertIn('0.19.1', subprocess.check_output([RESTIC, 'version'], text=True, timeout=30))
        self.f.state['installed_rclone'] = RCLONE
        self.f.save()
        self.repo = self.f.root / 'rclone-repo'
        self.repo.mkdir()
        self.env = {key: value for key, value in self.f.env.items()
                    if not key.startswith(('RESTIC_', 'RCLONE_'))}
        self.env['RCLONE_CONFIG'] = ''
        self.assertEqual(subprocess.check_output([RCLONE, 'version'], env=self.env, text=True,
                                                 timeout=30).splitlines()[0], f'rclone v{RCLONE_VERSION}')
        self.local_restic('init')
        self.register_repo(json.loads(self.local_restic('cat', 'config'))['id'])
        self.port = self.start_webdav()

    def local_restic(self, *args):
        result = subprocess.run([RESTIC, '--repo', str(self.repo), '--password-file', str(self.f.cfg.password),
                                 '--no-cache', *args], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def start_webdav(self):
        # rclone still runs its real append-only restic stdio server from the
        # frozen worker tree; WebDAV gives that server a local, gateable origin
        # instead of a real NAS. This does not exercise the SMB wire protocol.
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        server = subprocess.Popen([RCLONE, 'serve', 'webdav', str(self.repo), '--addr', f'127.0.0.1:{port}'],
                                  env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_webdav, server)

        def ready():
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=0.5):
                    return True
            except OSError:
                return False

        self.wait_for(ready, server, 'fixture WebDAV origin did not start')
        return port

    def stop_webdav(self, server):
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=10)

    def use_webdav(self, url):
        # On-the-fly remote: neither the worker nor rclone needs a config file.
        self.f.loopback = f"rclone::webdav,url='{url}':"

    def seed_borg(self):
        self.use_webdav(f'http://127.0.0.1:{self.port}')
        seeded = self.f.run('backup', '--remote', '--label', self.f.label, '--only', 'borg')
        self.assertEqual(seeded.returncode, 0, seeded.stdout + seeded.stderr)
        receipt = json.loads(seeded.stdout)['sources']['borg']
        self.use_webdav(self.start_gates(self.port, 'PUT'))
        return receipt

    def test_restore_starts_first_and_upload_finishes_while_restore_is_blocked(self):
        self.run_overlap(self.seed_borg(), reader_first=True)

    def test_parallel_restore_alongside_upload_then_exclusive_data_check(self):
        self.run_overlap(self.seed_borg(), reader_first=False, restore_options=('--smb-parallel',))
        checked = self.f.run('check', '--remote', '--label', self.f.label,
                             '--read-data-subset', '100%', '--smb-parallel')
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertIn('no errors were found', checked.stdout)
        self.assertFalse(self.repository_locks())


if __name__ == '__main__':
    unittest.main()
