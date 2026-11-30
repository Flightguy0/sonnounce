"""The sending itself, and discovery of the speakers.

The order is the same as in the iPhone and Homey apps: read the speaker's own
volume, duck the music, send the announcement at the original volume, and
restore the volume once it has finished. The music is ducked rather than paused
— pausing adds too much delay. Speakers that cannot play an announcement on top
of the music go through `legacy.py`.
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import secrets
import socket
import struct
import time
from dataclasses import dataclass
from typing import Any

from yarl import URL

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from .archive import Archive
from .clips import ClipStore
from .const import (
    CLIP_PATH,
    DOMAIN,
    EVENT_FAILED,
    EVENT_PLAYED,
    EVENT_SPEAKERS_FOUND,
    EVENT_SPEAKERS_LOST,
    LOCKOUT_SECONDS,
    MAX_FAILURES,
    PAIRING_SECONDS,
)
from .legacy import Legacy, Published
from .sonos_local import SonosError, SonosLocal, Speaker
from .sonos_upnp import SonosUPnP

_LOGGER = logging.getLogger(__name__)

SONOS_SERVICE = "_sonos._tcp.local."

# This many speaker addresses are remembered from Bonjour; the oldest are forgotten first.
MAX_SEEN_HOSTS = 64

# A ducked speaker still listed in the file after a restart is only restored if
# it was so recent that nobody can have adjusted the volume themselves.
DUCK_RESTORE_WINDOW = 10 * 60


@dataclass
class AnnounceResult:
    sent: int
    failed: list[str]
    fetched: bool
    speakers: list[str]
    seconds: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "sent": self.sent,
            "failed": self.failed,
            "fetched": self.fetched,
            "speakers": self.speakers,
            "seconds": self.seconds,
        }


class AnnounceError(Exception):
    """The announcement could not be sent. The text is passed on to the phone."""


class Announcer:
    def __init__(self, hass: HomeAssistant, archive: Archive, manual_host: str | None) -> None:
        self.hass = hass
        self.archive = archive
        self.manual_host = clean_host(manual_host)
        session = async_get_clientsession(hass, verify_ssl=False)
        self.sonos = SonosLocal(session)
        self.upnp = SonosUPnP(session)
        self.clips = ClipStore(hass)
        self.legacy = Legacy(hass, self.upnp, self._publish)
        self._store: Store = Store(hass, 1, f"{DOMAIN}.state")
        # Speakers whose music is ducked right now: id → original volume etc.
        # Saved so the volume can be restored if Home Assistant restarts in the
        # middle of an announcement.
        self._ducked_store: Store = Store(hass, 1, f"{DOMAIN}.ducked")
        self._ducked: dict[str, dict[str, Any]] = {}
        self.known_host: str | None = None
        # Ordered like a list, so the oldest can be forgotten first.
        self.seen_hosts: dict[str, None] = {}
        self._browser = None
        self._reachable: bool | None = None
        self._checking = False
        self.last_announcement: float | None = None
        self.key: str = ""
        # Wrong keys, counted per sender: address → (count, first time).
        self._failures: dict[str, tuple[int, float]] = {}
        # When the pairing window closes again (0 = closed).
        self._pairing_until = 0.0

    async def async_start(self) -> None:
        state = await self._store.async_load() or {}
        self.known_host = state.get("known_host")
        # The key the phone uses. Created once and kept — a new one on every
        # restart would mean the app stopped working every time Home Assistant
        # was updated.
        self.key = state.get("key") or ""
        if not self.key:
            self.key = secrets.token_urlsafe(32)
            await self._store.async_save(self._state())
        await self._restore_after_restart()
        await self.legacy.restore_after_restart()
        await self._start_browser()

    async def async_stop(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.async_cancel()
            except Exception:  # noqa: BLE001
                pass
            self._browser = None
        self.clips.clear()

    # Music that was ducked before a restart

    async def _restore_after_restart(self) -> None:
        ducked = await self._ducked_store.async_load() or {}
        if not ducked:
            return
        now = time.time()
        for speaker_id, item in ducked.items():
            try:
                age = now - float(item["at"])
                if age < 0 or age > DUCK_RESTORE_WINDOW:
                    continue
                speaker = Speaker(
                    id=speaker_id,
                    name=item.get("name", speaker_id),
                    host=item["host"],
                    household_id=item.get("household_id"),
                    supports_audio_clip=True,
                    supports_playback=True,
                    group_id=None,
                    is_playing=True,
                )
                volume = int(item["volume"])
            except (KeyError, TypeError, ValueError):
                continue
            # Restores the volume when the announcement would have finished. If
            # that has already happened, right away.
            delay = max(0.0, float(item.get("until", 0)) - now)
            self.hass.async_create_background_task(
                self._restore_one(speaker, volume, delay), "sonnounce restore after restart"
            )
        await self._ducked_store.async_remove()

    async def _restore_one(self, speaker: Speaker, volume: int, delay: float) -> None:
        if delay:
            await asyncio.sleep(delay)
        try:
            await self.sonos.set_volume(speaker, volume)
            _LOGGER.info("restored volume on %s after restart", speaker.name)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("could not restore volume on %s after restart: %s", speaker.name, err)

    def _mark_ducked(self, speaker: Speaker, original: int, seconds: float) -> None:
        # If the speaker is already listed, this is an announcement on top of
        # another, and the first value is the right one.
        self._ducked.setdefault(
            speaker.id,
            {
                "host": speaker.host,
                "household_id": speaker.household_id,
                "name": speaker.name,
                "volume": original,
                "at": time.time(),
                "until": time.time() + seconds + 2,
            },
        )
        self._ducked_store.async_delay_save(lambda: self._ducked, 1)

    def _unmark_ducked(self, speaker: Speaker, original: int) -> None:
        item = self._ducked.get(speaker.id)
        if item and item.get("volume") == original:
            del self._ducked[speaker.id]
            self._ducked_store.async_delay_save(lambda: self._ducked, 1)

    def _state(self) -> dict:
        return {"known_host": self.known_host, "key": self.key}

    async def reset_key(self) -> None:
        """A new key. All phones must then add Home Assistant again."""
        self.key = secrets.token_urlsafe(32)
        await self._store.async_save(self._state())

    # Pairing

    def open_pairing(self) -> None:
        """Lets one new phone or computer fetch the key for the next few minutes.

        Opened by an administrator under Configure in Home Assistant.
        """
        self._pairing_until = time.monotonic() + PAIRING_SECONDS

    def close_pairing(self) -> None:
        self._pairing_until = 0.0

    @property
    def pairing_open(self) -> bool:
        return time.monotonic() < self._pairing_until

    # The key

    @staticmethod
    def _source(remote: str | None) -> str:
        """Who a wrong attempt is counted against.

        IPv6 is counted per /64, because one home or one machine typically has
        a whole /64 and could otherwise just switch address.
        """
        try:
            address = ipaddress.ip_address(remote or "")
        except ValueError:
            return remote or ""
        if address.version == 6:
            if address.ipv4_mapped:
                return str(address.ipv4_mapped)
            return str(ipaddress.ip_network(f"{address}/64", strict=False))
        return str(address)

    def locked_out(self, remote: str | None) -> bool:
        """Whether the sender has tried wrong keys too many times.

        This only applies to that sender — phones that have the right key can
        still get through, even while someone else is trying to guess.
        """
        source = self._source(remote)
        entry = self._failures.get(source)
        if entry is None:
            return False
        count, since = entry
        if time.monotonic() - since > LOCKOUT_SECONDS:
            del self._failures[source]
            return False
        return count >= MAX_FAILURES

    def authorize(self, given: str | None, remote: str | None) -> bool:
        """Checks the key on a request.

        The comparison takes the same time regardless of how many characters match.
        Ask `locked_out` first; a wrong attempt is counted against the sender.
        """
        if self.key and given and hmac.compare_digest(given.encode(), self.key.encode()):
            return True
        now = time.monotonic()
        if len(self._failures) > 1000:
            self._failures = {
                k: v for k, v in self._failures.items() if now - v[1] <= LOCKOUT_SECONDS
            }
        source = self._source(remote)
        count, since = self._failures.get(source, (0, now))
        if now - since > LOCKOUT_SECONDS:
            count, since = 0, now
        self._failures[source] = (count + 1, since)
        return False

    # Discovery

    @callback
    def remember_host(self, host: str | None) -> None:
        """A speaker seen on the network — by the browser or Home Assistant's own discovery."""
        if host and ":" not in host:
            self.seen_hosts.pop(host, None)
            self.seen_hosts[host] = None
            while len(self.seen_hosts) > MAX_SEEN_HOSTS:
                del self.seen_hosts[next(iter(self.seen_hosts))]

    async def _start_browser(self) -> None:
        """Listens for Sonos on Bonjour, so the addresses are known in advance."""
        try:
            from homeassistant.components import zeroconf
            from zeroconf import ServiceStateChange
            from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

            aiozc = await zeroconf.async_get_async_instance(self.hass)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("no Bonjour discovery: %s", err)
            return

        async def resolve(name: str) -> None:
            info = AsyncServiceInfo(SONOS_SERVICE, name)
            if await info.async_request(aiozc.zeroconf, 3000):
                for address in info.parsed_addresses():
                    self.remember_host(address)

        def handler(zeroconf, service_type, name, state_change) -> None:  # noqa: ANN001
            if state_change in (ServiceStateChange.Added, ServiceStateChange.Updated):
                self.hass.loop.call_soon_threadsafe(
                    lambda: self.hass.async_create_background_task(resolve(name), "sonnounce resolve")
                )

        self._browser = AsyncServiceBrowser(aiozc.zeroconf, SONOS_SERVICE, handlers=[handler])

    async def all_systems(self, preferred: str | None = None) -> tuple[str, list[Speaker]]:
        hosts = [local_ip(preferred), self.manual_host, self.known_host, *self.seen_hosts]
        try:
            entry, speakers = await self.sonos.fetch_all_systems(hosts)
        except SonosError as err:
            raise AnnounceError(
                "no speaker could be reached on the local network"
                if self.manual_host
                else "no speaker could be reached. If Home Assistant and the speakers are on "
                "separate networks, enter the address of one speaker under Configure on "
                "the Sonnounce integration"
            ) from err
        if entry != self.known_host:
            self.known_host = entry
            self._store.async_delay_save(self._state, 5)
        return entry, speakers

    async def list_speakers(self) -> list[dict[str, str]]:
        _, speakers = await self.all_systems()
        return [{"id": s.id, "name": s.name} for s in speakers if s.can_announce]

    # The address the speakers fetch from

    def _base_url(self, speaker_host: str) -> str:
        """Where the speaker can reach Home Assistant.

        If an internal URL has been entered in Home Assistant, it is that one.
        Otherwise the address Home Assistant uses toward the speaker — the
        speaker can reach back on it, since the request just came from there.
        """
        internal = self.hass.config.internal_url
        if internal:
            url = URL(internal)
            if url.scheme == "http":
                return str(url.with_path("").with_query(None)).rstrip("/")
        port = self.hass.http.server_port or 8123
        scheme = "https" if self.hass.http.ssl_certificate else "http"
        return f"{scheme}://{local_address_toward(speaker_host)}:{port}"

    def _publish(self, data: bytes, content_type: str, speaker_host: str) -> Published:
        clip_id = self.clips.put(data, content_type)
        url = f"{self._base_url(speaker_host)}{CLIP_PATH}/{clip_id}"
        return Published(id=clip_id, url=url, drop=lambda: self.clips.drop(clip_id))

    # Sending

    async def announce(
        self,
        audio: bytes,
        content_type: str = "audio/wav",
        wanted: list[str] | None = None,
        volume: int | None = None,
        music_volume: int = 2,
        duck: bool = True,
        duration: float | None = None,
        host: str | None = None,
        archive: bool = True,
    ) -> AnnounceResult:
        """Sends the announcement and tells automations how it went."""
        try:
            result = await self._run(audio, content_type, wanted, volume, music_volume, duck, duration, host)
        except AnnounceError as err:
            self.hass.bus.async_fire(EVENT_FAILED, {"error": str(err)})
            raise

        if result.sent == 0:
            self.hass.bus.async_fire(
                EVENT_FAILED,
                {
                    "error": f"the announcement was not played on: {', '.join(result.failed)}"
                    if result.failed
                    else "no speaker accepted the announcement"
                },
            )
            return result

        reached = [name for name in result.speakers if name not in result.failed]
        self.last_announcement = time.monotonic()

        if archive and self.archive.enabled and "wav" in content_type.lower():
            try:
                await self.archive.add(audio, reached, result.seconds)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("could not save the announcement: %s", err)

        self.hass.bus.async_fire(
            EVENT_PLAYED,
            {"speakers": reached, "seconds": round(result.seconds), "heard": result.fetched},
        )
        return result

    async def _run(self, audio, content_type, wanted, volume, music_volume, duck, duration, host) -> AnnounceResult:
        if not audio:
            raise AnnounceError("no audio was included")

        entry, system = await self.all_systems(host)
        targets = pick_speakers(system, wanted)
        if not targets:
            raise AnnounceError("none of the selected speakers were found")

        clip = self._publish(audio, content_type, entry)
        seconds = duration or estimate_seconds(audio, content_type)
        originals: dict[str, int] = {}
        failed: list[str] = []
        fetch_ids = [clip.id]

        async def one(speaker: Speaker) -> None:
            if not speaker.supports_audio_clip:
                try:
                    clip_volume = volume if volume is not None else await self.upnp.volume(speaker.host)
                    extra = await self.legacy.start(
                        speaker,
                        stream_url=clip.url,
                        audio=audio,
                        content_type=content_type,
                        duration=seconds,
                        clip_volume=clip_volume,
                        music_volume=music_volume if duck else None,
                    )
                    if extra:
                        fetch_ids.append(extra)
                except Exception as err:  # noqa: BLE001
                    failed.append(speaker.name)
                    _LOGGER.warning("%s: %s", speaker.name, err)
                return
            try:
                clip_volume = volume
                if clip_volume is None or duck:
                    current = await self.sonos.volume(speaker)
                    originals[speaker.id] = current
                    if clip_volume is None:
                        clip_volume = current
                if duck and speaker.is_playing:
                    self._mark_ducked(speaker, originals[speaker.id], seconds)
                    await self.sonos.set_volume(speaker, music_volume)
                await self.sonos.load_audio_clip(speaker, clip.url, clip_volume)
            except Exception as err:  # noqa: BLE001
                failed.append(speaker.name)
                _LOGGER.warning("%s: %s", speaker.name, err)

        await asyncio.gather(*(one(s) for s in targets))

        async def restore() -> None:
            await asyncio.sleep(seconds + 2)
            for speaker in targets:
                if not speaker.supports_audio_clip or not duck or not speaker.is_playing:
                    continue
                original = originals.get(speaker.id)
                if original is None:
                    continue
                try:
                    await self.sonos.set_volume(speaker, original)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("could not restore volume on %s: %s", speaker.name, err)
                self._unmark_ducked(speaker, original)
            clip.drop()

        self.hass.async_create_background_task(restore(), "sonnounce restore")

        fetched = False
        if len(failed) < len(targets):
            waits = [asyncio.ensure_future(self.clips.wait_for_fetch(i, 6)) for i in fetch_ids]
            for done in asyncio.as_completed(waits):
                if await done:
                    fetched = True
                    break
            for task in waits:
                task.cancel()
        if not fetched:
            _LOGGER.warning("no speaker fetched the announcement from %s", clip.url)

        return AnnounceResult(
            sent=len(targets) - len(failed),
            failed=failed,
            fetched=fetched,
            speakers=[s.name for s in targets],
            seconds=seconds,
        )

    # Keeps track of whether the speakers respond

    async def check_reachable(self) -> None:
        """Called every five minutes. The events only fire when the answer changes."""
        if self._checking:
            return
        self._checking = True
        try:
            try:
                reachable = len(await self.list_speakers()) > 0
            except Exception:  # noqa: BLE001
                reachable = False
        finally:
            self._checking = False
        previous, self._reachable = self._reachable, reachable
        if previous is None or previous == reachable:
            return
        self.hass.bus.async_fire(EVENT_SPEAKERS_FOUND if reachable else EVENT_SPEAKERS_LOST)

    @property
    def reachable(self) -> bool | None:
        return self._reachable


