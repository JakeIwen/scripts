"""Exercise the directional lock upgrade and rollback with real Linux file locks."""
import fcntl
from pathlib import Path

from pi.tests.backup.test_local_backup_deploy import RegistryGuardFixture


class DirectionRegistryTests(RegistryGuardFixture):
    def test_rollback_to_scalar_registry_refuses_while_reader_held_then_validates(self):
        fixture = self.fixture()
        self.stage_registry(fixture[1], lambda text: text.replace(' offsite-read', '').replace(
            'BACKUP_CLOUD_SLOTS=(upload download)\n', ''))
        path = Path(self.env['VANPI_BACKUP_LOCK_DIR']) / 'job-offsite-read.lock'
        inode = path.stat().st_ino
        with path.open('rb') as reader:
            fcntl.flock(reader, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.apply(fixture)
            self.assert_refused_before_mutation(fixture, result, 'without job-offsite-read while it is held')
        # Preflight consumes a stage transaction directory even when the fence refuses publication.
        root, stage, *_ = fixture
        (stage / 'transaction').rename(root / 'refused-transaction')
        result = self.apply(fixture, tail='local_backup_validate_registry "$1"; local_backup_commit')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(path.stat().st_ino, inode)

    def test_invalid_new_lock_inodes_cause_rollback_before_commit(self):
        for profile, name, mode in [('pi', 'job-offsite-read', None), ('tm', 'cloud-download', 0o600)]:
            with self.subTest(profile=profile):
                fixture = self.fixture(profile)
                root, _stage, live, _records, _previous, snapshots = fixture
                path = Path(self.env['VANPI_BACKUP_LOCK_DIR']) / f'{name}.lock'
                if mode is None:
                    path.unlink()
                else:
                    path.chmod(mode)
                result = self.apply(fixture, profile, 'local_backup_validate_registry "$1"; local_backup_commit')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f'{name}.lock', result.stderr)
                self.assertIn('rollback:', (root / 'events').read_text())
                self.assertFalse((self.state_dir(fixture) / 'pending').exists())
                for destination, (previous, _mode) in snapshots.items():
                    self.assertEqual((live / destination.lstrip('/')).read_bytes(), previous, destination)
