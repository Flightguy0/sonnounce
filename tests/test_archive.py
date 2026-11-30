"""Save announcements: what is kept and what is cleaned away."""

import asyncio
import json
import time

import pytest

from custom_components.sonnounce import archive as archive_module
from custom_components.sonnounce.archive import Archive, is_wav

from .helpers import FakeHass, wav


def make(tmp_path, enabled=True, keep_days=30) -> Archive:
    return Archive(FakeHass(tmp_path), enabled=enabled, keep_days=keep_days)


def test_is_wav():
    assert is_wav(wav(1))
    assert not is_wav(b"RIFF")
    assert not is_wav(b"x" * 100)


def test_add_and_list(tmp_path):
    async def run():
        a = make(tmp_path)
        assert await a.add(wav(1), ["Tobias"], 1.2)
        entries = await a.list()
        assert len(entries) == 1
        assert entries[0]["speakers"] == ["Tobias"]
        assert await a.read(entries[0]["id"]) == wav(1)
        with pytest.raises(ValueError):
            await a.read("../../etc/passwd")
        with pytest.raises(ValueError):
            await a.add(b"not a wav", ["Tobias"], 1)

    asyncio.run(run())


def test_disabled_saves_nothing(tmp_path):
    async def run():
        a = make(tmp_path, enabled=False)
        assert not await a.add(wav(1), ["Tobias"], 1)
        assert await a.list() == []

    asyncio.run(run())


def test_sent_at_is_used_only_when_plausible(tmp_path):
    async def run():
        a = make(tmp_path)
        an_hour_ago = (time.time() - 3600) * 1000
        await a.add(wav(1), ["Tobias"], 1, sent_at=an_hour_ago)
        await a.add(wav(1), ["Tobias"], 1, sent_at=1.0)  # 1970: ignored, now is used
        stamps = sorted(int(e["id"].split("-")[0]) for e in await a.list())
        assert abs(stamps[0] - an_hour_ago) < 1
        assert time.time() * 1000 - stamps[1] < 60_000

    asyncio.run(run())


def test_prune_removes_old_and_orphans(tmp_path):
    async def run():
        a = make(tmp_path, keep_days=30)
        await a.init()
        old = int((time.time() - 40 * 86400) * 1000)
        for stamp in (old,):
            entry_id = f"{stamp}-0000abcd"
            (a.dir / f"{entry_id}.wav").write_bytes(wav(1))
            (a.dir / f"{entry_id}.json").write_text(json.dumps({"id": entry_id, "bytes": 10}))
        # A .wav without its .json, older than a minute: half written, removed.
        orphan = f"{int((time.time() - 600) * 1000)}-0000beef"
        (a.dir / f"{orphan}.wav").write_bytes(wav(1))
        await a.add(wav(1), ["Tobias"], 1)
        names = sorted(p.name for p in a.dir.iterdir())
        assert not any(n.startswith(str(old)) for n in names)
        assert not any("0000beef" in n for n in names)
        assert len(await a.list()) == 1

    asyncio.run(run())


def test_prune_keeps_total_under_the_cap(tmp_path, monkeypatch):
    async def run():
        monkeypatch.setattr(archive_module, "MAX_TOTAL_BYTES", len(wav(1)) * 2)
        a = make(tmp_path)
        for _ in range(4):
            await a.add(wav(1), ["Tobias"], 1)
        assert len(await a.list()) == 2

    asyncio.run(run())
