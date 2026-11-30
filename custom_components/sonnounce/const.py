"""Constants for Sonnounce."""

from __future__ import annotations

DOMAIN = "sonnounce"
VERSION = "2.3.2"

# Options, set under Configure on the integration.
CONF_ARCHIVE_ENABLED = "archive_enabled"
CONF_ARCHIVE_DAYS = "archive_days"
CONF_SPEAKER_HOST = "speaker_host"
# Not an option but a button: creates a new key, so every phone has to add
# Home Assistant again.
CONF_RESET_KEY = "reset_key"

# How long a new phone can be added after someone has chosen "Add a phone or
# computer" under Configure.
PAIRING_SECONDS = 5 * 60

# Wrong keys: this many from the same sender, and that sender is locked out
# for a quarter of an hour.
MAX_FAILURES = 20
LOCKOUT_SECONDS = 15 * 60

DEFAULT_ARCHIVE_DAYS = 30

# Events automations can build on — Home Assistant's answer to Homey's flow
# cards.
EVENT_PLAYED = "sonnounce_played"
EVENT_FAILED = "sonnounce_failed"
EVENT_SPEAKERS_LOST = "sonnounce_speakers_lost"
EVENT_SPEAKERS_FOUND = "sonnounce_speakers_found"

# Five minutes of 22 kHz, 16-bit mono audio is about 13 MB. Home Assistant
# itself accepts up to 16 MB in one request.
MAX_BYTES = 16 * 1024 * 1024

# The path the speakers fetch the announcement from. It must be reachable
# without login, since a speaker has no login; the id is random and lives for
# only two minutes.
CLIP_PATH = "/api/sonnounce/clip"
