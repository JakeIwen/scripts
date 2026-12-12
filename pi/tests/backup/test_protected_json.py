"""Protected reader contracts using only private temporary files."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import protected_json as records
from time_machine_store import atomic_json


class ProtectedJsonTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'record.json'
        self.row = {'version': 1, 'nested': {'generation': 'unchanged'}}
        atomic_json(self.path, self.row)
        self.error = 'unsafe test record'

    def read(self):
        return records.read_protected_json(self.path, self.error)

    def test_roundtrip_is_read_only_and_missing_is_distinct_from_json_null(self):
        original = self.path.read_bytes()
        self.assertEqual(self.read(), self.row)
        self.assertEqual(self.path.read_bytes(), original)
        atomic_json(self.path, None)
        self.assertIsNone(self.read())
        self.path.unlink()
        self.assertIs(self.read(), records.MISSING)
        self.assertFalse(self.path.exists())

    def test_rejects_public_permissions_other_owner_and_multiple_links(self):
        self.path.chmod(0o640)
        with self.assertRaises(ValueError): self.read()
        self.path.chmod(0o600)
        owner = os.geteuid()
        with mock.patch.object(records.os, 'geteuid', return_value=owner + 1):
            with self.assertRaises(ValueError): self.read()
        os.link(self.path, self.root / 'second-link')
        with self.assertRaises(ValueError): self.read()

    def test_rejects_symlinks_and_nonregular_files(self):
        self.path.unlink()
        self.path.symlink_to(self.root / 'missing')
        with self.assertRaises(ValueError): self.read()
        self.path.unlink()
        self.path.mkdir()
        with self.assertRaises(ValueError): self.read()
        self.path.rmdir()
        os.mkfifo(self.path, 0o600)
        with self.assertRaises(ValueError): self.read()

    def test_size_boundary_is_enforced_and_invalid_json_is_not_repaired(self):
        self.path.write_bytes(b'{}' + b' ' * (65536 - 2))
        self.assertEqual(self.read(), {})
        self.path.write_bytes(b'{}' + b' ' * (65537 - 2))
        with self.assertRaises(ValueError): self.read()
        self.path.write_text('{broken')
        with self.assertRaises(ValueError): self.read()
        self.assertEqual(self.path.read_text(), '{broken')

    def test_atomic_replace_during_read_returns_the_new_record(self):
        real_fdopen = os.fdopen
        swaps = []
        def replace_then_open(fd, *args, **kwargs):
            if not swaps:
                swaps.append(fd)
                atomic_json(self.path, {'version': 2})
            return real_fdopen(fd, *args, **kwargs)
        with mock.patch.object(records.os, 'fdopen', replace_then_open):
            self.assertEqual(self.read(), {'version': 2})
        self.assertEqual(len(swaps), 1)

    def test_rechecks_path_when_opened_inode_is_gone_before_first_fstat(self):
        real_open = os.open
        replacement = self.root / 'replacement.json'
        for successor in ('private', 'public', 'missing'):
            with self.subTest(successor=successor):
                atomic_json(self.path, self.row)
                atomic_json(replacement, {'version': 2})
                if successor == 'public':
                    replacement.chmod(0o644)
                swapped = False

                def open_then_replace(path, *args, **kwargs):
                    nonlocal swapped
                    fd = real_open(path, *args, **kwargs)
                    if path == self.path and not swapped:
                        swapped = True
                        os.replace(replacement, self.path)
                        if successor == 'missing':
                            self.path.unlink()
                    return fd

                with mock.patch.object(records.os, 'open', open_then_replace):
                    if successor == 'public':
                        with self.assertRaisesRegex(ValueError, self.error):
                            self.read()
                    elif successor == 'missing':
                        self.assertIs(self.read(), records.MISSING)
                    else:
                        self.assertEqual(self.read(), {'version': 2})
                self.assertTrue(swapped)

    def test_replacement_after_every_open_exhausts_the_retry_budget(self):
        real_open = os.open
        successors = [self.root / str(i) for i in range(records.REPLACED_RETRIES)]
        for successor in successors:
            atomic_json(successor, self.row)

        def replace_after_open(path, *args, **kwargs):
            fd = real_open(path, *args, **kwargs)
            if path == self.path and successors:
                os.replace(successors.pop(), path)
            return fd

        with mock.patch.object(records.os, 'open', replace_after_open):
            with self.assertRaisesRegex(ValueError, self.error):
                self.read()
        self.assertFalse(successors)

    def test_swapped_inode_is_rejected_even_if_gone_before_first_fstat(self):
        replacement = self.root / 'replacement.json'
        atomic_json(replacement, {'version': 2})
        real_open = os.open

        def replace_before_and_after_open(path, *args, **kwargs):
            os.replace(replacement, path)
            fd = real_open(path, *args, **kwargs)
            path.unlink()
            return fd

        with mock.patch.object(records.os, 'open', replace_before_and_after_open):
            with self.assertRaisesRegex(ValueError, self.error):
                self.read()

    def test_discarded_snapshot_is_never_parsed_and_unsafe_successor_is_rejected(self):
        self.path.write_bytes(b'{broken')
        self.path.chmod(0o600)
        real_fdopen = os.fdopen
        swaps = []
        def replace_with_public_record(fd, *args, **kwargs):
            if not swaps:
                swaps.append(fd)
                atomic_json(self.path, {'version': 4})
                self.path.chmod(0o644)
            return real_fdopen(fd, *args, **kwargs)
        with mock.patch.object(records.os, 'fdopen', replace_with_public_record):
            with self.assertRaisesRegex(ValueError, self.error): self.read()
        self.assertEqual(len(swaps), 1)

    def test_replace_during_every_read_is_still_rejected(self):
        real_fdopen = os.fdopen
        writing = []
        def always_replace(fd, *args, **kwargs):
            # atomic_json opens through the same patched os.fdopen.
            if not writing:
                writing.append(fd)
                try:
                    atomic_json(self.path, {'version': 3})
                finally:
                    writing.clear()
            return real_fdopen(fd, *args, **kwargs)
        with mock.patch.object(records.os, 'fdopen', always_replace):
            with self.assertRaises(ValueError): self.read()

    def test_symlink_swap_between_metadata_and_open_is_rejected(self):
        target = self.root / 'target.json'
        atomic_json(target, {'must': 'not follow'})
        real_lstat = Path.lstat
        def inspect_then_replace(path):
            info = real_lstat(path)
            self.path.unlink()
            self.path.symlink_to(target)
            return info
        with mock.patch.object(Path, 'lstat', inspect_then_replace):
            with self.assertRaises(ValueError): self.read()
        self.assertEqual(target.read_text().strip(), '{"must": "not follow"}')

    def test_regular_file_swap_between_metadata_and_open_is_rejected(self):
        replacement = self.root / 'replacement.json'
        atomic_json(replacement, {'different': 'inode'})
        real_lstat = Path.lstat
        def inspect_then_replace(path):
            info = real_lstat(path)
            os.replace(replacement, self.path)
            return info
        with mock.patch.object(Path, 'lstat', inspect_then_replace):
            with self.assertRaises(ValueError): self.read()


if __name__ == '__main__':
    unittest.main()
