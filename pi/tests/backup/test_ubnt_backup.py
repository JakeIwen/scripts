"""Exercise the UBNT export and Borg caller offline, with fixture SSH and disks."""
import io
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest


BACKUP = Path(__file__).resolve().parents[2] / 'scripts/backup'
CONNECT_ERROR = 'ssh: connect to host 192.168.8.20 port 22: '


class UbntBackupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.snapshot = self.root / 'ubnt' / 'ubnt-persistent-latest.tar.gz'
        self.snapshot.parent.mkdir()
        self.snapshot.write_bytes(b'last verified snapshot')
        self.good = self.root / 'ubnt_ok'
        self.good.write_text('last verified stamp\n')
        self.unreachable = self.root / 'ubnt_unreachable_since'
        self.failed = self.root / 'ubnt_export_failed'
        self.tar = self.root / 'device.tar.gz'
        self.notify_log = self.root / 'ntfy.log'
        self.now = 1796650000
        self.make_device_archive()
        self.config = self.make_config()
        self.env = {**os.environ, 'PATH': str(self.bin) + os.pathsep + os.environ['PATH'],
                    'FIXTURE_NOW': str(self.now), 'FIXTURE_ARCHIVE': str(self.tar),
                    'FIXTURE_NOTIFY_LOG': str(self.notify_log)}
        for name in ('BASH_ENV', 'ENV', 'SHELLOPTS', 'BASHOPTS'):
            self.env.pop(name, None)
        self.exporter = self.prepare_exporter()
        self.borg = self.prepare_borg()

    def make_device_archive(self):
        with tarfile.open(self.tar, 'w:gz') as archive:
            for member in ('rc.postsysinit', 'config/.profile', 'config/cron', 'config/wifi-priority',
                           'profiles/system.cfg', 'scripts/wifi_manager.sh'):
                contents = b'wireless.1.ssid=Fixture\n'
                entry = tarfile.TarInfo('persistent/' + member)
                entry.size = len(contents)
                archive.addfile(entry, io.BytesIO(contents))

    def make_config(self):
        for name in ('key', 'known_hosts', 'device'):
            (self.root / name).touch()
        config = self.root / 'backup_conf.sh'
        values = {'UBNT_SNAPSHOT_DIR': self.snapshot.parent, 'UBNT_SNAPSHOT_FILE': self.snapshot,
                  'UBNT_BACKUP_STAMP': self.good, 'UBNT_BACKUP_UNREACHABLE_STAMP': self.unreachable,
                  'UBNT_BACKUP_FAILED_STAMP': self.failed, 'UBNT_BACKUP_UNREACHABLE_STATUS': 75,
                  'UBNT_BACKUP_HOST': 'ubnt@fixture',
                  'UBNT_BACKUP_KEY': self.root / 'key', 'UBNT_BACKUP_KNOWN_HOSTS': self.root / 'known_hosts',
                  'UBNT_BACKUP_MAX_BYTES': 16 * 1024 * 1024, 'STAMP_DIR': self.root,
                  'IGNITION_FLAG': self.root / 'ignition', 'SNAP_DIR': self.root / 'saved',
                  'BACKUP_MNT': self.root / 'mnt', 'MEDIA_SRC': self.root / 'missing-media',
                  'HA_DB': self.root / 'ha.db', 'BACKUP_DISK_LABEL': 'bigboi', 'MIN_FREE_GB': 0,
                  'BORG_REPO_LOCK_WAIT_SECONDS': 1, 'KEEP_DAILY': 14, 'KEEP_WEEKLY': 8,
                  'KEEP_MONTHLY': 12, 'BORG_CHECK_DOM': 'never', 'UNMOUNT_AFTER': 0,
                  'NTFY_ON_SUCCESS': 0}
        config.write_text(''.join(f'{key}={shlex.quote(str(value))}\n' for key, value in values.items()) +
                          'BORG_EXCLUDES=(fixture)\nacquire_backup_job() { :; }\n'
                          'acquire_backup_lock() { [[ "$1" == data ]]; }\n'
                          'release_backup_lock() { :; }\nrelease_backup_disk() { :; }\n')
        return config

    def command(self, name, body, interpreter='/bin/bash'):
        script = self.bin / name
        script.write_text(f'#!{interpreter}\n' + body + '\n')
        script.chmod(0o700)
        return script

    def copy_with_substitutions(self, name, substitutions):
        code = (BACKUP / name).read_text()
        for original, replacement in substitutions.items():
            self.assertIn(original, code)
            code = code.replace(original, str(replacement))
        copy = self.root / name
        copy.write_text(code)
        return copy

    def prepare_exporter(self):
        # Redirect fixed host paths only in the fixture tree, not production.
        ssh = self.command('ssh', '''[[ $1 == -E && $LC_ALL == C ]] || exit 90
printf '%s' "$FIXTURE_SSH_LOG" > "$2"
printf '%s' "$FIXTURE_REMOTE_STDERR" >&2
if [[ $FIXTURE_SSH_RC == 0 ]]; then cat "$FIXTURE_ARCHIVE"; fi
exit "$FIXTURE_SSH_RC"''')
        timeout = self.command('timeout', 'shift 3; exec "$@"')
        install = self.command('install', '[[ $1 == -d && $# == 8 ]] && mkdir -p "$8"')
        flock = self.command('flock', 'import fcntl, sys\nfcntl.flock(int(sys.argv[2]), fcntl.LOCK_EX | fcntl.LOCK_NB)',
                             sys.executable)
        stat = self.command('stat', 'import os, sys\nprint(os.stat(sys.argv[3]).st_size)', sys.executable)
        date = self.command('fixture-date', 'if [[ $1 == +%s ]]; then echo "$FIXTURE_NOW"; else /bin/date "$@"; fi')
        copy = self.copy_with_substitutions('ubnt_backup.sh', {
            '/home/pi/scripts/backup/backup_conf.sh': self.config, '/usr/bin/ssh': ssh,
            '/usr/bin/timeout': timeout, '/usr/bin/install': install, '/usr/bin/flock': flock,
            '/usr/bin/stat': stat, '/bin/date': date, '/bin/grep': shutil.which('grep'),
            '/tmp/ubnt-backup-members.': self.root / 'ubnt-backup-members.',
        })
        copy.chmod(0o700)
        return copy

    def prepare_borg(self):
        progress = self.root / 'progress.sh'
        progress.write_text('backup_progress_begin() { :; }\nbackup_progress_update() { :; }\n'
                            'backup_progress_end() { :; }\n')
        policy = self.command('policyctl', 'echo 1 1 0')
        noop = self.command('noop', 'exit 0')
        findmnt = self.command('findmnt', f'[[ $3 == {shlex.quote(str(self.root / "mnt"))} ]] && '
                               f'echo {shlex.quote(str(self.root / "device"))}')
        readlink = self.command('readlink', f'echo {shlex.quote(str(self.root / "device"))}')
        notify = self.command('notify', 'printf "%s\\n" "$2" >> "$FIXTURE_NOTIFY_LOG"')
        self.command('df', 'echo 1048576')
        (self.bin / 'borg').symlink_to(noop)
        (self.bin / 'dpkg').symlink_to(noop)
        self.env.update(PI_BACKUP_CONF=str(self.config), PI_BACKUP_PROGRESS_HELPER=str(progress),
                        PI_BACKUP_MOUNT_DISKS=str(noop), PI_BACKUP_POLICYCTL=str(policy))
        return self.copy_with_substitutions('pi_backup.sh', {
            '/home/pi/scripts/ntfy_send.sh': notify, '/usr/bin/findmnt': findmnt,
            '/usr/bin/readlink': readlink, '! -b "$resolved_source"': '! -f "$resolved_source"',
            '/usr/bin/timeout 20 /usr/bin/touch "$probe"': noop, '/usr/bin/rm': '/bin/rm',
            '/srv/homeassistant/bin/pip': noop,
            '/home/pi/scripts/backup/openwrt_backup.sh': noop,
            '/home/pi/scripts/backup/ubnt_backup.sh': self.exporter,
        })

    def run_script(self, script, ssh_rc, ssh_log='', stderr='', now=None):
        return subprocess.run(['/bin/bash', str(script), '--force'] if script == self.borg else
                              ['/bin/bash', str(script)], cwd=self.root, text=True, capture_output=True,
                              env={**self.env, 'FIXTURE_SSH_RC': str(ssh_rc), 'FIXTURE_SSH_LOG': ssh_log,
                                   'FIXTURE_REMOTE_STDERR': stderr, 'FIXTURE_NOW': str(now or self.now)},
                              timeout=30)

    def test_connection_errors_keep_snapshot_and_original_unreachable_time(self):
        old_observation = self.good.stat().st_mtime - 48 * 3600
        for offset, error in enumerate(('Connection timed out', 'No route to host',
                                        'Connection refused', 'Network is unreachable')):
            with self.subTest(error=error):
                result = self.run_script(self.exporter, 255, CONNECT_ERROR + error + '\r\n',
                                         now=self.now + offset)
                self.assertEqual(result.returncode, 75, result.stderr)
                self.assertIn(error, result.stderr)
                self.assertEqual(self.unreachable.read_text(), f'{self.now}\n')
                self.assertFalse(self.failed.exists())
                self.assertGreater(self.unreachable.stat().st_mtime, old_observation)
                os.utime(self.unreachable, (old_observation, old_observation))
                self.assertEqual(self.good.read_text(), 'last verified stamp\n')
                self.assertEqual(self.snapshot.read_bytes(), b'last verified snapshot')

    def test_unknown_or_reachable_failures_invalidate_unreachable_evidence(self):
        for rc, log, stderr in ((255, 'Permission denied (publickey).\n', ''),
                                (255, 'Connection timed out during banner exchange\n', ''),
                                (255, '', CONNECT_ERROR + 'Connection refused\n'),
                                (124, CONNECT_ERROR + 'Connection timed out\n', ''),
                                (0, '', '')):
            with self.subTest(rc=rc, log=log, stderr=stderr):
                self.unreachable.write_text(f'{self.now}\n')
                self.tar.write_bytes(b'corrupt export')
                result = self.run_script(self.exporter, rc, log, stderr)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertFalse(self.unreachable.exists())
                self.assertTrue(self.failed.exists())
                self.assertEqual(self.snapshot.read_bytes(), b'last verified snapshot')

    def test_timeout_cannot_erase_a_failure_since_the_last_verified_export(self):
        timeout_message = CONNECT_ERROR + 'Connection timed out\r\n'
        for status, diagnostic in ((255, 'Permission denied (publickey).\n'),
                                   (255, 'Host key verification failed.\n'), (0, '')):
            with self.subTest(diagnostic=diagnostic):
                self.make_device_archive()
                good = self.run_script(self.exporter, 0)
                self.assertEqual(good.returncode, 0, good.stderr)
                self.assertFalse(self.failed.exists())
                if status == 0:
                    self.tar.write_bytes(b'corrupt export')
                failure = self.run_script(self.exporter, status, diagnostic)
                self.assertEqual(failure.returncode, 1, failure.stderr)
                timeout = self.run_script(self.exporter, 255, timeout_message)
                self.assertEqual(timeout.returncode, 75, timeout.stderr)
                self.assertTrue(self.failed.exists())
                self.assertEqual(self.unreachable.read_text(), f'{self.now}\n')

        self.make_device_archive()
        success = self.run_script(self.exporter, 0)
        self.assertEqual(success.returncode, 0, success.stderr)
        timeout = self.run_script(self.exporter, 255, timeout_message)
        self.assertEqual(timeout.returncode, 75, timeout.stderr)
        self.assertFalse(self.failed.exists())

    def test_exporter_can_run_after_a_rollback_to_the_pre_ubnt_contract_config(self):
        # Pin the actual Git revision before the guarded cohort owned the exporter.
        old_config = subprocess.check_output(['/usr/bin/git', '-C', str(BACKUP), 'show',
                                              '490c85df:pi/scripts/backup/backup_conf.sh'], text=True)
        for original, replacement in {
            '/home/pi/backups/stamps': str(self.root),
            '/home/pi/backups/snapshots': str(self.root),
            '/home/pi/.ssh/id_rsa': str(self.root / 'key'),
            '/home/pi/.ssh/known_hosts': str(self.root / 'known_hosts'),
            '. "$BACKUP_CONF_DIR/backup_deploy_state.sh" || return 1': ':',
            '. "$BACKUP_CONF_DIR/backup_locks.sh"': ':',
            '/etc/vanpi-backup-settings.json': str(self.root / 'unused-settings.json'),
            '/home/pi/': str(self.root) + '/',
        }.items():
            old_config = old_config.replace(original, replacement)
        self.config.write_text(old_config)
        timeout = self.run_script(self.exporter, 255, CONNECT_ERROR + 'Connection timed out\r\n')
        self.assertEqual(timeout.returncode, 75, timeout.stderr)
        self.assertEqual(self.unreachable.read_text(), f'{self.now}\n')
        self.assertFalse(self.failed.exists())
        success = self.run_script(self.exporter, 0)
        self.assertEqual(success.returncode, 0, success.stderr)
        self.assertFalse(self.unreachable.exists())
        self.assertEqual(self.snapshot.read_bytes(), self.tar.read_bytes())

    def test_verified_export_clears_unreachable_evidence(self):
        self.unreachable.write_text(f'{self.now}\n')
        result = self.run_script(self.exporter, 0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.unreachable.exists())
        self.assertNotEqual(self.good.read_text(), 'last verified stamp\n')
        self.assertEqual(self.snapshot.read_bytes(), self.tar.read_bytes())

    def test_borg_alerts_on_auth_failure_not_confirmed_unreachability(self):
        # Also exercise the caller's status fallback under an older configuration.
        self.config.write_text('\n'.join(line for line in self.config.read_text().splitlines()
                                         if not line.startswith('UBNT_BACKUP_UNREACHABLE_STATUS=')) + '\n')
        result = self.run_script(self.borg, 255, CONNECT_ERROR + 'Connection refused\r\n')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('UBNT unreachable; keeping the last valid snapshot', result.stdout)
        media_alert = 'movingparts not available, media mirror skipped'
        self.assertEqual(self.notify_log.read_text().splitlines(), [media_alert])
        self.notify_log.unlink()
        result = self.run_script(self.borg, 255, 'Permission denied (publickey).\n')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.notify_log.read_text().splitlines(), [
            media_alert, 'UBNT snapshot failed (status 1); Borg will retain the last valid antenna snapshot',
        ])


if __name__ == '__main__':
    unittest.main()
