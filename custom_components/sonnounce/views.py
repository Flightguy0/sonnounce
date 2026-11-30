"""What the app calls.

There is no login in the app. The phone fetches a key with `pair`, and that
key is sent in the `X-Sonnounce-Key` header on every other call — at home and
away, over whatever remote access you have. A regular Home Assistant login
(Bearer) works too, so the calls can be used from your own scripts.

`pair` only hands out the key when an administrator has opened for it under
Configure ("Add a phone or computer"). The window stays open for five
minutes and closes as soon as one device has received the key. In addition, the
call must come from the home's own network and not through Home Assistant Cloud.
With an administrator login (Bearer) the key is handed out without a window.

Wrong keys are counted per sender. After too many, the answer is 429 for a
quarter of an hour, so the app doesn't think its own key has become invalid.

  GET    /api/sonnounce/hello              is Sonnounce here
  GET    /api/sonnounce/pair               the key (only when pairing is open)
  GET    /api/sonnounce/info               version and the away and home addresses
  GET    /api/sonnounce/speakers           the speakers that can be sent to
  POST   /api/sonnounce/announce           send an announcement (the body is the audio)
  GET    /api/sonnounce/archive            is "Save announcements" on, how many
  POST   /api/sonnounce/archive            save a copy (the body is the WAV file)
  GET    /api/sonnounce/archive/list       the list of saved announcements
  GET    /api/sonnounce/archive/file/<id>  one announcement
  DELETE /api/sonnounce/archive/file/<id>  delete one announcement

The settings for a send are in the URL (`?speakers=…&volume=…`), so the
body can be the audio file itself. The speaker names are a JSON list.
"""

from __future__ import annotations

import ipaddress
import json
import math
from http import HTTPStatus

from aiohttp import web
from yarl import URL

