"""The announcements while the speakers fetch them.

In the iPhone app the same server lives inside the phone. When you are out, the
speaker cannot reach the phone — so it is Home Assistant, inside the house, that
holds the file while it is fetched. It is kept in memory, not on disk, and
disappears after two minutes.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass, field

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback

from .const import CLIP_PATH

_LOGGER = logging.getLogger(__name__)

LIFETIME = 120
# At most this many clips, and this many bytes in total, at a time.
MAX_CLIPS = 30
MAX_TOTAL_BYTES = 100 * 1024 * 1024


@dataclass
class Clip:
    data: bytes
    content_type: str
    fetched: asyncio.Event = field(default_factory=asyncio.Event)
    handle: asyncio.TimerHandle | None = None


class ClipStore:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._clips: dict[str, Clip] = {}

    @callback
    def put(self, data: bytes, content_type: str) -> str:
        clip_id = secrets.token_urlsafe(12)
        clip = Clip(data=data, content_type=content_type)
        clip.handle = self.hass.loop.call_later(LIFETIME, self.drop, clip_id)
        self._clips[clip_id] = clip
        # A cap on how much is held in memory at once. If it is reached, the
        # oldest go first — they have usually already played.
        while len(self._clips) > MAX_CLIPS or (
            len(self._clips) > 1 and sum(len(c.data) for c in self._clips.values()) > MAX_TOTAL_BYTES
        ):
            self.drop(next(iter(self._clips)))
        return clip_id

    @callback
    def drop(self, clip_id: str) -> None:
        clip = self._clips.pop(clip_id, None)
        if clip and clip.handle:
            clip.handle.cancel()

    def get(self, clip_id: str) -> Clip | None:
        return self._clips.get(clip_id)

    async def wait_for_fetch(self, clip_id: str, timeout: float) -> bool:
        """Waits for a speaker to fetch the clip.

        Sonos happily replies that the command succeeded without any sound
        coming out. The fetch is the only solid sign that the announcement got
        through.
        """
        clip = self._clips.get(clip_id)
        if not clip:
            return False
        try:
            async with asyncio.timeout(timeout):
                await clip.fetched.wait()
            return True
        except TimeoutError:
            return False

    @callback
    def clear(self) -> None:
        for clip_id in list(self._clips):
            self.drop(clip_id)


class ClipView(HomeAssistantView):
    """What the speaker fetches from. No login — a speaker does not have one."""

    url = CLIP_PATH + "/{clip_id}"
    name = "api:sonnounce:clip"
    requires_auth = False

    def __init__(self, store_getter) -> None:
        self._store_getter = store_getter

    async def _serve(self, request: web.Request, clip_id: str, head: bool) -> web.StreamResponse:
        store: ClipStore | None = self._store_getter()
        clip = store.get(clip_id) if store else None
        if not clip:
            return web.Response(status=404, text="not found")
        _LOGGER.debug("%s fetched %s (%d bytes)", request.remote, clip_id, len(clip.data))
        clip.fetched.set()
        headers = {
            "Content-Type": clip.content_type,
            "Content-Length": str(len(clip.data)),
            "Accept-Ranges": "none",
            "Cache-Control": "no-store",
        }
        if head:
            return web.Response(headers=headers)
        return web.Response(body=clip.data, headers=headers)

    async def get(self, request: web.Request, clip_id: str) -> web.StreamResponse:
        return await self._serve(request, clip_id, False)

    async def head(self, request: web.Request, clip_id: str) -> web.StreamResponse:
        return await self._serve(request, clip_id, True)
