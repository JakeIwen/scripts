"""The video library's HTTP API routes."""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from pi.apps.video_library import routes
from pi.apps.video_library.legacy_progress import ProgressStore
from pi.apps.video_library.service import VideoService
from pi.tests.media.video_library_support import (
    FakeClock,
    FakePlayer,
    FakeSonosVolume,
    MediaFixture,
    add_sample_library,
)


class ApiRouteTests(unittest.TestCase):
    def setUp(self):
        self.fixture = MediaFixture()
        self.addCleanup(self.fixture.cleanup)
        self.library = add_sample_library(self.fixture)
        self.store = ProgressStore(":memory:")
        self.addCleanup(self.store.connection.close)
        self.player = FakePlayer()
        self.sonos = FakeSonosVolume()
        self.service = VideoService(
            self.library,
            self.store,
            self.player,
            sonos=self.sonos,
            legacy_positions=str(self.fixture.root / "missing-legacy.txt"),
        )
        self.active_service_patch = mock.patch.object(
            routes, "active_service", return_value=self.service
        )
        self.active_service_patch.start()
        self.addCleanup(self.active_service_patch.stop)
        routes.app.config.update(TESTING=True)
        self.client = routes.app.test_client()
        self.item = next(
            item for item in self.library.items.values() if item.media_type == "movie"
        )

    def post(self, endpoint, data=None, **kwargs):
        return self.client.post(f"/api/{endpoint}", data=data or {}, **kwargs)

    def test_play_routes_accept_opaque_ids_but_never_client_paths(self):
        forged_path = "/etc/passwd"
        missing_id = self.post("play", {"path": forged_path})
        self.assertEqual(missing_id.status_code, 400)
        self.assertEqual(self.player.launch_calls, [])

        path_as_id = self.post("play", {"item": self.item.path})
        self.assertEqual(path_as_id.status_code, 404)
        self.assertEqual(self.player.launch_calls, [])

        traversal = self.post("play", {"item": "../../etc/passwd"})
        self.assertEqual(traversal.status_code, 404)
        self.assertEqual(self.player.launch_calls, [])

        valid = self.post(
            "play", {"item": self.item.id, "path": forged_path, "subtitles": "auto"}
        )
        self.assertEqual(valid.status_code, 200)
        self.assertEqual(
            self.player.launch_calls[-1]["paths"], [os.path.realpath(self.item.path)]
        )
        valid_payload = valid.get_json()
        serialized = json.dumps(valid_payload)
        self.assertNotIn(forged_path, serialized)
        self.assertNotIn(self.item.real_path, serialized)
        self.assertNotIn(Path(self.item.real_path).as_uri(), serialized)
        response_player = valid_payload.get("player") or {}
        for private_field in ("path", "url", "track_id", "volume"):
            self.assertNotIn(private_field, response_player)

        unknown_progress = self.post(
            "progress", {"item": forged_path, "action": "watched"}
        )
        self.assertEqual(unknown_progress.status_code, 404)
        encoded_show_path = self.client.get("/api/shows/%2Fetc%2Fpasswd")
        self.assertEqual(encoded_show_path.status_code, 404)

    def test_surprise_response_does_not_expose_raw_player_fields(self):
        self.service.random = mock.Mock()
        self.service.random.choice.return_value = self.item

        response = self.post("surprise", {"type": "movie", "subtitles": "auto"})

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        serialized = json.dumps(payload)
        self.assertNotIn(self.item.real_path, serialized)
        self.assertNotIn(Path(self.item.real_path).as_uri(), serialized)
        response_player = payload.get("player") or {}
        for private_field in ("path", "url", "track_id", "volume"):
            self.assertNotIn(private_field, response_player)

    def test_csrf_rejects_cross_origin_and_requires_header_for_browser_origin(self):
        base_url = "http://vanpi:8789"
        cross_origin = self.post(
            "control",
            {"action": "toggle"},
            base_url=base_url,
            headers={"Origin": "https://evil.example", "X-Van-Video": "1"},
        )
        self.assertEqual(cross_origin.status_code, 403)
        self.assertEqual(self.player.action_calls, [])

        missing_header = self.post(
            "control",
            {"action": "toggle"},
            base_url=base_url,
            headers={"Origin": base_url},
        )
        self.assertEqual(missing_header.status_code, 403)
        self.assertEqual(self.player.action_calls, [])

        bad_referer = self.post(
            "control",
            {"action": "toggle"},
            base_url=base_url,
            headers={"Referer": "https://evil.example/player"},
        )
        self.assertEqual(bad_referer.status_code, 403)
        self.assertEqual(self.player.action_calls, [])

        same_origin = self.post(
            "control",
            {"action": "toggle"},
            base_url=base_url,
            headers={"Origin": base_url, "X-Van-Video": "1"},
        )
        self.assertEqual(same_origin.status_code, 200)
        cli_style = self.post("control", {"action": "pause"}, base_url=base_url)
        self.assertEqual(cli_style.status_code, 200)
        self.assertEqual(self.player.action_calls, ["toggle", "pause"])


    def test_control_action_allowlist_bookmarks_navigation_and_quits_on_stop(self):
        invalid = self.post("control", {"action": "Quit; rm -rf /"})
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(self.player.action_calls, [])

        with mock.patch.object(self.service, "bookmark") as bookmark:
            for action in ("next", "previous", "stop"):
                response = self.post("control", {"action": action})
                self.assertEqual(response.status_code, 200)
            self.assertEqual(bookmark.call_count, 3)
        self.assertEqual(self.player.action_calls, ["next", "previous", "stop"])
        self.assertEqual(self.player.quit_calls, 1)

    def test_seek_rejects_invalid_nonfinite_and_out_of_range_values(self):
        for value in ("", "nan", "inf", "3600.01", "-3600.01"):
            with self.subTest(value=value):
                before = list(self.player.seek_calls)
                response = self.post("seek", {"seconds": value})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.player.seek_calls, before)
        for value in ("-3600", "-20", "0", "20", "3600"):
            with self.subTest(value=value):
                response = self.post("seek", {"seconds": value})
                self.assertEqual(response.status_code, 200)
        self.assertEqual(self.player.seek_calls, [-3600.0, -20.0, 0.0, 20.0, 3600.0])

    def test_absolute_position_is_bounded_by_current_seekable_track_duration(self):
        self.player.snapshot_value = {
            "available": True,
            "state": "PAUSED",
            "path": self.item.real_path,
            "position": 20.0,
            "duration": 100.0,
            "track_id": "/fake/track/current",
            "can_seek": True,
        }
        for position in ("0", "42.5", "100"):
            with self.subTest(position=position):
                response = self.post("position", {"position": position})
                self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.player.position_calls,
            [
                ("/fake/track/current", 0.0),
                ("/fake/track/current", 42.5),
                ("/fake/track/current", 100.0),
            ],
        )

        for position in ("", "nan", "inf", "-0.01", "100.01"):
            with self.subTest(position=position):
                before = list(self.player.position_calls)
                response = self.post("position", {"position": position})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.player.position_calls, before)

    def test_absolute_position_rejects_missing_or_unseekable_current_track(self):
        unavailable_states = (
            {
                "available": False,
                "state": "OFFLINE",
                "position": 0,
                "duration": 0,
            },
            {
                "available": True,
                "state": "PAUSED",
                "track_id": None,
                "position": 10,
                "duration": 100,
                "can_seek": True,
            },
            {
                "available": True,
                "state": "PAUSED",
                "track_id": "/fake/track/current",
                "position": 10,
                "duration": 100,
                "can_seek": False,
            },
            {
                "available": True,
                "state": "PAUSED",
                "track_id": "/fake/track/current",
                "position": 0,
                "duration": 0,
                "can_seek": True,
            },
            {
                "available": True,
                "state": "PAUSED",
                "track_id": "/fake/track/current",
                "position": 0,
                "duration": float("nan"),
                "can_seek": True,
            },
            {
                "available": True,
                "state": "PAUSED",
                "track_id": "/fake/track/current",
                "position": 0,
                "duration": float("inf"),
                "can_seek": True,
            },
        )
        for snapshot in unavailable_states:
            with self.subTest(snapshot=snapshot):
                self.player.snapshot_value = snapshot
                response = self.post("position", {"position": "20"})
                self.assertIn(response.status_code, (400, 409))
        self.assertEqual(self.player.position_calls, [])

    def test_volume_route_controls_sonos_only_and_requires_integer_0_to_100(self):
        for value in ("", "nan", "-1", "47.5", "101"):
            with self.subTest(value=value):
                response = self.post("volume", {"value": value})
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.sonos.volume_calls, [])
        self.assertEqual(self.player.volume_calls, [])

        low_volume = self.post("volume", {"value": "0"})
        high_volume = self.post("volume", {"value": "100"})
        self.assertEqual(low_volume.status_code, 200)
        self.assertEqual(high_volume.status_code, 200)
        self.assertEqual(low_volume.get_json()["volume"], 0)
        self.assertEqual(high_volume.get_json()["volume"], 100)
        self.assertEqual(self.sonos.volume_calls, [0, 100])
        self.assertEqual(self.player.volume_calls, [])

    def test_sonos_volume_failure_never_falls_back_to_vlc(self):
        self.sonos.set_volume = mock.Mock(side_effect=RuntimeError("UPnP unavailable"))
        response = self.post("volume", {"value": "47"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(self.player.volume_calls, [])


    def test_rate_rejects_nonfinite_and_out_of_range_values(self):
        for value in ("", "nan", "inf", "0.49", "2.01"):
            with self.subTest(value=value):
                before = list(self.player.rate_calls)
                response = self.post("rate", {"value": value})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.player.rate_calls, before)

        low_rate = self.post("rate", {"value": "0.5"})
        high_rate = self.post("rate", {"value": "2"})
        self.assertEqual(low_rate.get_json()["rate"], 0.5)
        self.assertEqual(high_rate.get_json()["rate"], 2.0)

    def test_play_progress_surprise_and_sleep_inputs_are_validated(self):
        invalid_boolean = self.post(
            "play", {"item": self.item.id, "restart": "sometimes"}
        )
        self.assertEqual(invalid_boolean.status_code, 400)
        invalid_subtitles = self.post(
            "play", {"item": self.item.id, "subtitles": "$(touch /tmp/nope)"}
        )
        self.assertEqual(invalid_subtitles.status_code, 400)
        self.assertEqual(self.player.launch_calls, [])

        invalid_surprise = self.post("surprise", {"type": "everything"})
        self.assertEqual(invalid_surprise.status_code, 400)
        invalid_progress = self.post(
            "progress", {"item": self.item.id, "action": "delete"}
        )
        self.assertEqual(invalid_progress.status_code, 400)
        for minutes in ("-1", "481", "1.5", "later"):
            with self.subTest(minutes=minutes):
                response = self.post("sleep", {"minutes": minutes})
                self.assertEqual(response.status_code, 400)
        valid = self.post("sleep", {"minutes": "30"})
        self.assertEqual(valid.status_code, 200)

    def test_web_assets_manifest_and_api_cache_policy_are_served(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        with self.client.get("/static/video_library.js") as javascript:
            self.assertEqual(javascript.status_code, 200)
        with self.client.get("/static/video_library.css") as stylesheet:
            self.assertEqual(stylesheet.status_code, 200)
        manifest = self.client.get("/manifest.webmanifest")
        self.assertEqual(manifest.status_code, 200)
        status = self.client.get("/api/status")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.headers["Cache-Control"], "no-store")

    def test_status_maps_opaque_item_without_exposing_raw_vlc_identifiers(self):
        self.player.snapshot_value = {
            "available": True,
            "state": "PLAYING",
            "path": self.item.real_path,
            "url": Path(self.item.real_path).as_uri(),
            "title": "Dune.Part.Two.2024.mkv",
            "position": 120.0,
            "duration": 2_000.0,
            "track_id": "/org/videolan/vlc/playlist/42",
            "volume": 1.0,
            "rate": 1.0,
            "can_seek": True,
            "can_control": True,
        }
        response = self.client.get("/api/status")
        self.assertEqual(response.status_code, 200)
        player = response.get_json()["player"]
        self.assertEqual(player["item"]["id"], self.item.id)
        self.assertEqual(player["item"]["title"], "Dune Part Two")
        self.assertEqual(response.get_json()["audio"]["volume"], 47)
        self.assertEqual(response.get_json()["audio"]["vlc_fixed"], 100)
        self.assertNotIn("volume", player)
        for private_field in ("path", "url", "track_id"):
            self.assertNotIn(private_field, player)
            self.assertNotIn(private_field, player["item"])
        serialized = json.dumps(response.get_json())
        self.assertNotIn(str(self.fixture.mount), serialized)
        self.assertNotIn(self.item.real_path, serialized)


if __name__ == "__main__":
    unittest.main()
