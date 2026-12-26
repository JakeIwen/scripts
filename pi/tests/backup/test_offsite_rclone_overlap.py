"""Exercise overlapping restic/rclone sessions against a loopback WebDAV origin."""
import unittest

from pi.tests.backup.offsite_overlap_fixtures import RcloneProtocolFixture


class RcloneConcurrentBackupTests(RcloneProtocolFixture):
    def test_restore_starts_first_and_upload_finishes_while_restore_is_blocked(self):
        self.run_overlap(self.seed_borg(), reader_first=True)


if __name__ == '__main__':
    unittest.main()