def clean_host(value: str | None) -> str:
    """Cleans up a manually entered address (http://, path, port, quotes)."""
    host = str(value or "").strip().strip("\"'")
    if "://" in host:
        host = host.split("://", 1)[1]
    host = host.split("/", 1)[0]
    if host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host.strip()


def local_ip(value: str | None) -> str:
    """A speaker address sent by the app, only if it is an address on the home network.

    The address comes from outside, with the request. Home Assistant must not be
    able to be asked to call just anything — only a speaker at home. Anything
    else (names, addresses on the internet) is skipped, and the speakers are
    then found the usual way.
    """
    host = clean_host(value)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return ""
    if address.version != 4:
        return ""
    if address.is_loopback or address.is_unspecified:
        return ""
    return host if address.is_private or address.is_link_local else ""


def pick_speakers(system: list[Speaker], wanted: list[str] | None) -> list[Speaker]:
    """Id first, name after: an id changes if a speaker is set up again."""
    usable = [s for s in system if s.can_announce]
    if not wanted:
        return usable
    asked = {str(w).strip().casefold() for w in wanted}
    return [s for s in usable if s.id.casefold() in asked or s.name.casefold() in asked]


def local_address_toward(host: str) -> str:
    """The one of our own addresses that the routing table uses toward the speaker.

    Nothing is sent — a UDP socket just has to pick its source address.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect((host, 1400))
            return sock.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def estimate_seconds(audio: bytes, content_type: str) -> float:
    """How long the announcement lasts. Only WAV can be calculated; otherwise guess high."""
    if "wav" not in (content_type or "").lower():
        return 60
    pos = 12
    byte_rate = 0
    while pos + 8 <= len(audio):
        chunk_id = audio[pos:pos + 4]
        size = struct.unpack_from("<I", audio, pos + 4)[0]
        if chunk_id == b"fmt " and pos + 20 <= len(audio):
            byte_rate = struct.unpack_from("<I", audio, pos + 16)[0]
        if chunk_id == b"data":
            if byte_rate > 0:
                return -(-size // byte_rate)
            break
        pos += 8 + size + (size % 2)
    return 60
