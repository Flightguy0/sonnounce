"""The pure functions: addresses, lengths, URLs and numbers."""

from custom_components.sonnounce.announcer import (
    Announcer,
    clean_host,
    estimate_seconds,
    local_ip,
    pick_speakers,
)
from custom_components.sonnounce.legacy import (
    is_clip_url,
    is_direct_radio,
    is_live,
    is_seekable,
    pad_wav,
    without_repeat,
)
from custom_components.sonnounce.sonos_local import Speaker
from custom_components.sonnounce.sonos_upnp import seconds
from custom_components.sonnounce.views import _float, _int, _names, _seconds

from .helpers import wav


def speaker(id_, name, clip=True, playback=True):
    return Speaker(id_, name, "192.168.1.10", None, clip, playback, None, False)


def test_clean_host():
    assert clean_host(" http://192.168.1.52:1400/status ") == "192.168.1.52"
    assert clean_host('"192.168.1.52"') == "192.168.1.52"
    assert clean_host("192.168.1.52:1400") == "192.168.1.52"
    assert clean_host(None) == ""
    # IPv6 is left alone rather than cut at the first colon.
    assert clean_host("fe80::1") == "fe80::1"


def test_local_ip_only_allows_the_home_network():
    assert local_ip("192.168.1.52") == "192.168.1.52"
    assert local_ip("10.0.0.5") == "10.0.0.5"
    assert local_ip("169.254.3.4") == "169.254.3.4"
    assert local_ip("8.8.8.8") == ""
    assert local_ip("127.0.0.1") == ""
    assert local_ip("0.0.0.0") == ""
    assert local_ip("example.com") == ""
    assert local_ip("fd00::1") == ""
    assert local_ip(None) == ""


def test_pick_speakers_matches_id_or_exact_name():
    system = [
        speaker("RINCON_A", "Garage"),
        speaker("RINCON_B", "Outdoors/Garage"),
        speaker("RINCON_C", "Bridge", clip=False, playback=False),
    ]
    assert [s.id for s in pick_speakers(system, ["garage"])] == ["RINCON_A"]
    assert [s.id for s in pick_speakers(system, ["rincon_b"])] == ["RINCON_B"]
    # Nothing asked for: every speaker that can play something.
    assert [s.id for s in pick_speakers(system, None)] == ["RINCON_A", "RINCON_B"]
    assert pick_speakers(system, ["Bridge"]) == []


def test_estimate_seconds():
    assert estimate_seconds(wav(4.2), "audio/wav") == 5  # rounded up
    assert estimate_seconds(wav(3), "audio/x-wav") == 3
    assert estimate_seconds(b"not audio", "audio/wav") == 60
    assert estimate_seconds(wav(3), "audio/mp4") == 60


def test_pad_wav_adds_silence_at_the_end():
    padded, length = pad_wav(wav(2), minimum=7.0, tail=0.6)
    assert abs(length - 7.0) < 0.01
    assert estimate_seconds(padded, "audio/wav") == 7
    padded, length = pad_wav(wav(10), minimum=7.0, tail=0.6)
    assert abs(length - 10.6) < 0.01
    assert pad_wav(b"junk", 7.0, 0.6) == (b"junk", None)


def test_radio_and_queue_helpers():
    assert is_clip_url("http://192.168.1.166:8123/api/sonnounce/clip/abc")
    assert not is_clip_url("x-rincon-mp3radio://https://example.com/nova")
    assert is_direct_radio("x-rincon-mp3radio://https://live.example.com/nova_dk_mp3")
    assert not is_direct_radio("x-rincon-mp3radio://https://tunein-ondemand.example.com/bump")
    assert not is_direct_radio("x-file-cifs://nas/song.mp3")
    assert is_live("x-sonosapi-stream:s1234")
    assert not is_live("x-rincon-queue:RINCON_A#0")
    assert is_seekable("0:01:23")
    assert not is_seekable("0:00:00")
    assert not is_seekable("NOT_IMPLEMENTED")
    assert without_repeat("REPEAT_ALL") == "NORMAL"
    assert without_repeat("SHUFFLE") == "SHUFFLE_NOREPEAT"
    assert without_repeat("NORMAL") is None
    assert seconds("0:03:21") == 201
    assert seconds("bad") is None


def test_url_numbers():
    assert _float("2.5") == 2.5
    assert _float("inf") is None
    assert _float("nan") is None
    assert _float("") is None
    assert _int("16.7") == 16
    assert _seconds("4000") is None
    assert _seconds("0") is None
    assert _seconds("12") == 12
    assert _names('["Tobias", "Garage"]') == ["Tobias", "Garage"]
    assert _names("Tobias") == ["Tobias"]
    assert _names('{"a": 1}') == []


def test_source_groups_ipv6_by_64():
    assert Announcer._source("192.168.1.5") == "192.168.1.5"
    assert Announcer._source("2001:db8:1:2::5") == Announcer._source("2001:db8:1:2::99")
    assert Announcer._source("2001:db8:1:2::5") != Announcer._source("2001:db8:1:3::5")
    assert Announcer._source("::ffff:192.168.1.5") == "192.168.1.5"
