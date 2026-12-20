"""EXFAT512's snapshots skip files whose only change is a new inode number.

restic re-read the whole drive every run; the likely cause is that Linux's exFAT
driver does not keep inode numbers stable. The fake-command test pins which sources
pass --ignore-inode on a remote run (the local seed is pinned in test_offsite_backup);
the opt-in real-restic test proves the flag does what the offsite code relies on.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from offsite_config import RECEIPT_TAG
from pi.tests.backup.offsite_remote_fixtures import RemoteFixture

RESTIC = os.environ.get('OFFSITE_RESTIC')


class RemoteIgnoreInodeTests(unittest.TestCase):
    def test_remote_run_passes_ignore_inode_for_exfat512_only(self):
        f = RemoteFixture()
        self.addCleanup(f.close)
        prepared = f.prepare_replayed()
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        f.sources()
        result = f.run('backup', '--remote', '--label', f.label, '--only', 'exfat512', '--only', 'movingparts')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = [row for row in f.calls() if row[0] == 'restic' and 'backup' in row]
        # Remote runs also back up their completion receipts; those never take the flag.
        receipts = [row for row in calls if row[row.index('--tag') + 1] == RECEIPT_TAG]
        self.assertTrue(receipts)
        self.assertFalse(any('--ignore-inode' in row for row in receipts))
        by_name = {row[row.index('--tag') + 1]: row for row in calls if row not in receipts}
        self.assertEqual(set(by_name), {'exfat512', 'movingparts'})
        self.assertIn('--ignore-inode', by_name['exfat512'])
        self.assertNotIn('--ignore-inode', by_name['movingparts'])


@unittest.skipUnless(RESTIC, 'opt-in acceptance: set OFFSITE_RESTIC to the pinned restic binary (the Linux lane does)')
class ResticIgnoreInodeTests(unittest.TestCase):
    def setUp(self):
        self.assertIn('0.19.1', subprocess.check_output([RESTIC, 'version'], text=True))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / 'repo'
        self.src = root / 'src'
        self.src.mkdir()
        self.password = root / 'password'
        self.password.write_text('test-password\n')
        self.password.chmod(0o600)
        self.home = root / 'home'
        self.home.mkdir()
        self.restic('init')

    def restic(self, *args):
        env = {key: value for key, value in os.environ.items() if not key.startswith('RESTIC_')}
        env['HOME'] = str(self.home)
        result = subprocess.run([RESTIC, '--repo', str(self.repo), '--password-file', str(self.password),
                                 '--no-cache', *args], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def backup(self, *args):
        rows = [json.loads(line) for line in self.restic('backup', '--json', *args, '--', str(self.src)).splitlines()
                if line.strip()]
        summary = [row for row in rows if row.get('message_type') == 'summary']
        self.assertEqual(len(summary), 1, rows)
        return summary[0]

    def test_byte_identical_file_with_new_inode_is_unmodified_only_with_the_flag(self):
        target = self.src / 'photo.jpg'
        target.write_bytes(os.urandom(64 * 1024))
        (self.src / 'other.txt').write_text('unchanged\n')
        os.utime(target, ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))
        parent = self.backup()['snapshot_id']
        before = target.stat()
        # Same bytes, size and mtime under a new inode, as an exFAT remount presents them.
        copy = self.src / '.photo.jpg.tmp'
        shutil.copy2(target, copy)
        os.replace(copy, target)
        after = target.stat()
        self.assertNotEqual(after.st_ino, before.st_ino)
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))

        ignored = self.backup('--parent', parent, '--ignore-inode')
        self.assertEqual((ignored['files_changed'], ignored['files_unmodified']), (0, 2), ignored)
        default = self.backup('--parent', parent)
        self.assertEqual((default['files_changed'], default['files_unmodified']), (1, 1), default)


if __name__ == '__main__':
    unittest.main()