from homeassistant.components import persistent_notification
from homeassistant.components.http import (
    KEY_AUTHENTICATED,
    KEY_HASS,
    KEY_HASS_USER,
    HomeAssistantView,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import instance_id
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.network import NoURLAvailableError, get_url, is_cloud_connection

from .announcer import AnnounceError, Announcer
from .const import DOMAIN, MAX_BYTES, VERSION


def _announcer(request: web.Request) -> Announcer | None:
    return request.app[KEY_HASS].data.get(DOMAIN)


def _error(message: str, status: int = HTTPStatus.BAD_REQUEST) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _not_ready() -> web.Response:
    return _error("Sonnounce is not set up in Home Assistant yet", HTTPStatus.SERVICE_UNAVAILABLE)


def _float(value: str | None) -> float | None:
    """A number from the URL. "inf", "nan" and anything that is not a number count as nothing."""
    try:
        number = float(value) if value not in (None, "") else None
    except ValueError:
        return None
    return number if number is not None and math.isfinite(number) else None


def _int(value: str | None) -> int | None:
    number = _float(value)
    return int(number) if number is not None else None


def _seconds(value: str | None) -> float | None:
    """The announcement's length. At most an hour; anything else is an error, and then it is calculated."""
    number = _float(value)
    return number if number is not None and 0 < number <= 3600 else None


def _names(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        names = json.loads(value)
    except ValueError:
        return [value]
    return [str(n) for n in names] if isinstance(names, list) else []


async def _body(request: web.Request) -> bytes:
    if request.content_length and request.content_length > MAX_BYTES:
        raise AnnounceError("the announcement is too large")
    return await request.read()


class SonnounceView(HomeAssistantView):
    """Requires the Sonnounce key or a Home Assistant login."""

    requires_auth = False

    @staticmethod
    def check(request: web.Request) -> web.Response | None:
        """`None` if the call may go through, otherwise the response to give."""
        announcer = _announcer(request)
        if not announcer:
            return _not_ready()
        if request.get(KEY_AUTHENTICATED):
            return None
        if announcer.locked_out(request.remote):
            return _error(
                "too many wrong keys from this address, try again in 15 minutes",
                HTTPStatus.TOO_MANY_REQUESTS,
            )
        if announcer.authorize(request.headers.get("X-Sonnounce-Key"), request.remote):
            return None
        return _error("the key does not match", HTTPStatus.FORBIDDEN)


def _urls(hass) -> tuple[str | None, str | None]:
    def url(**kwargs) -> str | None:
        try:
            return get_url(hass, **kwargs)
        except NoURLAvailableError:
            return None

    return (
        url(allow_internal=False, prefer_cloud=True),
        url(allow_external=False, allow_cloud=False),
    )


def _is_home(request: web.Request) -> bool:
    try:
        address = ipaddress.ip_address(request.remote or "")
    except ValueError:
        return False
    if address.version == 6 and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_private or address.is_loopback or address.is_link_local


def _asked_locally(request: web.Request) -> bool:
    """Whether the phone called an address that only exists at home.

    A second safeguard for `_is_home`. If a reverse proxy runs on the same machine
    (e.g. a tunnel to the internet), a call from outside can look as if it came from
    the machine itself. But it came in on the public name — an IP address on the
    home network, a .local name or the internal address is only used at home.
    """
    host = (request.host or "").rsplit(":", 1)[0].strip("[]").lower()
    if host in ("localhost",) or host.endswith(".local"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        internal = request.app[KEY_HASS].config.internal_url
        return bool(internal) and URL(internal).host == host
    return address.is_private or address.is_loopback or address.is_link_local


NOTIFY_PAIRING = "sonnounce_pairing"


async def _notify(hass: HomeAssistant, which: str) -> None:
    """A notification in Home Assistant, in the user's own language."""
    texts = await async_get_translations(hass, hass.config.language, "exceptions", [DOMAIN])
    prefix = f"component.{DOMAIN}.exceptions."
    title = texts.get(prefix + "notify_title.message", "Sonnounce")
    message = texts.get(prefix + which + ".message")
    if message:
        persistent_notification.async_create(hass, message, title, NOTIFY_PAIRING)


def _is_admin(request: web.Request) -> bool:
    user = request.get(KEY_HASS_USER)
    return bool(request.get(KEY_AUTHENTICATED) and user is not None and user.is_admin)


class PairView(HomeAssistantView):
    """Hands out the key to a new phone or computer. That is the whole pairing.

    Requires an administrator to have opened for it under Configure — or an
    administrator login on the call itself.
    """

    url = "/api/sonnounce/pair"
    name = "api:sonnounce:pair"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app[KEY_HASS]
        announcer = _announcer(request)
        if not announcer:
            return _not_ready()
        if not _is_admin(request):
            if is_cloud_connection(hass) or not _is_home(request) or not _asked_locally(request):
                return _error("pairing is only possible from home", HTTPStatus.FORBIDDEN)
            if not announcer.pairing_open:
                # The app itself says you must be at home. The notification in Home
                # Assistant tells what is actually missing.
                await _notify(hass, "pairing_closed")
                return _error(
                    "pairing is not open: in Home Assistant, open Sonnounce, choose "
                    "Configure and then Add a phone or computer",
                    HTTPStatus.FORBIDDEN,
                )
            announcer.close_pairing()
            await _notify(hass, "paired")
        external, internal = _urls(hass)
        return web.json_response(
            {
                "key": announcer.key,
                "uuid": await instance_id.async_get(hass),
                "name": hass.config.location_name,
                "externalUrl": external,
                "internalUrl": internal,
            },
            headers={"Cache-Control": "no-store"},
        )


class HelloView(HomeAssistantView):
    """No login, so the app can see whether Sonnounce is installed before signing in."""

    url = "/api/sonnounce/hello"
    name = "api:sonnounce:hello"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app[KEY_HASS]
        return web.json_response(
            {
                "app": "sonnounce",
                "version": VERSION,
                "ready": DOMAIN in hass.data,
                "uuid": await instance_id.async_get(hass),
            }
        )


class InfoView(SonnounceView):
    url = "/api/sonnounce/info"
    name = "api:sonnounce:info"

    async def get(self, request: web.Request) -> web.Response:
        if denied := self.check(request):
            return denied
        hass = request.app[KEY_HASS]
        external, internal = _urls(hass)
        return web.json_response(
            {
                "version": VERSION,
                "uuid": await instance_id.async_get(hass),
                "name": hass.config.location_name,
                "ready": DOMAIN in hass.data,
                # The address from outside: Home Assistant Cloud, or the one you have
                # entered yourself. Without it, the app can only be used at home.
                "externalUrl": external,
                "internalUrl": internal,
            }
        )


class SpeakersView(SonnounceView):
    url = "/api/sonnounce/speakers"
    name = "api:sonnounce:speakers"

    async def get(self, request: web.Request) -> web.Response:
        if denied := self.check(request):
            return denied
        announcer = _announcer(request)
        if not announcer:
            return _not_ready()
        try:
            return web.json_response(await announcer.list_speakers())
        except AnnounceError as err:
            return _error(str(err), HTTPStatus.BAD_GATEWAY)


class AnnounceView(SonnounceView):
    url = "/api/sonnounce/announce"
    name = "api:sonnounce:announce"

    async def post(self, request: web.Request) -> web.Response:
        if denied := self.check(request):
            return denied
        announcer = _announcer(request)
        if not announcer:
            return _not_ready()
        q = request.query
        try:
            audio = await _body(request)
            music_volume = _int(q.get("musicVolume"))
            result = await announcer.announce(
                audio,
                content_type=request.content_type or "audio/wav",
                wanted=_names(q.get("speakers")),
                volume=_int(q.get("volume")),
                music_volume=music_volume if music_volume is not None else 2,
                duck=q.get("duck", "true") != "false",
                duration=_seconds(q.get("durationSeconds")),
                host=q.get("host"),
                # The app says no when the announcement is already saved somewhere else.
                archive=q.get("archive", "true") != "false",
            )
        except AnnounceError as err:
            return _error(str(err), HTTPStatus.BAD_GATEWAY)
        return web.json_response(result.as_dict())


class ArchiveView(SonnounceView):
    url = "/api/sonnounce/archive"
    name = "api:sonnounce:archive"

    async def get(self, request: web.Request) -> web.Response:
        if denied := self.check(request):
            return denied
        announcer = _announcer(request)
        if not announcer:
            return _not_ready()
        return web.json_response(await announcer.archive.stats())

    async def post(self, request: web.Request) -> web.Response:
        """A copy from the phone of an announcement it sent itself at home."""
        if denied := self.check(request):
            return denied
        announcer = _announcer(request)
        if not announcer:
            return _not_ready()
        if not announcer.archive.enabled:
            return web.json_response({"saved": False})
        try:
            data = await _body(request)
            saved = await announcer.archive.add(
                data,
                _names(request.query.get("speakers")),
                _seconds(request.query.get("seconds")),
                _float(request.query.get("sent_at")),
            )
        except (AnnounceError, ValueError) as err:
            return _error(str(err))
        return web.json_response({"saved": saved})


class ArchiveListView(SonnounceView):
    url = "/api/sonnounce/archive/list"
    name = "api:sonnounce:archive:list"

    async def get(self, request: web.Request) -> web.Response:
        if denied := self.check(request):
            return denied
        announcer = _announcer(request)
        if not announcer:
            return _not_ready()
        return web.json_response(await announcer.archive.list())


class ArchiveFileView(SonnounceView):
    url = "/api/sonnounce/archive/file/{entry_id}"
    name = "api:sonnounce:archive:file"

    async def get(self, request: web.Request, entry_id: str) -> web.Response:
        if denied := self.check(request):
            return denied
        announcer = _announcer(request)
        if not announcer:
            return _not_ready()
        try:
            data = await announcer.archive.read(entry_id)
        except (ValueError, FileNotFoundError):
            return _error("not found", HTTPStatus.NOT_FOUND)
        return web.Response(body=data, content_type="audio/wav", headers={"Cache-Control": "no-store"})

    async def delete(self, request: web.Request, entry_id: str) -> web.Response:
        if denied := self.check(request):
            return denied
        announcer = _announcer(request)
        if not announcer:
            return _not_ready()
        try:
            await announcer.archive.remove(entry_id)
        except ValueError:
            return _error("not found", HTTPStatus.NOT_FOUND)
        return web.json_response({"deleted": True})


ALL_VIEWS = (
    HelloView,
    PairView,
    InfoView,
    SpeakersView,
    AnnounceView,
    ArchiveView,
    ArchiveListView,
    ArchiveFileView,
)
