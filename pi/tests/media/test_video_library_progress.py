"""Playback progress storage and the legacy import."""
import os
import unittest

from pi.apps.video_library.legacy_progress import ProgressStore
from pi.apps.video_library.media_models import public_progress
from pi.apps.video_library.service import VideoService
from pi.tests.media.video_library_support import (
    FakePlayer,
    FakeSonosVolume,
    MediaFixture,
)


class ProgressAndLegacyImportTests(unittest.TestCase):
    def setUp(self):
        self.store = ProgressStore(":memory:")
        self.addCleanup(self.store.connection.close)

    def test_progress_store_merges_fields_marks_and_clears(self):
        first = self.store.record(
            "feature:test:2024",
            position=125.5,
            duration=1_000,
            title="Test",
            rel_path="/Movies/Test.2024.mkv",
            updated=100,
            increment_play=True,
        )
        self.assertEqual(first["play_count"], 1)
        merged = self.store.record(
            "feature:test:2024", position=150, updated=200, increment_play=True
        )
        self.assertEqual(merged["duration"], 1_000)
        self.assertEqual(merged["title"], "Test")
        self.assertEqual(merged["play_count"], 2)
        untouched = self.store.record(
            "feature:test:2024", position=999, only_if_absent=True
        )
        self.assertEqual(untouched["position"], 150)

        watched = self.store.mark("feature:test:2024", True)
        self.assertEqual(watched["position"], 1_000)
        self.assertEqual(watched["finished"], 1)
        public = public_progress(watched)
        self.assertEqual(public["fraction"], 1.0)
        self.assertTrue(public["finished"])
        self.assertTrue(self.store.clear("feature:test:2024"))
        self.assertFalse(self.store.clear("feature:test:2024"))

    def test_legacy_import_uses_latest_matching_line_and_is_idempotent(self):
        fixture = MediaFixture()
        self.addCleanup(fixture.cleanup)
        fixture.link("Movies", "Primer.2004.mkv")
        library = fixture.library()
        self.assertTrue(library.scan())
        item = next(iter(library.items.values()))
        legacy = fixture.root / "vlc-positions.txt"
        legacy.write_text(
            "bad line\n"
            f"{item.rel_path} 60000000 0:01:00\n"
            "/Movies/Unknown.2000.mkv 90000000 0:01:30\n"
            f"{item.rel_path} 245000000 0:04:05\n",
            encoding="utf-8",
        )
        os.utime(legacy, (1_700_000_123, 1_700_000_123))
        service = VideoService(
            library,
            self.store,
            FakePlayer(),
            sonos=FakeSonosVolume(),
            legacy_positions=str(legacy),
        )
        self.assertGreaterEqual(service.import_legacy_positions(), 1)
        progress = self.store.get(item.key)
        self.assertEqual(progress["position"], 245.0)
        self.assertEqual(progress["title"], "Primer")
        self.assertEqual(progress["rel_path"], "/Movies/Primer.2004.mkv")
        self.assertEqual(service.import_legacy_positions(), 0)

    def test_legacy_import_does_not_replace_existing_database_progress(self):
        fixture = MediaFixture()
        self.addCleanup(fixture.cleanup)
        fixture.link("Movies", "Primer.2004.mkv")
        library = fixture.library()
        self.assertTrue(library.scan())
        item = next(iter(library.items.values()))
        self.store.record(item.key, position=500, updated=2_000, title=item.title)
        legacy = fixture.root / "vlc-positions.txt"
        legacy.write_text(
            f"{item.rel_path} 100000000 0:01:40\n", encoding="utf-8"
        )
        service = VideoService(
            library,
            self.store,
            FakePlayer(),
            sonos=FakeSonosVolume(),
            legacy_positions=str(legacy),
        )
        service.import_legacy_positions()
        self.assertEqual(self.store.get(item.key)["position"], 500)


if __name__ == "__main__":
    unittest.main()
