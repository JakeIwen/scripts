"""Media name parsing and the library index."""
import os
import unittest
from pathlib import Path
from unittest import mock

from pi.apps.video_library import library as library_module
from pi.apps.video_library.legacy_progress import ProgressStore
from pi.apps.video_library.library import MediaLibrary
from pi.apps.video_library.media_models import LibrarySource
from pi.apps.video_library.naming import parse_candidate, stable_id
from pi.apps.video_library.service import VideoService
from pi.tests.media.video_library_support import (
    FakePlayer,
    FakeSonosVolume,
    MediaFixture,
)


class MediaParsingAndIndexTests(unittest.TestCase):
    def setUp(self):
        self.fixture = MediaFixture()
        self.addCleanup(self.fixture.cleanup)

    def test_parse_candidate_understands_episode_movie_year_and_fallback_code(self):
        episode_path = self.fixture.target("Galaxy.Quest.S02E03.The.Mutiny.mkv")
        episode = parse_candidate(
            "TV",
            "TV/Galaxy Quest/Galaxy.Quest.S02E03.The.Mutiny.mkv",
            str(self.fixture.index / "TV/Galaxy Quest/Galaxy.Quest.S02E03.The.Mutiny.mkv"),
            str(episode_path),
            "movingparts",
        )
        self.assertEqual(episode.media_type, "episode")
        self.assertEqual(episode.series, "Galaxy Quest")
        self.assertEqual((episode.season, episode.episode), (2, 3))
        self.assertEqual(episode.episode_code, "S02E03")
        self.assertEqual(episode.episode_title, "The Mutiny")
        self.assertEqual(
            episode.rel_path,
            "/TV/Galaxy Quest/Galaxy.Quest.S02E03.The.Mutiny.mkv",
        )

        fallback_path = self.fixture.target("Galaxy.Quest.304.mkv")
        fallback = parse_candidate(
            "TV",
            "TV/Galaxy Quest/Galaxy.Quest.304.mkv",
            str(self.fixture.index / "TV/Galaxy Quest/Galaxy.Quest.304.mkv"),
            str(fallback_path),
            "movingparts",
        )
        self.assertEqual(fallback.series, "Galaxy Quest")
        self.assertEqual((fallback.season, fallback.episode), (3, 4))

        movie_path = self.fixture.target("Dune.Part.Two.2024.mkv")
        movie = parse_candidate(
            "Movies",
            "Movies/Dune.Part.Two.2024.mkv",
            str(self.fixture.index / "Movies/Dune.Part.Two.2024.mkv"),
            str(movie_path),
            "movingparts",
        )
        self.assertEqual(movie.media_type, "movie")
        self.assertEqual(movie.title, "Dune Part Two")
        self.assertEqual(movie.year, 2024)

    def test_part_number_is_episode_only_in_episode_contexts(self):
        cases = (
            ("Movies", "Movies/Foo.Part.2.2024.mkv", "movie", None, 2024),
            ("TV", "TV/Foo/Foo.Part.2.mkv", "episode", 2, None),
        )
        for category, relative, media_type, episode, year in cases:
            with self.subTest(category=category):
                target = self.fixture.target(Path(relative).name)
                item = parse_candidate(
                    category,
                    relative,
                    str(self.fixture.index / relative),
                    str(target),
                    "movingparts",
                )
                self.assertEqual(item.media_type, media_type)
                self.assertEqual(item.episode, episode)
                self.assertEqual(item.year, year)
                if media_type == "movie":
                    self.assertEqual(item.title, "Foo Part 2")
                    self.assertIsNone(item.series)
                else:
                    self.assertEqual((item.season, item.episode), (1, 2))

    def test_e_only_tv_alias_uses_real_target_season_and_first_episode(self):
        target = (
            self.fixture.media
            / "Example Show"
            / "S02"
            / "Example.Show.E07E08.Double.Feature.mkv"
        )
        target.parent.mkdir(parents=True)
        target.write_bytes(b"fake video")
        item = parse_candidate(
            "TV",
            "TV/Example Show/Example.Show.E07E08.Double.Feature.mkv",
            str(
                self.fixture.index
                / "TV/Example Show/Example.Show.E07E08.Double.Feature.mkv"
            ),
            str(target),
            "movingparts",
        )
        self.assertEqual(item.media_type, "episode")
        self.assertEqual(item.series, "Example Show")
        self.assertEqual((item.season, item.episode), (2, 7))
        self.assertEqual(item.episode_code, "S02E07")
        self.assertEqual(
            item.id,
            stable_id("episode:tv:example show:s2:e7"),
        )

    def test_hash_tv_alias_prefers_verified_real_parent_episode_code(self):
        hash_name = "deadbeef-304-cafe-720-feed.mkv"
        target = (
            self.fixture.media
            / "Example Show"
            / "S08E06"
            / "Example.Show.S08E06.Release.mkv"
        )
        target.parent.mkdir(parents=True)
        target.write_bytes(b"fake video")
        item = parse_candidate(
            "TV",
            f"TV/Example Show/{hash_name}",
            str(self.fixture.index / "TV" / "Example Show" / hash_name),
            str(target),
            "movingparts",
            library_root=str(self.fixture.mount),
        )
        self.assertEqual(item.media_type, "episode")
        self.assertEqual(item.series, "Example Show")
        self.assertEqual((item.season, item.episode), (8, 6))
        self.assertEqual(item.episode_code, "S08E06")
        self.assertEqual(
            item.id,
            stable_id("episode:tv:example show:s8:e6"),
        )

    def test_anchored_three_digit_fallback_does_not_decode_hash_internals(self):
        numbered_target = (
            self.fixture.media / "SeaLab_2021" / "407_Butchslap.mkv"
        )
        numbered_target.parent.mkdir(parents=True)
        numbered_target.write_bytes(b"fake video")
        numbered = parse_candidate(
            "TV",
            "TV/SeaLab_2021/407_Butchslap.mkv",
            str(self.fixture.index / "TV/SeaLab_2021/407_Butchslap.mkv"),
            str(numbered_target),
            "movingparts",
        )
        self.assertEqual(numbered.series, "SeaLab 2021")
        self.assertEqual((numbered.season, numbered.episode), (4, 7))
        self.assertEqual(numbered.episode_code, "S04E07")

        hash_name = "deadbeef-304-cafe-720-feed.mkv"
        hash_target = self.fixture.media / "SeaLab_2021" / "unsorted" / hash_name
        hash_target.parent.mkdir(parents=True)
        hash_target.write_bytes(b"fake video")
        unnumbered = parse_candidate(
            "TV",
            f"TV/SeaLab_2021/{hash_name}",
            str(self.fixture.index / "TV" / "SeaLab_2021" / hash_name),
            str(hash_target),
            "movingparts",
        )
        self.assertEqual(unnumbered.series, "SeaLab 2021")
        self.assertIsNone(unnumbered.season)
        self.assertIsNone(unnumbered.episode)
        self.assertIsNone(unnumbered.episode_code)
        self.assertNotEqual(
            unnumbered.id,
            stable_id("episode:tv:sealab:s3:e4"),
        )

    def test_scan_does_not_use_episode_code_above_configured_mount_root(self):
        mount = self.fixture.root / "S05E82" / "movingparts"
        index = mount / "links"
        target = mount / "torrent" / "Example Show" / "Episode Without Code.mkv"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"fake video")
        link = index / "TV" / "Example Show" / target.name
        link.parent.mkdir(parents=True)
        link.symlink_to(target)

        library = MediaLibrary(
            [LibrarySource("movingparts", str(mount), str(index))],
            mount_check=lambda path: path == str(mount),
        )
        self.assertTrue(library.scan())
        item = next(iter(library.items.values()))
        self.assertEqual((item.season, item.episode), (None, None))

    def test_parent_episode_code_at_library_root_is_excluded(self):
        mount = self.fixture.root / "S05E82"
        target = mount / "torrent" / "Example Show" / "Episode Without Code.mkv"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"fake video")
        item = parse_candidate(
            "TV",
            "TV/Example Show/Episode Without Code.mkv",
            str(self.fixture.index / "TV/Example Show/Episode Without Code.mkv"),
            str(target),
            "movingparts",
            library_root=str(mount),
        )
        self.assertIsNone(item.season)
        self.assertIsNone(item.episode)

    def test_tv_episode_alias_precedence_beats_part_suffix(self):
        target = (
            self.fixture.media
            / "Example Show"
            / "S02"
            / "Example.Show.S02E07.Release.mkv"
        )
        target.parent.mkdir(parents=True)
        target.write_bytes(b"fake video")
        cases = (
            ("E07_Title_Part_1.mkv", 2, 7),
            ("Example_Show_03_Title_Part_1.mkv", 1, 3),
        )
        for basename, season, episode in cases:
            with self.subTest(basename=basename):
                item = parse_candidate(
                    "TV",
                    f"TV/Example_Show/{basename}",
                    str(self.fixture.index / "TV" / "Example_Show" / basename),
                    str(target),
                    "movingparts",
                )
                self.assertEqual(item.media_type, "episode")
                self.assertEqual((item.season, item.episode), (season, episode))
                self.assertEqual(item.series_kind, "tv")

    def test_tv_and_documentary_series_with_same_name_remain_distinct(self):
        self.fixture.link(
            "TV", "Yellowstone/Yellowstone.S01E01.Daybreak.mkv"
        )
        self.fixture.link(
            "Documentaries", "Yellowstone.S01E01.National.Park.mkv"
        )
        library = self.fixture.library()
        self.assertTrue(library.scan())
        items, shows = library.snapshot()
        self.assertEqual(len(items), 2)
        self.assertEqual(len(shows), 2)
        self.assertEqual(
            {item.id for item in items},
            {
                stable_id("episode:tv:yellowstone:s1:e1"),
                stable_id("episode:documentary:yellowstone:s1:e1"),
            },
        )
        self.assertEqual(
            {show.id for show in shows},
            {
                stable_id("show:tv:yellowstone"),
                stable_id("show:documentary:yellowstone"),
            },
        )
        self.assertEqual(
            {item.series_kind for item in items}, {"tv", "documentary"}
        )

    def test_feature_year_can_precede_edition_text_without_eating_year_title(self):
        cases = (
            (
                "Movies/Blade.Runner.1982.Final.Cut.mkv",
                "Blade Runner Final Cut",
                1982,
            ),
            ("Movies/1917.mkv", "1917", None),
            (
                "Movies/1917.2019.Awards.Edition.mkv",
                "1917 Awards Edition",
                2019,
            ),
        )
        for relative, title, year in cases:
            with self.subTest(relative=relative):
                target = self.fixture.target(Path(relative).name)
                item = parse_candidate(
                    "Movies",
                    relative,
                    str(self.fixture.index / relative),
                    str(target),
                    "movingparts",
                )
                self.assertEqual(item.media_type, "movie")
                self.assertEqual(item.title, title)
                self.assertEqual(item.year, year)

    def test_scan_deduplicates_new_aliases_and_builds_natural_show_order(self):
        episode_two = self.fixture.target("Galaxy.Quest.S01E02.The.Mutiny.mkv")
        self.fixture.link(
            "TV",
            "Galaxy Quest/Galaxy.Quest.S01E02.The.Mutiny.mkv",
            target=episode_two,
        )
        self.fixture.link(
            "New",
            "Galaxy.Quest.S01E02.The.Mutiny.mkv",
            target=episode_two,
        )
        self.fixture.link("TV", "Galaxy Quest/Galaxy.Quest.S01E10.Finale.mkv")
        self.fixture.link("TV", "Galaxy Quest/Galaxy.Quest.S01E01.Pilot.mkv")

        movie_target = self.fixture.target("Dune.Part.Two.2024.mkv")
        movie_link, _ = self.fixture.link(
            "Movies", "Dune.Part.Two.2024.mkv", target=movie_target
        )
        self.fixture.link("New", "Dune.Part.Two.2024.mkv", target=movie_target)
        self.fixture.link("Documentaries", "Free.Solo.2018.mkv")

        library = self.fixture.library()
        self.assertTrue(library.scan())
        items, shows = library.snapshot()
        self.assertEqual(len(items), 5)
        self.assertEqual(len(shows), 1)

        show = shows[0]
        self.assertEqual(show.name, "Galaxy Quest")
        self.assertEqual(
            [(item.season, item.episode) for item in show.episodes],
            [(1, 1), (1, 2), (1, 10)],
        )
        episode = next(item for item in items if item.episode == 2)
        self.assertEqual(episode.categories, {"TV", "New"})
        self.assertEqual(len(episode.aliases), 2)
        self.assertTrue(episode.path.startswith(str(self.fixture.index / "TV")))

        movie = next(item for item in items if item.title == "Dune Part Two")
        self.assertEqual(movie.categories, {"Movies", "New"})
        self.assertEqual(movie.path, str(movie_link))
        self.assertTrue(movie.new)
        documentary = next(item for item in items if item.title == "Free Solo")
        self.assertEqual(documentary.media_type, "documentary")

    def test_deduplicated_episode_maps_every_distinct_real_copy(self):
        primary_target = self.fixture.target("primary-episode.mkv")
        alternate_target = self.fixture.target("alternate-episode.mkv")
        primary_link, _ = self.fixture.link(
            "TV",
            "Example Show/Example.Show.S01E01.Pilot.mkv",
            target=primary_target,
        )
        alternate_link, _ = self.fixture.link(
            "New",
            "Example.Show.S01E01.Pilot.Alternate.mkv",
            target=alternate_target,
        )

        library = self.fixture.library()
        self.assertTrue(library.scan())
        items, shows = library.snapshot()
        self.assertEqual(len(items), 1)
        self.assertEqual(len(shows), 1)
        item = items[0]
        self.assertEqual((item.season, item.episode), (1, 1))
        self.assertEqual(item.categories, {"TV", "New"})
        self.assertEqual(len(item.aliases), 2)
        for path in (
            primary_link,
            alternate_link,
            primary_target,
            alternate_target,
        ):
            with self.subTest(path=path):
                self.assertIs(library.item_for_path(str(path)), item)

    def test_canonical_series_merges_article_and_year_folder_variants(self):
        first_target = self.fixture.target(
            "The_Last_of_Us_S01E01_When_Youre_Lost_in_the_Darkness.mkv"
        )
        self.fixture.link(
            "TV",
            "The_Last_of_Us/The_Last_of_Us_S01E01_When_Youre_Lost_in_the_Darkness.mkv",
            target=first_target,
        )
        self.fixture.link(
            "TV",
            "The_Last_of_Us_2023/The_Last_of_Us_2023_S01E01_When_Youre_Lost_in_the_Darkness.mkv",
            target=first_target,
        )
        self.fixture.link(
            "TV", "Last_of_Us/Last_of_Us_S01E02_Infected.mkv"
        )

        library = self.fixture.library()
        self.assertTrue(library.scan())
        items, shows = library.snapshot()
        self.assertEqual(len(items), 2)
        self.assertEqual(len(shows), 1)
        show = shows[0]
        self.assertEqual(show.id, stable_id("show:tv:last of us"))
        self.assertEqual(
            [(item.season, item.episode) for item in show.episodes], [(1, 1), (1, 2)]
        )
        first = show.episodes[0]
        self.assertEqual(
            first.id, stable_id("episode:tv:last of us:s1:e1")
        )
        self.assertEqual(len(first.aliases), 2)
        store = ProgressStore(":memory:")
        self.addCleanup(store.connection.close)
        service = VideoService(
            library, store, FakePlayer(), sonos=FakeSonosVolume()
        )
        for episode in show.episodes:
            self.assertIs(service.show_for_item(episode), show)

    def test_scan_accepts_only_safe_video_symlinks_inside_the_selected_mount(self):
        good, _ = self.fixture.link("Movies", "Good.Movie.2020.mkv")
        self.fixture.link("Movies", "Outside.Movie.2021.mkv", outside=True)
        self.fixture.link("Movies", "Notes.txt")
        broken = self.fixture.index / "Movies" / "Broken.Movie.2022.mkv"
        broken.symlink_to(self.fixture.media / "missing.mkv")
        regular = self.fixture.index / "Movies" / "Regular.Movie.2023.mkv"
        regular.write_bytes(b"not a link")
        hidden_target = self.fixture.target("Hidden.Movie.2024.mkv")
        (self.fixture.index / "Movies" / ".Hidden.Movie.2024.mkv").symlink_to(
            hidden_target
        )

        library = self.fixture.library()
        self.assertTrue(library.scan())
        items, _shows = library.snapshot()
        self.assertEqual([item.title for item in items], ["Good Movie"])
        self.assertIs(library.item_for_path(str(good)), items[0])
        self.assertIs(library.item_for_path(os.path.realpath(good)), items[0])

    def test_mount_check_fails_closed_before_reading_an_index(self):
        source = LibrarySource(
            "movingparts", str(self.fixture.mount), str(self.fixture.index)
        )
        checked = []
        library = MediaLibrary(
            [source], mount_check=lambda path: checked.append(path) or False
        )
        with mock.patch.object(
            library_module.os.path,
            "isdir",
            side_effect=AssertionError("index must not be probed on an unmounted source"),
        ):
            self.assertFalse(library.scan())
        self.assertEqual(checked, [str(self.fixture.mount)])
        self.assertFalse(library.available)
        self.assertIsNone(library.source)
        self.assertTrue(library.error)

    def test_unavailable_primary_source_can_fall_back_only_to_a_verified_mount(self):
        backup_mount = self.fixture.root / "bigboi"
        backup_index = backup_mount / "mp_backup" / "links"
        backup_media = backup_mount / "mp_backup" / "torrent"
        backup_media.mkdir(parents=True)
        (backup_index / "Movies").mkdir(parents=True)
        target = backup_media / "Backup.Movie.2019.mkv"
        target.write_bytes(b"fake video")
        (backup_index / "Movies" / target.name).symlink_to(target)
        sources = (
            LibrarySource(
                "movingparts", str(self.fixture.mount), str(self.fixture.index)
            ),
            LibrarySource("bigboi", str(backup_mount), str(backup_index)),
        )
        library = MediaLibrary(
            sources, mount_check=lambda path: path == str(backup_mount)
        )
        self.assertTrue(library.scan())
        self.assertEqual(library.source.name, "bigboi")
        self.assertEqual([item.title for item in library.items.values()], ["Backup Movie"])

    def test_failed_rescan_after_mount_loss_blocks_stale_index_playback(self):
        self.fixture.link("Movies", "Primer.2004.mkv")
        mounted = {"value": True}
        library = MediaLibrary(
            [
                LibrarySource(
                    "movingparts", str(self.fixture.mount), str(self.fixture.index)
                )
            ],
            mount_check=lambda _path: mounted["value"],
        )
        self.assertTrue(library.scan())
        item = next(iter(library.items.values()))
        mounted["value"] = False
        self.assertFalse(library.scan())
        player = FakePlayer()
        store = ProgressStore(":memory:")
        self.addCleanup(store.connection.close)
        service = VideoService(
            library,
            store,
            player,
            sonos=FakeSonosVolume(),
            legacy_positions=str(self.fixture.root / "missing-legacy.txt"),
        )
        with self.assertRaises(RuntimeError):
            service.play(item_id=item.id)
        self.assertEqual(player.launch_calls, [])


if __name__ == "__main__":
    unittest.main()
