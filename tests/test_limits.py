"""Keys, lockout and the caps on memory use."""

import asyncio

from custom_components.sonnounce import announcer as announcer_module
from custom_components.sonnounce.announcer import Announcer
from custom_components.sonnounce.clips import MAX_CLIPS, MAX_TOTAL_BYTES, ClipStore
from custom_components.sonnounce.const import MAX_FAILURES

from .helpers import FakeHass


def bare_announcer() -> Announcer:
    a = Announcer.__new__(Announcer)
    a.key = "right-key"
    a._failures = {}
    a.seen_hosts = {}
    return a


def test_wrong_keys_lock_out_only_that_sender():
    a = bare_announcer()
    assert a.authorize("right-key", "192.168.1.5")
    for _ in range(MAX_FAILURES):
        assert not a.authorize("guess", "203.0.113.9")
    assert a.locked_out("203.0.113.9")
    assert not a.locked_out("192.168.1.5")
    assert a.authorize("right-key", "192.168.1.5")


def test_empty_key_never_matches():
    a = bare_announcer()
    a.key = ""
    assert not a.authorize("", "192.168.1.5")
    assert not a.authorize(None, "192.168.1.5")


def test_seen_hosts_is_capped_and_keeps_the_latest():
    a = bare_announcer()
    for i in range(200):
        a.remember_host(f"10.0.{i // 250}.{i % 250}")
    a.remember_host("10.0.0.5")  # seen again: moves to the back
    assert len(a.seen_hosts) == announcer_module.MAX_SEEN_HOSTS
    assert list(a.seen_hosts)[-1] == "10.0.0.5"
    a.remember_host("fe80::1")  # IPv6 is not remembered
    assert "fe80::1" not in a.seen_hosts


def test_clip_store_caps_count_and_bytes():
    async def run():
        store = ClipStore(FakeHass())
        ids = [store.put(b"x" * 10, "audio/wav") for _ in range(MAX_CLIPS + 10)]
        assert len(store._clips) == MAX_CLIPS
        assert ids[0] not in store._clips and ids[-1] in store._clips
        store.clear()

        size = 16 * 1024 * 1024
        big = [store.put(b"x" * size, "audio/wav") for _ in range(10)]
        assert sum(len(c.data) for c in store._clips.values()) <= MAX_TOTAL_BYTES
        assert big[-1] in store._clips
        store.clear()
        assert not store._clips

    asyncio.run(run())


def test_newest_clip_survives_even_if_alone_too_big():
    async def run():
        store = ClipStore(FakeHass())
        clip_id = store.put(b"x" * (MAX_TOTAL_BYTES + 1), "audio/wav")
        assert clip_id in store._clips
        store.clear()

    asyncio.run(run())
