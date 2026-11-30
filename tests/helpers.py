"""Small stand-ins for the parts of Home Assistant the tests touch."""

from __future__ import annotations

import asyncio
import struct


def wav(seconds: float, rate: int = 22050) -> bytes:
    """A silent 16-bit mono WAV file of the given length."""
    data = bytes(int(seconds * rate) * 2)
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


class FakeConfig:
    def __init__(self, root) -> None:
        self.root = root

    def path(self, *parts: str) -> str:
        return str(self.root.joinpath(*parts))


class FakeHass:
    """Runs executor jobs inline and collects background tasks."""

    def __init__(self, root=None) -> None:
        self.config = FakeConfig(root) if root is not None else None
        self.tasks: list = []

    @property
    def loop(self):
        return asyncio.get_running_loop()

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    def async_create_background_task(self, coro, name):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task


class FakeStore:
    def __init__(self, data=None) -> None:
        self.data = data
        self.removed = False
        self.saved = None

    async def async_load(self):
        return self.data

    async def async_remove(self):
        self.removed = True

    def async_delay_save(self, func, delay):
        self.saved = dict(func())
