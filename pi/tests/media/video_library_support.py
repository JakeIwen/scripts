"""Fakes and the on-disk media fixture shared by the video library tests."""
import tempfile
from pathlib import Path

from pi.apps.video_library.library import MediaLibrary
from pi.apps.video_library.media_models import LibrarySource


class FakeClock:
    def __init__(self, value=1_700_000_000.0):
        self.value = float(value)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class FakePlayer:
    """In-memory VLC stand-in; no D-Bus, subprocess, or display calls escape."""

    def __init__(self):
        self.snapshot_value = {
            "available": False,
            "state": "OFFLINE",
            "position": 0.0,
            "duration": 0.0,
        }
        self.launch_calls = []
        self.action_calls = []
        self.seek_calls = []
        self.position_calls = []
        self.volume_calls = []
        self.rate_calls = []
        self.quit_calls = 0
        self.fullscreen = False

    def snapshot(self):
        return dict(self.snapshot_value)

    def launch(self, paths, *, position=0, subtitles="auto"):
        if not paths:
            raise ValueError("no media paths supplied")
        if subtitles not in ("auto", "off"):
            raise ValueError("subtitles must be auto or off")
        self.launch_calls.append(
            {
                "paths": list(paths),
                "position": float(position),
                "subtitles": subtitles,
            }
        )
        self.snapshot_value = {
            "available": True,
            "state": "PLAYING",
            "path": paths[0],
            "url": Path(paths[0]).as_uri(),
            "title": Path(paths[0]).name,
            "position": float(position),
            "duration": 1_800.0,
            "track_id": "/fake/track/1",
            "volume": 1.0,
            "rate": 1.0,
            "fullscreen": False,
            "can_fullscreen": True,
            "can_seek": True,
        }
        return dict(self.snapshot_value)

    def action(self, name):
        if name not in ("toggle", "play", "pause", "next", "previous", "stop"):
            raise ValueError(f"unknown player action '{name}'")
        self.action_calls.append(name)

    def seek(self, seconds):
        self.seek_calls.append(float(seconds))

    def set_position(self, track_id, seconds):
        self.position_calls.append((track_id, float(seconds)))

    def set_volume(self, value):
        self.volume_calls.append(float(value))
        return max(0.0, min(1.25, float(value)))

    def set_rate(self, value):
        self.rate_calls.append(float(value))
        return max(0.5, min(2.0, float(value)))


    def toggle_fullscreen(self):
        self.fullscreen = not self.fullscreen
        return self.fullscreen

    def quit(self):
        self.quit_calls += 1


class FakeSonosVolume:
    """In-memory rear-Sonos stand-in; discovery and UPnP never escape."""

    def __init__(self, *, available=True, volume=47, muted=False, device="vonRear"):
        self.snapshot_value = {
            "available": available,
            "volume": volume if available else None,
            "muted": muted,
            "device": device if available else None,
        }
        self.volume_calls = []
        self.snapshot_calls = 0
        self.invalidate_calls = 0
        self.snapshot_error = None

    def snapshot(self):
        self.snapshot_calls += 1
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return dict(self.snapshot_value)

    def invalidate(self):
        self.invalidate_calls += 1

    def set_volume(self, value):
        value = int(value)
        self.volume_calls.append(value)
        self.snapshot_value.update(available=True, volume=value)
        return value


class FakeSonosGroup:
    def __init__(self, coordinator, *, volume=73):
        self.coordinator = coordinator
        self.volume = volume


class FakeSonosZone:
    def __init__(self, uid, name, volume, *, visible=True, muted=False):
        self.uid = uid
        self.player_name = name
        self.volume = volume
        self.mute = muted
        self.is_visible = visible
        self.group = FakeSonosGroup(self)


class MediaFixture:
    def __init__(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.mount = self.root / "movingparts"
        self.index = self.mount / "links"
        self.media = self.mount / "torrent"
        self.index.mkdir(parents=True)
        self.media.mkdir(parents=True)
        self._serial = 0

    def cleanup(self):
        self.tempdir.cleanup()

    def target(self, name, *, outside=False):
        self._serial += 1
        parent = self.root / "outside" if outside else self.media
        path = parent / f"{self._serial:02d}-{name}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fake video")
        return path

    def link(self, category, relative, *, target=None, outside=False):
        target = target or self.target(Path(relative).name, outside=outside)
        link = self.index / category / relative
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
        return link, target

    def library(self, *, mounted=True):
        return MediaLibrary(
            [LibrarySource("movingparts", str(self.mount), str(self.index))],
            mount_check=lambda path: mounted and path == str(self.mount),
        )


def add_sample_library(fixture):
    episode_specs = (
        ("Galaxy.Quest.S01E01.Pilot.mkv", "Pilot"),
        ("Galaxy.Quest.S01E02.The.Mutiny.mkv", "The Mutiny"),
        ("Galaxy.Quest.S01E03.Home.mkv", "Home"),
    )
    for filename, _title in episode_specs:
        fixture.link("TV", f"Galaxy Quest/{filename}")
    movie_target = fixture.target("Dune.Part.Two.2024.mkv")
    fixture.link("Movies", "Dune.Part.Two.2024.mkv", target=movie_target)
    fixture.link("New", "Dune.Part.Two.2024.mkv", target=movie_target)
    library = fixture.library()
    if not library.scan():
        raise AssertionError(library.error)
    return library
