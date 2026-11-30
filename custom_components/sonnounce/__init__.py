"""Sonnounce — the Home Assistant part.

The phone app talks directly to the speakers itself, and that is still the path
used at home. This integration exists for the same reason as the Homey app:
when the phone is not on the home network, the speaker cannot fetch the audio
from it. Home Assistant is in the house, so it can serve the file meanwhile.

The announcement goes phone → Home Assistant remote access → Home Assistant →
the speaker fetches it locally. The audio never lands anywhere public.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType

from .announcer import Announcer
from .archive import Archive
from .clips import ClipView
from .const import (
    CONF_ARCHIVE_DAYS,
    CONF_ARCHIVE_ENABLED,
    CONF_SPEAKER_HOST,
    DEFAULT_ARCHIVE_DAYS,
    DOMAIN,
)
from .views import ALL_VIEWS

# Sonnounce is set up in the UI, not in configuration.yaml.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """The endpoints are registered right away and stay registered.

    Home Assistant cannot remove an endpoint again, so they check themselves
    whether the integration is set up, and answer politely if it is not.
    """
    for view in ALL_VIEWS:
        hass.http.register_view(view())
    hass.http.register_view(ClipView(lambda: getattr(hass.data.get(DOMAIN), "clips", None)))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    options = entry.options
    archive = Archive(
        hass,
        enabled=bool(options.get(CONF_ARCHIVE_ENABLED, False)),
        keep_days=int(options.get(CONF_ARCHIVE_DAYS, DEFAULT_ARCHIVE_DAYS)),
    )
    await archive.init()

    announcer = Announcer(hass, archive, options.get(CONF_SPEAKER_HOST))
    await announcer.async_start()
    hass.data[DOMAIN] = announcer

    async def check(_now=None) -> None:
        await announcer.check_reachable()

    entry.async_on_unload(async_track_time_interval(hass, check, timedelta(minutes=5)))
    entry.async_on_unload(
        async_track_time_interval(hass, lambda _now: hass.async_create_task(archive.prune()), timedelta(days=1))
    )
    entry.async_on_unload(entry.add_update_listener(_options_changed))
    entry.async_create_background_task(hass, check(), "sonnounce first check")
    return True


async def _options_changed(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    announcer: Announcer | None = hass.data.pop(DOMAIN, None)
    if announcer:
        await announcer.async_stop()
    return True
