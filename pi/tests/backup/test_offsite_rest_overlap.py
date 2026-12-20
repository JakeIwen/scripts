"""Exercise two real restic locks against an append-only REST origin."""
import json
import unittest

from pi.tests.backup.offsite_overlap_fixtures import RestProtocolFixture


class RestConcurrentBackupTests(RestProtocolFixture):
    def test_upload_starts_first_and_restore_finishes_while_upload_is_blocked(self):
        seeded = self.backup()
        self.assertEqual(seeded.returncode, 0, seeded.stdout + seeded.stderr)
        receipt = json.loads(seeded.stdout)['sources']['borg']
        self.f.loopback = 'rest:' + self.start_gates(self.port, 'POST') + '/'
        self.run_overlap(receipt, reader_first=False)


if __name__ == '__main__':
    unittest.main()
