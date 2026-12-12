import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from light_mode import editors


class EditorThemesTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.cursor = self.settings("Cursor")
        self.code = self.settings("Code")

    def settings(self, app):
        return self.home / "Library/Application Support" / app / "User/settings.json"

    def write(self, path, raw):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)

    def test_round_trip_changes_only_the_top_level_value_and_keeps_mode(self):
        original = (b'{\r\n\t"[python]": {"workbench.colorTheme": "Nested"},\r\n'
                    b'\t"workbench.color\\u0054heme" : "D\\u0061rk \\/ Local",\r\n'
                    b'\t"custom.value": "\xc3\xa9"\r\n}\r\n')
        self.write(self.cursor, original)
        self.cursor.chmod(0o640)
        records = json.loads(json.dumps(editors.plan(self.home)))
        self.assertEqual(records, {"Cursor": {"original": '"D\\u0061rk \\/ Local"'}})
        self.assertEqual(self.cursor.read_bytes(), original)
        editors.apply(self.home, "Cursor", records["Cursor"])
        self.assertEqual(self.cursor.read_bytes(), original.replace(
            b'"D\\u0061rk \\/ Local"', b'"Cursor Light"'))
        self.assertEqual(stat.S_IMODE(self.cursor.stat().st_mode), 0o640)
        editors.restore(self.home, "Cursor", records["Cursor"])
        self.assertEqual(self.cursor.read_bytes(), original)
        self.assertEqual(stat.S_IMODE(self.cursor.stat().st_mode), 0o640)

    def test_absent_theme_round_trips_empty_inline_and_commented_objects(self):
        for original in (b"{}", b' { "editor.fontSize": 13 }\n',
                         b'\xef\xbb\xbf{\r\n  // cosmetic\r\n  "editor.fontSize": 13,\r\n}\r\n',
                         b'{ /* intentionally empty */ }'):
            with self.subTest(original=original):
                self.write(self.code, original)
                record = editors.plan(self.home)["Code"]
                self.assertEqual(record, {"original": None})
                editors.apply(self.home, "Code", record)
                self.assertIn(b'"workbench.colorTheme": "Light 2026"', self.code.read_bytes())
                editors.restore(self.home, "Code", record)
                self.assertEqual(self.code.read_bytes(), original)

    def test_missing_automatic_and_already_light_are_not_claimed(self):
        self.write(self.cursor, b'{"window.autoDetectColorScheme": true}')
        self.assertEqual(editors.plan(self.home), {})
        self.assertFalse(self.code.parent.exists())
        self.write(self.code, b'{"workbench.colorTheme": "Light 2026"}')
        self.assertEqual(editors.plan(self.home), {})

    def test_unrelated_edits_before_apply_and_during_override_survive(self):
        self.write(self.code, b'{"workbench.colorTheme":"Dark","editor.fontSize":12}')
        record = editors.plan(self.home)["Code"]
        self.write(self.code, self.code.read_bytes().replace(b'12', b'16'))
        editors.apply(self.home, "Code", record)
        edited = (b'{\n  // Note: https://local.example/\n  "editor.fontSize":16,\n'
                  b'  "workbench.colorTheme": /* theme */ "Light 2026",\n'
                  b'  "editor.rulers": [80, 100,],\n}\n')
        self.write(self.code, edited)
        self.code.chmod(0o644)
        editors.restore(self.home, "Code", record)
        self.assertEqual(self.code.read_bytes(), edited.replace(b'"Light 2026"', b'"Dark"'))
        self.assertEqual(stat.S_IMODE(self.code.stat().st_mode), 0o644)

    def test_remove_inserted_theme_from_reformatted_jsonc(self):
        fixtures = [
            (b'{"workbench.colorTheme":"Light 2026","x":1}', b'{"x":1}'),
            (b'{"x":1,"workbench.colorTheme":"Light 2026"}', b'{"x":1}'),
            (b'{"x":1,"workbench.colorTheme":"Light 2026",}', b'{"x":1,}'),
            (b'{ /* keep */ "workbench.colorTheme" /* keep */: "Light 2026", }',
             b'{ /* keep */  /* keep */  }'),
        ]
        for edited, wanted in fixtures:
            with self.subTest(edited=edited):
                self.write(self.code, b'{}')
                record = editors.plan(self.home)["Code"]
                editors.apply(self.home, "Code", record)
                self.write(self.code, edited)
                editors.restore(self.home, "Code", record)
                self.assertEqual(self.code.read_bytes(), wanted)

    def test_restore_before_apply_and_retries_do_not_rewrite(self):
        self.write(self.cursor, b'{"workbench.colorTheme":"Dark"}')
        record = editors.plan(self.home)["Cursor"]
        before = self.cursor.stat().st_ino
        editors.restore(self.home, "Cursor", record)
        self.assertEqual(self.cursor.stat().st_ino, before)
        editors.apply(self.home, "Cursor", record)
        before = self.cursor.stat().st_ino
        editors.apply(self.home, "Cursor", record)
        self.assertEqual(self.cursor.stat().st_ino, before)
        editors.restore(self.home, "Cursor", record)
        before = self.cursor.stat().st_ino
        editors.restore(self.home, "Cursor", record)
        self.assertEqual(self.cursor.stat().st_ino, before)

    def test_user_theme_change_or_removal_wins(self):
        for edited in (b'{"workbench.colorTheme":"Manual"}', b'{}'):
            with self.subTest(edited=edited):
                self.write(self.cursor, b'{"workbench.colorTheme":"Dark"}')
                record = editors.plan(self.home)["Cursor"]
                editors.apply(self.home, "Cursor", record)
                self.write(self.cursor, edited)
                editors.restore(self.home, "Cursor", record)
                self.assertEqual(self.cursor.read_bytes(), edited)

    def test_apply_refuses_a_stale_theme_or_new_automatic_mode(self):
        for edited in (b'{"workbench.colorTheme":"Manual"}',
                       b'{"workbench.colorTheme":"Dark","window.autoDetectColorScheme":true}'):
            with self.subTest(edited=edited):
                self.write(self.cursor, b'{"workbench.colorTheme":"Dark"}')
                record = editors.plan(self.home)["Cursor"]
                self.write(self.cursor, edited)
                with self.assertRaises(ValueError):
                    editors.apply(self.home, "Cursor", record)
                self.assertEqual(self.cursor.read_bytes(), edited)

    def test_changed_file_during_staging_is_not_overwritten(self):
        self.write(self.cursor, b'{"workbench.colorTheme":"Dark"}')
        record = editors.plan(self.home)["Cursor"]
        edited = b'{"workbench.colorTheme":"Dark","x":1}'
        real_fsync = os.fsync

        def save_during_staging(descriptor):
            real_fsync(descriptor)
            self.cursor.write_bytes(edited)

        with patch("os.fsync", side_effect=save_during_staging), self.assertRaisesRegex(
                ValueError, "changed before replacement"):
            editors.apply(self.home, "Cursor", record)
        self.assertEqual(self.cursor.read_bytes(), edited)
        self.assertEqual(list(self.cursor.parent.iterdir()), [self.cursor])

    def test_invalid_documents_are_refused_without_exposing_settings(self):
        for raw in (b'{"private":"do-not-disclose", bad}', b'[]', b'{,}', b'{"x":[1,,]}',
                    b'{"private":{"x":1,"x":2}}', b'{"x": NaN}', b'{"x":"\xff"}',
                    b'{"workbench.colorTheme":null}',
                    b'{"workbench.colorTheme":"X", "workbench.color\\u0054heme":"Y"}'):
            with self.subTest(raw=raw):
                self.write(self.cursor, raw)
                with self.assertRaises(ValueError) as caught:
                    editors.plan(self.home)
                self.assertNotIn("do-not-disclose", str(caught.exception))
                self.assertEqual(self.cursor.read_bytes(), raw)

    def test_restore_refuses_invalid_document_and_can_retry(self):
        self.write(self.cursor, b'{"workbench.colorTheme":"Dark"}')
        record = editors.plan(self.home)["Cursor"]
        editors.apply(self.home, "Cursor", record)
        applied = self.cursor.read_bytes()
        invalid = applied[:-1] + b', "workbench.color\\u0054heme": "Manual"}'
        self.write(self.cursor, invalid)
        with self.assertRaises(ValueError):
            editors.restore(self.home, "Cursor", record)
        self.assertEqual(self.cursor.read_bytes(), invalid)
        self.write(self.cursor, applied)
        editors.restore(self.home, "Cursor", record)
        self.assertEqual(self.cursor.read_bytes(), b'{"workbench.colorTheme":"Dark"}')

    def test_symlinks_and_nonregular_settings_are_refused(self):
        target = self.home / "untouched.json"
        self.write(target, b'{}')
        self.cursor.parent.mkdir(parents=True)
        self.cursor.symlink_to(target)
        with self.assertRaises(ValueError):
            editors.plan(self.home)
        self.cursor.unlink()
        os.mkfifo(self.cursor)
        with self.assertRaises(ValueError):
            editors.plan(self.home)
        self.cursor.unlink()
        self.cursor.parent.rmdir()
        self.cursor.parent.symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(OSError) as caught:
            editors.plan(self.home)
        self.assertNotIn(str(self.home), str(caught.exception))
        self.assertEqual(target.read_bytes(), b'{}')

    def test_invalid_app_and_journal_records_never_write(self):
        self.write(self.cursor, b'{}')
        for app, record in [('../Cursor', {"original": None}), ([], {}), ("Cursor", {}),
                            ("Cursor", {"original": None, "path": str(self.code)}),
                            ("Cursor", {"original": '"D", "x":1'}),
                            ("Cursor", {"original": '"Cursor Light"'}),
                            ("Cursor", {"original": ["Dark"]})]:
            for action in (editors.apply, editors.restore):
                with self.subTest(app=app, record=record, action=action), self.assertRaises(ValueError):
                    action(self.home, app, record)
        self.assertEqual(self.cursor.read_bytes(), b'{}')
