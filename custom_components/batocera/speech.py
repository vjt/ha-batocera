"""What is said on the box before a stop, at it, and of yells: the
sentences, and their way from a text-to-speech engine to the box's audio output.

Home Assistant makes the audio with the voice picked in the integration's
options, the daemon plays it (the say topic, see docs/internals.md)."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime
import json
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components import mqtt
from homeassistant.core import HomeAssistant

from .const import CONF_VOICE, CONF_VOICE_LANGUAGE, CONF_VOICE_NAME

if TYPE_CHECKING:
    from .box import Box

_LOGGER = logging.getLogger(__name__)

SAY_TIMEOUT = 30  # seconds an engine gets to make a sentence
SAY_MAX = 512 * 1024  # the daemon plays no bigger audio


def spoken_time(at: datetime) -> str:
    """A time as a voice reads it well: "3 o'clock", "3 oh 5", "3 30"."""
    hour = at.hour % 12 or 12
    if at.minute == 0:
        return f"{hour} o'clock"
    return f"{hour} oh {at.minute}" if at.minute < 10 else f"{hour} {at.minute}"


def spoken_span(minutes: int) -> str:
    """Some minutes: "1 minute", "90 minutes", "one hour", "2 hours"."""
    if minutes and minutes % 60 == 0:
        return "one hour" if minutes == 60 else f"{minutes // 60} hours"
    return "1 minute" if minutes == 1 else f"{minutes} minutes"


def _sentences(*parts: str) -> str:
    """The sentences there are, each starting with a capital."""
    return " ".join(part[0].upper() + part[1:] for part in parts if part)


def again(until: datetime | None, now: datetime) -> str:
    """When games are allowed again, both local: the time, "tomorrow" for a
    later day, nothing when no time says so."""
    if until is None:
        return ""
    if until.date() > now.date():
        return "You can play again tomorrow."
    return f"You can play again at {spoken_time(until)}."


def warning(minutes: int, reason: str, pause: int) -> str:
    """Minutes before the stop that reason brings; pause is the break's."""
    then = {
        "break": f"Then it is time for a break of {spoken_span(pause)}.",
        "limit": "Then no more games today.",
    }.get(reason, "Then it is time to stop.")
    return _sentences(f"{spoken_span(minutes)} left.", then)


def time_up(reason: str, pause: int, until: datetime | None, now: datetime) -> str:
    """The lock came on a running game; pause is the break's, 0 for one
    with no end."""
    what = {
        "break": f"{spoken_span(pause)} of break now." if pause else "A break now.",
        "limit": "That's all for today.",
    }.get(reason, "No more games now.")
    return _sentences("Time is up.", what, again(until, now))


def no_games(until: datetime | None, now: datetime) -> str:
    """A game was launched under a lock."""
    return _sentences("No games now.", again(until, now))


def too_loud(count: int, warnings: int) -> str:
    """The count-th of the warnings that come before a freeze."""
    if count < warnings:
        return f"Too loud. Quieter, please. Warning {count} of {warnings}."
    return "Too loud. Last warning: next time the game stops."


def frozen(minutes: int, game: bool) -> str:
    """A freeze began; game is whether there was one to stop."""
    what = "The game is frozen" if game else "No games"
    return f"Too loud. {what} for {spoken_span(minutes)}."


def thawed() -> str:
    """A freeze is over and games are allowed."""
    return "You can play again. No yelling, please, or the game stops again."


async def async_say(hass: HomeAssistant, box: Box, text: str) -> None:
    """Have the options' voice make text as an MP3, and the box play it.
    A voice that cannot is a line in the log: nothing waits for a sentence."""
    options = box.entry.options
    asked: dict[str, Any] = {"preferred_format": "mp3"}
    if name := options.get(CONF_VOICE_NAME):
        asked["voice"] = name
    try:
        from homeassistant.components import tts  # an after-dependency

        media = tts.generate_media_source_id(
            hass,
            text,
            engine=options.get(CONF_VOICE),
            language=options.get(CONF_VOICE_LANGUAGE),
            options=asked,
        )
        async with asyncio.timeout(SAY_TIMEOUT):
            extension, audio = await tts.async_get_media_source_audio(hass, media)
    except Exception as err:  # the engine is whatever the user picked
        _LOGGER.warning("%s: cannot say %r: %s", box.name, text, str(err) or type(err).__name__)
        return
    if extension != "mp3" or not 0 < len(audio) <= SAY_MAX:
        _LOGGER.warning(
            "%s: cannot say %r: the voice made %d bytes of %s",
            box.name, text, len(audio), extension,
        )
        return
    payload = json.dumps({"audio": base64.b64encode(audio).decode("ascii")})
    await mqtt.async_publish(hass, f"{box.prefix}/say", payload, 1, False)
