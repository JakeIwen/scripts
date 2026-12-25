"""The Sonos volume and VLC controllers."""
import unittest
from unittest import mock

from pi.apps.video_library.config import MPRIS_PLAYER, SYSTEMD_RUN, VLC_FIXED_VOLUME
from pi.apps.video_library.players.sonos_volume import SonosVolumeController
from pi.apps.video_library.players.vlc_player import VlcController
from pi.tests.media.video_library_support import (
    FakeSonosGroup,
    FakeSonosZone,
)


class SonosVolumeControllerTests(unittest.TestCase):
    REAR_LEFT_UID = "RINCON_7828CA20F21A01400"
    REAR_RIGHT_UID = "RINCON_7828CA20F1DA01400"

    def test_snapshot_and_volume_target_the_visible_physical_rear_zone(self):
        front = FakeSonosZone("RINCON_FRONT", "vonFront", 19)
        rear = FakeSonosZone(self.REAR_LEFT_UID, "vonRear", 47, muted=True)
        bonded_partner = FakeSonosZone(
            self.REAR_RIGHT_UID, "vonRear Right", 12, visible=False
        )
        rear.group = FakeSonosGroup(front, volume=73)
        bonded_partner.group = rear.group
        discovery_calls = []

        def discover(timeout, include_invisible=False):
            discovery_calls.append((timeout, include_invisible))
            return {front, rear, bonded_partner}

        controller = SonosVolumeController(
            discover_func=discover
        )

        self.assertEqual(
            controller.snapshot(),
            {
                "available": True,
                "volume": 47,
                "muted": True,
                "device": "vonRear",
            },
        )
        self.assertEqual(controller.set_volume(31), 31)
        self.assertEqual(rear.volume, 31)
        self.assertTrue(rear.mute, "changing volume must preserve Sonos mute")
        self.assertEqual(rear.group.volume, 73, "must not change party-group volume")
        self.assertEqual(front.volume, 19, "must not target the current coordinator")
        self.assertTrue(discovery_calls)
        self.assertTrue(
            discovery_calls[0][1], "resolver must discover the hidden stereo partner"
        )

    def test_rear_resolver_fails_closed_for_missing_or_split_stereo_pair(self):
        front = FakeSonosZone("RINCON_FRONT", "vonFront", 19)
        left = FakeSonosZone(self.REAR_LEFT_UID, "Rear Left", 47)
        right = FakeSonosZone(self.REAR_RIGHT_UID, "Rear Right", 47)

        cases = (
            {front},
            {front, left},
            {front, left, right},
        )
        for zones in cases:
            with self.subTest(zones={zone.player_name for zone in zones}):
                def discover(timeout, include_invisible=False, zones=zones):
                    return zones

                controller = SonosVolumeController(
                    discover_func=discover
                )
                snapshot = controller.snapshot()
                self.assertFalse(snapshot["available"])
                self.assertIsNone(snapshot["volume"])
                with self.assertRaises(RuntimeError):
                    controller.set_volume(35)
        self.assertEqual(front.volume, 19)
        self.assertEqual(left.volume, 47)
        self.assertEqual(right.volume, 47)


class VlcControllerTests(unittest.TestCase):


    def test_launch_waits_for_first_track_before_setting_resume_position(self):
        first_path = "/mnt/movingparts/torrent/My Movie.mkv"
        run = mock.Mock(
            return_value=mock.Mock(returncode=0, stdout="", stderr="")
        )
        sleep = mock.Mock()
        controller = VlcController(run=run, sleep=sleep)
        early_registration = {
            "available": True,
            "state": "STOPPED",
            "path": None,
            "track_id": None,
            "position": 0,
            "duration": 0,
        }
        stale_track = {
            "available": True,
            "state": "STOPPED",
            "path": "/mnt/movingparts/torrent/Previous Movie.mkv",
            "track_id": "/fake/track/old",
            "position": 0,
            "duration": 0,
        }
        matching_track = {
            "available": True,
            "state": "PLAYING",
            "path": first_path,
            "track_id": "/fake/track/new",
            "position": 0,
            "duration": 1_800,
            "volume": 0.42,
        }
        resumed = dict(matching_track, position=321)
        snapshots = iter(
            [early_registration, stale_track, matching_track, resumed]
        )

        def next_snapshot():
            return next(snapshots, resumed)

        with (
            mock.patch.object(controller, "_stop_existing"),
            mock.patch.object(controller, "_wake_display"),
            mock.patch.object(controller.audio_check, "schedule"),
            mock.patch.object(controller, "_subtitle_index", return_value=None),
            mock.patch.object(
                controller,
                "snapshot",
                side_effect=next_snapshot,
            ),
            mock.patch.object(controller, "set_position") as set_position,
            mock.patch.object(
                controller, "set_volume", return_value=VLC_FIXED_VOLUME
            ) as set_volume,
        ):
            result = controller.launch([first_path], position=321)

        launch_command = next(
            call.args[0]
            for call in run.call_args_list
            if call.args and SYSTEMD_RUN in call.args[0]
        )
        self.assertIn("--volume=256", launch_command)
        self.assertIn("--no-volume-save", launch_command)
        self.assertIn("--gain=1.0", launch_command)
        set_volume.assert_called_once_with(VLC_FIXED_VOLUME)
        set_position.assert_called_once_with("/fake/track/new", 321)
        self.assertEqual(result, resumed)

    def test_snapshot_reasserts_fixed_vlc_volume_only_when_it_drifted(self):
        module = mock.Mock()
        module.Double.side_effect = float
        props = mock.Mock()
        player_values = {
            "PlaybackStatus": "Playing",
            "Metadata": {
                "xesam:url": "file:///mnt/movingparts/torrent/Test.mkv",
                "mpris:length": 1_800_000_000,
                "mpris:trackid": "/fake/track/current",
            },
            "Position": 20_000_000,
            "Volume": 0.42,
            "Rate": 1.0,
            "CanSeek": True,
        }

        def get_all(interface):
            return player_values if interface == MPRIS_PLAYER else {}

        props.GetAll.side_effect = get_all
        controller = VlcController(dbus_module=module)
        with mock.patch.object(
            controller,
            "_interfaces",
            return_value=(module, props, mock.Mock(), mock.Mock()),
        ):
            drifted = controller.snapshot()
            props.Set.assert_called_once_with(
                MPRIS_PLAYER,
                "Volume",
                VLC_FIXED_VOLUME,
            )
            self.assertEqual(drifted["volume"], VLC_FIXED_VOLUME)

            props.Set.reset_mock()
            player_values["Volume"] = VLC_FIXED_VOLUME
            fixed = controller.snapshot()
            props.Set.assert_not_called()
            self.assertEqual(fixed["volume"], VLC_FIXED_VOLUME)


if __name__ == "__main__":
    unittest.main()
