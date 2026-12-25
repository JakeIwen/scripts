"""VideoService behaviour over a sample library."""
import json
import os
import threading
import unittest
from pathlib import Path
from unittest import mock

from pi.apps.video_library.config import RESUME_REWIND
from pi.apps.video_library.legacy_progress import ProgressStore
from pi.apps.video_library.service import VideoService
from pi.tests.media.video_library_support import (
    FakeClock,
    FakePlayer,
    FakeSonosVolume,
    MediaFixture,
    add_sample_library,
)


class VideoServiceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = MediaFixture()
        self.addCleanup(self.fixture.cleanup)
        self.library = add_sample_library(self.fixture)
        self.store = ProgressStore(":memory:")
        self.addCleanup(self.store.connection.close)
        self.player = FakePlayer()
        self.sonos = FakeSonosVolume()
        self.clock = FakeClock()
        self.service = VideoService(
            self.library,
            self.store,
            self.player,
            sonos=self.sonos,
            legacy_positions=str(self.fixture.root / "missing-legacy.txt"),
            clock=self.clock,
        )
        self.show = next(iter(self.library.shows.values()))
        self.episodes = self.show.episodes
        self.movie = next(
            item for item in self.library.items.values() if item.media_type == "movie"
        )

    def test_next_episode_prefers_most_recent_resume_then_first_unwatched(self):
        one, two, three = self.episodes
        self.store.record(
            one.key, position=1_000, duration=1_000, finished=True, updated=100
        )
        self.store.record(
            two.key, position=200, duration=1_000, finished=False, updated=200
        )
        self.store.record(
            three.key, position=100, duration=1_000, finished=False, updated=300
        )
        self.assertIs(self.service._next_episode(self.show, self.store.all()), three)

        self.store.record(three.key, finished=True, updated=400)
        self.assertIs(self.service._next_episode(self.show, self.store.all()), two)
        self.store.record(two.key, finished=True, updated=500)
        self.assertIs(self.service._next_episode(self.show, self.store.all()), one)

    def test_playing_show_resumes_with_rewind_and_queues_remaining_episodes(self):
        one, two, three = self.episodes
        self.store.record(
            one.key, position=1_000, duration=1_000, finished=True, updated=100
        )
        self.store.record(
            two.key, position=160, duration=1_000, finished=False, updated=200
        )
        result = self.service.play(show_id=self.show.id, subtitles="off")
        self.assertEqual(result["queued"], 2)
        call = self.player.launch_calls[-1]
        self.assertEqual(
            call["paths"], [os.path.realpath(two.path), os.path.realpath(three.path)]
        )
        self.assertEqual(call["position"], 160 - RESUME_REWIND)
        self.assertEqual(call["subtitles"], "off")
        self.assertEqual(self.store.get(two.key)["play_count"], 1)

        self.service.play(item_id=two.id, restart=True)
        self.assertEqual(self.player.launch_calls[-1]["position"], 0)
        self.assertEqual(self.store.get(two.key)["play_count"], 2)

    def test_shuffled_show_launches_only_the_selected_episode(self):
        selected = self.episodes[1]
        self.service.random = mock.Mock()
        self.service.random.choice.return_value = selected

        result = self.service.play(show_id=self.show.id, shuffle=True)
        self.assertEqual(result["queued"], 1)
        self.assertEqual(
            self.player.launch_calls[-1]["paths"],
            [os.path.realpath(selected.path)],
        )

    def test_sonos_volume_serializes_with_player_launch(self):
        launch_entered = threading.Event()
        allow_launch = threading.Event()
        volume_attempted_lock = threading.Event()
        volume_finished = threading.Event()
        errors = []

        class BlockingPlayer(FakePlayer):
            def launch(self, paths, *, position=0, subtitles="auto"):
                launch_entered.set()
                if not allow_launch.wait(2):
                    raise RuntimeError("test timed out waiting to release launch")
                return super().launch(
                    paths, position=position, subtitles=subtitles
                )

        class ObservedRLock:
            def __init__(self):
                self.lock = threading.RLock()

            def __enter__(self):
                if threading.current_thread().name == "sonos-volume-test":
                    volume_attempted_lock.set()
                self.lock.acquire()
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                self.lock.release()
                return False

        self.player = BlockingPlayer()
        self.service.player = self.player
        self.service.control_lock = ObservedRLock()

        def play():
            try:
                self.service.play(item_id=self.movie.id, restart=True)
            except Exception as exc:
                errors.append(exc)

        def set_volume():
            try:
                self.service.set_audio_volume(39)
            except Exception as exc:
                errors.append(exc)
            finally:
                volume_finished.set()

        play_thread = threading.Thread(target=play, name="video-play-test", daemon=True)
        volume_thread = threading.Thread(
            target=set_volume, name="sonos-volume-test", daemon=True
        )
        play_thread.start()
        try:
            self.assertTrue(launch_entered.wait(1), "play never entered launch")
            volume_thread.start()
            self.assertTrue(
                volume_attempted_lock.wait(1),
                "volume change did not attempt to acquire the playback lock",
            )
            self.assertFalse(volume_finished.is_set())
            self.assertEqual(self.sonos.volume_calls, [])
        finally:
            allow_launch.set()
            play_thread.join(2)
            if volume_thread.ident is not None:
                volume_thread.join(2)

        self.assertFalse(play_thread.is_alive())
        self.assertFalse(volume_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.sonos.volume_calls, [39])


    def test_offline_or_unknown_player_state_does_not_start_sonos_work(self):
        for available, state in (
            (False, "OFFLINE"),
            (True, "BUFFERING"),
        ):
            with self.subTest(available=available, state=state):
                player = FakePlayer()
                player.snapshot_value.update(available=available, state=state)
                player.action = mock.Mock(side_effect=RuntimeError("VLC unavailable"))
                service = VideoService(
                    self.library,
                    self.store,
                    player,
                    sonos=FakeSonosVolume(),
                    legacy_positions=str(self.fixture.root / "missing-legacy.txt"),
                    clock=self.clock,
                )

                with self.assertRaisesRegex(RuntimeError, "VLC unavailable"):
                    service.control_player("play")

                player.action.assert_called_once_with("play")


    def test_sleep_timer_expiry_waits_for_blocked_resume_then_pauses(self):
        resume_entered = threading.Event()
        allow_resume = threading.Event()
        expiry_attempted_lock = threading.Event()
        errors = []
        events = []

        class BlockingPlayer(FakePlayer):
            def action(self, name):
                if name == "play":
                    resume_entered.set()
                    if not allow_resume.wait(2):
                        raise RuntimeError("test timed out waiting to release VLC resume")
                events.append(f"action:{name}")
                super().action(name)

        class ObservedRLock:
            def __init__(self):
                self.lock = threading.RLock()

            def __enter__(self):
                if threading.current_thread().name == "sleep-expiry-test":
                    expiry_attempted_lock.set()
                self.lock.acquire()
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                self.lock.release()
                return False

        class OneIterationStopEvent:
            def __init__(self):
                self.calls = 0

            def wait(self, _timeout):
                self.calls += 1
                return self.calls > 1

        player = BlockingPlayer()
        player.snapshot_value.update(available=True, state="PAUSED")
        sonos = FakeSonosVolume(volume=61)
        original_set_volume = sonos.set_volume

        def record_volume(value):
            events.append(f"volume:{value}")
            return original_set_volume(value)

        sonos.set_volume = record_volume
        service = VideoService(
            self.library,
            self.store,
            player,
            sonos=sonos,
            legacy_positions=str(self.fixture.root / "missing-legacy.txt"),
            clock=self.clock,
        )
        service.control_lock = ObservedRLock()
        service.stop_event = OneIterationStopEvent()
        service.playback.sleep_deadline = self.clock() - 1

        def resume():
            try:
                service.control_player("play")
            except Exception as exc:
                errors.append(exc)

        resume_thread = threading.Thread(
            target=resume, name="video-resume-test", daemon=True
        )
        expiry_thread = threading.Thread(
            target=service._loop, name="sleep-expiry-test", daemon=True
        )
        resume_thread.start()
        try:
            self.assertTrue(resume_entered.wait(1), "resume never reached VLC")
            expiry_thread.start()
            self.assertTrue(
                expiry_attempted_lock.wait(1),
                "sleep expiry did not attempt to acquire the playback lock",
            )
            self.assertNotIn("pause", player.action_calls)
            self.assertIsNotNone(service.playback.sleep_deadline)
        finally:
            allow_resume.set()
            resume_thread.join(2)
            if expiry_thread.ident is not None:
                expiry_thread.join(2)

        self.assertFalse(resume_thread.is_alive())
        self.assertFalse(expiry_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(player.action_calls, ["play", "pause"])
        self.assertIsNone(service.playback.sleep_deadline)
        self.assertEqual(
            events,
            ["action:play", "action:pause"],
        )

    def test_manual_progress_override_survives_polling_until_explicit_play(self):
        self.player.snapshot_value = {
            "available": True,
            "state": "PAUSED",
            "path": self.movie.real_path,
            "position": 100.0,
            "duration": 1_000.0,
            "track_id": "/fake/track/movie",
            "can_seek": True,
        }
        self.store.record(
            self.movie.key,
            position=100,
            duration=1_000,
            finished=False,
            updated=100,
        )
        self.store.mark(self.movie.key, True)
        self.clock.advance(20)
        self.service.status()
        self.assertTrue(self.store.get(self.movie.key)["finished"])

        self.store.mark(self.movie.key, False)
        self.player.snapshot_value.update(position=960.0)
        self.clock.advance(20)
        self.service.status()
        self.assertFalse(self.store.get(self.movie.key)["finished"])

        self.service.play(item_id=self.movie.id, restart=True)
        self.player.snapshot_value.update(
            path=self.movie.real_path,
            position=980.0,
            duration=1_000.0,
            state="PLAYING",
        )
        self.clock.advance(20)
        self.service.status()
        self.assertTrue(self.store.get(self.movie.key)["finished"])

    def test_identical_paused_poll_does_not_refresh_database_updated_time(self):
        self.player.snapshot_value = {
            "available": True,
            "state": "PAUSED",
            "path": self.movie.real_path,
            "position": 300.0,
            "duration": 1_000.0,
            "track_id": "/fake/track/movie",
            "can_seek": True,
        }
        with mock.patch.object(
            self.store, "record", wraps=self.store.record
        ) as record:
            self.service.status()
            first_call_count = record.call_count
            first_updated = self.store.get(self.movie.key)["updated"]
            self.clock.advance(60)
            self.service.status()
            self.assertEqual(record.call_count, first_call_count)
        self.assertEqual(self.store.get(self.movie.key)["updated"], first_updated)

    def test_sleep_timer_stays_armed_when_pause_fails(self):
        class TwoPassStopEvent:
            def __init__(self):
                self.calls = 0

            def wait(self, _timeout):
                self.calls += 1
                return self.calls > 1

        deadline = self.clock() - 1
        self.service.playback.sleep_deadline = deadline
        self.service.stop_event = TwoPassStopEvent()
        with mock.patch.object(
            self.player, "action", side_effect=RuntimeError("pause unavailable")
        ) as action:
            self.service._loop()
        action.assert_called_once_with("pause")
        self.assertEqual(self.service.playback.sleep_deadline, deadline)
        self.assertEqual(self.service.last_error, "pause unavailable")

    def test_play_re_resolves_queue_and_passes_verified_real_paths(self):
        first = self.episodes[0]
        replacement = self.fixture.target("replacement-first-episode.mkv")
        Path(first.path).unlink()
        Path(first.path).symlink_to(replacement)

        result = self.service.play(item_id=first.id, restart=True)
        self.assertEqual(result["queued"], len(self.episodes))
        expected_paths = [os.path.realpath(item.path) for item in self.episodes]
        self.assertEqual(self.player.launch_calls[-1]["paths"], expected_paths)
        self.assertEqual(expected_paths[0], os.path.realpath(replacement))
        self.assertNotIn(first.path, expected_paths)

    def test_play_rejects_symlink_replaced_with_target_outside_selected_mount(self):
        outside = self.fixture.target("outside-replacement.mkv", outside=True)
        Path(self.movie.path).unlink()
        Path(self.movie.path).symlink_to(outside)

        with self.assertRaises(RuntimeError):
            self.service.play(item_id=self.movie.id, restart=True)
        self.assertEqual(self.player.launch_calls, [])

    def test_status_records_current_item_and_marks_near_credits_finished(self):
        episode = self.episodes[0]
        self.player.snapshot_value = {
            "available": True,
            "state": "PAUSED",
            "path": episode.real_path,
            "position": 950.0,
            "duration": 1_000.0,
            "track_id": "/fake/private/track",
            "volume": 0.75,
            "rate": 1.0,
            "can_fullscreen": True,
        }
        status = self.service.status()
        self.assertEqual(status["player"]["item"]["id"], episode.id)
        self.assertEqual(status["player"]["show_id"], self.show.id)
        self.assertNotIn("track_id", status["player"])
        self.assertNotIn("volume", status["player"])
        self.assertEqual(
            status["audio"],
            {
                "available": True,
                "volume": 47,
                "muted": False,
                "device": "vonRear",
                "vlc_fixed": 100,
            },
        )
        self.assertTrue(self.store.get(episode.key)["finished"])

    def test_status_reports_sonos_failure_without_exposing_vlc_volume(self):
        self.player.snapshot_value.update(available=True, volume=0.33)
        self.sonos.snapshot_value = {
            "available": False,
            "volume": None,
            "muted": None,
            "device": None,
            "error": "rear Sonos pair unavailable",
        }

        status = self.service.status()

        self.assertFalse(status["audio"]["available"])
        self.assertIsNone(status["audio"]["volume"])
        self.assertEqual(status["audio"]["vlc_fixed"], 100)
        self.assertTrue(status["audio"]["error"])
        self.assertNotIn("volume", status["player"])

    def test_library_payload_exposes_continue_up_next_and_no_filesystem_paths(self):
        one, two, _three = self.episodes
        self.store.record(
            one.key, position=1_000, duration=1_000, finished=True, updated=100
        )
        self.store.record(
            two.key, position=220, duration=1_000, finished=False, updated=200
        )
        self.store.record(
            self.movie.key,
            position=400,
            duration=2_000,
            finished=False,
            updated=300,
        )
        payload = self.service.library_payload()
        self.assertEqual(
            [item["id"] for item in payload["continue"][:2]],
            [self.movie.id, two.id],
        )
        self.assertEqual(payload["up_next"][0]["id"], self.show.id)
        self.assertEqual(payload["up_next"][0]["next"]["id"], two.id)
        self.assertEqual(payload["up_next"][0]["watched"], 1)
        serialized = json.dumps(payload)
        self.assertNotIn(str(self.fixture.mount), serialized)
        self.assertNotIn("real_path", serialized)
        self.assertNotIn("rel_path", serialized)

    def test_search_finds_fuzzy_show_exact_episode_and_movie(self):
        fuzzy = self.service.search("galaxi qust")
        self.assertIn(self.show.id, {result["id"] for result in fuzzy})
        episode_matches = self.service.search("mutiny")
        self.assertIn(self.episodes[1].id, {result["id"] for result in episode_matches})
        movie_matches = self.service.search("dune part two")
        self.assertEqual(movie_matches[0]["id"], self.movie.id)
        self.assertEqual(self.service.search("   "), [])

    def test_sleep_timer_has_bounds_and_reports_remaining_time(self):
        with self.assertRaises(ValueError):
            self.service.set_sleep_timer(-1)
        with self.assertRaises(ValueError):
            self.service.set_sleep_timer(481)
        self.service.set_sleep_timer(30)
        self.clock.advance(125)
        status = self.service.status()["sleep_timer"]
        self.assertTrue(status["active"])
        self.assertEqual(status["remaining"], 1_675)
        self.service.set_sleep_timer(0)
        self.assertFalse(self.service.status()["sleep_timer"]["active"])


if __name__ == "__main__":
    unittest.main()
