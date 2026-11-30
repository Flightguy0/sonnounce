"""Music that was ducked or paused when Home Assistant restarted comes back."""

import asyncio
import time
from dataclasses import asdict

from custom_components.sonnounce.announcer import Announcer
from custom_components.sonnounce.legacy import Legacy, Snapshot

from .helpers import FakeHass, FakeStore

CLIP = "http://192.168.1.166:8123/api/sonnounce/clip/abc"
NOVA = "x-rincon-mp3radio://https://live.example.com/nova_dk_mp3"


# Speakers that play the announcement on top of the music (S2)


class FakeSonos:
    def __init__(self) -> None:
        self.set = []

    async def set_volume(self, speaker, volume):
        self.set.append((speaker.id, speaker.host, volume))


def ducked_announcer(saved) -> Announcer:
    a = Announcer.__new__(Announcer)
    a.hass = FakeHass()
    a.sonos = FakeSonos()
    a._ducked_store = FakeStore(saved)
    a._ducked = {}
    return a


def test_ducked_volume_is_restored_after_restart():
    async def run():
        now = time.time()
        a = ducked_announcer({
            "RINCON_T": {"host": "192.168.1.52", "household_id": "HH", "name": "Tobias",
                         "volume": 6, "at": now - 5, "until": now - 1},
            "RINCON_OLD": {"host": "192.168.1.53", "volume": 30, "at": now - 3600, "until": now - 3590},
        })
        await a._restore_after_restart()
        await asyncio.gather(*a.hass.tasks)
        # Only the recent one; an hour old is left alone, someone may have changed it since.
        assert a.sonos.set == [("RINCON_T", "192.168.1.52", 6)]
        assert a._ducked_store.removed

    asyncio.run(run())


def test_mark_and_unmark_ducked():
    a = ducked_announcer(None)
    from custom_components.sonnounce.sonos_local import Speaker

    s = Speaker("RINCON_T", "Tobias", "192.168.1.52", "HH", True, True, None, True)
    a._mark_ducked(s, 6, 10)
    a._mark_ducked(s, 2, 10)  # a second announcement on top keeps the first, real value
    assert a._ducked_store.saved["RINCON_T"]["volume"] == 6
    a._unmark_ducked(s, 6)
    assert a._ducked_store.saved == {}


# Speakers that pause for the announcement (S1 and the oldest S2)


class FakeUPnP:
    def __init__(self, states) -> None:
        self.states = list(states)

    async def position_info(self, host):
        return {"track_uri": self.states[0][1], "track": 1, "rel_time": "0:00:00", "duration": ""}

    async def transport_state(self, host):
        state = self.states[0][0]
        if len(self.states) > 1:
            self.states.pop(0)
        return state


def snapshot() -> Snapshot:
    return Snapshot(
        player_id="RINCON_G", host="192.168.1.32", name="Garage",
        media={"uri": NOVA, "metadata": ""},
        position={"track": 1, "rel_time": "", "track_uri": NOVA, "duration": ""},
        was_playing=True, play_mode="NORMAL", volume=12, muted=False, quiet=2,
    )


def legacy(states) -> tuple[Legacy, list]:
    calls = []
    lg = Legacy.__new__(Legacy)
    lg.hass = FakeHass()
    lg.upnp = FakeUPnP(states)

    async def restore(s):
        calls.append(("restore", s.volume))

    async def resume_radio(host, radio, s, quiet):
        calls.append(("radio", radio, quiet))

    async def tidy(host, radio):
        calls.append(("tidy",))

    lg._restore = restore
    lg._resume_radio = resume_radio
    lg._tidy_queue = tidy
    return lg, calls


def test_snapshot_survives_being_saved():
    s = snapshot()
    assert Snapshot(**asdict(s)) == s


def test_stopped_after_clip_brings_the_music_back():
    # What happened on Garage: the clip ended, the queue jumped back to the
    # radio and STOPPED. That must be restored, not mistaken for "something else".
    async def run():
        lg, calls = legacy([("PLAYING", CLIP), ("STOPPED", NOVA)])
        await lg._restore_saved(snapshot(), {"radio": NOVA, "play_mode": None, "quiet": 2}, 0)
        assert ("radio", NOVA, 2) in calls

        lg, calls = legacy([("STOPPED", CLIP)])
        await lg._restore_saved(snapshot(), None, 0)
        assert calls == [("restore", 12)]

    asyncio.run(run())


def test_something_else_playing_is_left_alone():
    async def run():
        lg, calls = legacy([("PLAYING", "x-sonos-spotify:track")])
        await lg._restore_saved(snapshot(), None, 0)
        assert ("restore", 12) not in calls

    asyncio.run(run())
