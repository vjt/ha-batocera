"""What the box says before a stop and at it: the sentences, the voice of
the options, and the audio on the say topic."""

import asyncio
import base64
from datetime import timedelta
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from homeassistant import components
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.batocera import speech

from conftest import TOPIC, suggested
from test_break import LOCK_ON, STOP, played, rule
from test_entities import call, end, play, published
from test_reset import press

MP3 = b"ID3 not really an mp3"
MEDIA = "media-source://tts/tts.lessac?message=x"
SAY = (f"{TOPIC}/say", json.dumps({"audio": base64.b64encode(MP3).decode()}), False)
VOICE = {"voice": "tts.lessac"}


@pytest.fixture
def tts():
    """Home Assistant's tts, its two functions faked: the real one wants
    ffmpeg and more than these tests install."""
    fake = SimpleNamespace(
        generate_media_source_id=Mock(return_value=MEDIA),
        async_get_media_source_audio=AsyncMock(return_value=("mp3", MP3)),
    )
    with patch.dict(sys.modules, {"homeassistant.components.tts": fake}), patch.object(
        components, "tts", fake, create=True
    ):
        yield fake


def asked(tts):
    """The sentences the voice was asked for."""
    return [c.args[1] for c in tts.generate_media_source_id.call_args_list]


async def voice(hass, entry, **options):
    hass.config_entries.async_update_entry(entry, options={**VOICE, **options})
    await hass.async_block_till_done()


async def advance(hass, freezer, **delta):
    """As test_entities', waiting for the sentence too."""
    freezer.tick(timedelta(**delta))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def local(clock, day="2026-03-02"):
    return dt_util.parse_datetime(f"{day}T{clock}-08:00")


@pytest.mark.parametrize(
    ("clock", "spoken"),
    [("15:00:00", "3 o'clock"), ("15:05:00", "3 oh 5"), ("15:30:00", "3 30"),
     ("09:45:00", "9 45"), ("12:00:00", "12 o'clock"), ("00:10:00", "12 10")],
)
def test_times_as_spoken(clock, spoken):
    assert speech.spoken_time(local(clock)) == spoken


@pytest.mark.parametrize(
    ("minutes", "spoken"),
    [(1, "1 minute"), (10, "10 minutes"), (60, "one hour"), (90, "90 minutes"),
     (120, "2 hours")],
)
def test_spans_as_spoken(minutes, spoken):
    assert speech.spoken_span(minutes) == spoken


def test_sentences():
    now, until = local("13:30:00"), local("15:30:00")
    tomorrow = local("08:00:00", "2026-03-03")
    assert speech.warning(10, "break", 120) == (
        "10 minutes left. Then it is time for a break of 2 hours.")
    assert speech.warning(10, "limit", 120) == "10 minutes left. Then no more games today."
    assert speech.warning(1, "window", 0) == "1 minute left. Then it is time to stop."
    assert speech.warning(60, "window", 0) == "One hour left. Then it is time to stop."
    assert speech.time_up("break", 120, until, now) == (
        "Time is up. 2 hours of break now. You can play again at 3 30.")
    assert speech.time_up("break", 60, tomorrow, now) == (
        "Time is up. One hour of break now. You can play again tomorrow.")
    assert speech.time_up("break", 0, None, now) == "Time is up. A break now."
    assert speech.time_up("limit", 0, tomorrow, now) == (
        "Time is up. That's all for today. You can play again tomorrow.")
    assert speech.time_up("window", 0, tomorrow, now) == (
        "Time is up. No more games now. You can play again tomorrow.")
    assert speech.time_up("manual", 0, None, now) == "Time is up. No more games now."
    assert speech.no_games(until, now) == "No games now. You can play again at 3 30."
    assert speech.no_games(None, now) == "No games now."


async def test_the_warning_and_the_stop_are_said(hass, mqtt_mock, setup, freezer, tts):
    await voice(hass, setup, voice_language="en-US", voice_name="lessac")
    await rule(hass, 30, 120)
    await call(hass, "number", "set_value", "number.arcade_warning", value=10)
    await play(hass, minutes_ago=15)
    assert asked(tts) == []

    mqtt_mock.async_publish.reset_mock()
    await advance(hass, freezer, minutes=5)
    tts.generate_media_source_id.assert_called_once_with(
        hass,
        "10 minutes left. Then it is time for a break of 2 hours.",
        engine="tts.lessac",
        language="en-US",
        options={"preferred_format": "mp3", "voice": "lessac"},
    )
    tts.async_get_media_source_audio.assert_awaited_once_with(hass, MEDIA)
    assert published(mqtt_mock) == [SAY]  # not retained

    # The lock and the stop first: they never wait for the voice.
    mqtt_mock.async_publish.reset_mock()
    await advance(hass, freezer, minutes=10, seconds=30)  # 10:15:30
    assert published(mqtt_mock) == [LOCK_ON, STOP, SAY]
    assert asked(tts)[1:] == ["Time is up. 2 hours of break now. You can play again at 12 16."]

    # A game that does not close is told again with each stop.
    await advance(hass, freezer, minutes=1)
    assert published(mqtt_mock) == [LOCK_ON, STOP, SAY, STOP, SAY]


async def test_the_voice_s_own_language_and_voice(hass, mqtt_mock, setup, freezer, tts):
    await voice(hass, setup)
    await call(hass, "number", "set_value", "number.arcade_daily_limit", value=30)
    await play(hass, minutes_ago=26)
    await hass.async_block_till_done(wait_background_tasks=True)
    tts.generate_media_source_id.assert_called_once_with(
        hass,
        "4 minutes left. Then no more games today.",
        engine="tts.lessac",
        language=None,
        options={"preferred_format": "mp3"},
    )
    await advance(hass, freezer, minutes=4)
    assert asked(tts)[1:] == ["Time is up. That's all for today. You can play again tomorrow."]


async def test_a_launch_under_the_lock_is_told_once_a_minute(
    hass, mqtt_mock, setup, freezer, tts
):
    await voice(hass, setup)
    await rule(hass)
    await played(hass, -35, -5)  # a break until 10:05
    await advance(hass, freezer, seconds=10)
    started = await play(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert asked(tts) == ["No games now. You can play again at 10 oh 5."]
    await advance(hass, freezer, seconds=5)
    await end(hass, started)

    await advance(hass, freezer, seconds=20)
    started = await play(hass)
    await advance(hass, freezer, seconds=5)
    await end(hass, started)
    assert len(asked(tts)) == 1

    await advance(hass, freezer, seconds=40)
    await play(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(asked(tts)) == 2


async def test_the_manual_lock_names_no_time(hass, mqtt_mock, setup, freezer, tts):
    await voice(hass, setup)
    started = await play(hass, minutes_ago=5)
    await call(hass, "switch", "turn_on", "switch.arcade_manual_lock")
    await end(hass, started)
    await advance(hass, freezer, seconds=70)
    await play(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert asked(tts) == ["Time is up. No more games now.", "No games now."]


async def test_a_break_with_no_end_names_no_time(hass, mqtt_mock, setup, freezer, tts):
    await voice(hass, setup)
    started = await play(hass, minutes_ago=5)
    await press(hass, "button.arcade_start_break")  # Break is 0: until a new block
    await end(hass, started)
    await call(hass, "number", "set_value", "number.arcade_break", value=10)
    await advance(hass, freezer, seconds=70)
    await play(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert asked(tts) == ["Time is up. A break now.", "No games now."]


async def test_without_a_voice_nothing_is_said(hass, mqtt_mock, setup, freezer, tts):
    warnings = async_capture_events(hass, "batocera_warning")
    await call(hass, "number", "set_value", "number.arcade_daily_limit", value=30)
    await play(hass, minutes_ago=26)
    await advance(hass, freezer, minutes=4)
    assert len(warnings) == 1
    assert published(mqtt_mock)[-2:] == [LOCK_ON, STOP]
    assert asked(tts) == []


async def never(*args):
    await asyncio.Event().wait()


@pytest.mark.parametrize(
    ("function", "fails"),
    [("generate_media_source_id", {"side_effect": HomeAssistantError("No such engine")}),
     ("generate_media_source_id", {"side_effect": KeyError("tts_manager")}),
     ("async_get_media_source_audio", {"side_effect": HomeAssistantError("No audio")}),
     ("async_get_media_source_audio", {"side_effect": never}),
     ("async_get_media_source_audio", {"return_value": ("wav", b"RIFF")}),
     ("async_get_media_source_audio", {"return_value": ("mp3", b"")}),
     ("async_get_media_source_audio", {"return_value": ("mp3", b"x" * (speech.SAY_MAX + 1))})],
)
async def test_a_voice_that_fails_is_a_warning_in_the_log(
    hass, mqtt_mock, setup, freezer, tts, caplog, function, fails
):
    getattr(tts, function).configure_mock(**fails)
    await voice(hass, setup)
    await play(hass, minutes_ago=5)
    mqtt_mock.async_publish.reset_mock()
    await call(hass, "switch", "turn_on", "switch.arcade_manual_lock")
    assert published(mqtt_mock) == [LOCK_ON, STOP]  # whatever the voice does
    await advance(hass, freezer, seconds=speech.SAY_TIMEOUT + 1)
    assert published(mqtt_mock) == [LOCK_ON, STOP]
    assert "Arcade: cannot say 'Time is up. No more games now.'" in caplog.text


async def test_the_options_take_and_drop_the_voice(hass, mqtt_mock, setup):
    result = await hass.config_entries.options.async_init(setup.entry_id)
    assert suggested(result)["voice"] is None
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"control_users": [], "voice": "tts.lessac", "voice_language": " en-US "},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup.options == {
        "control_users": [], "voice": "tts.lessac", "voice_language": "en-US"}

    result = await hass.config_entries.options.async_init(setup.entry_id)
    shown = suggested(result)
    assert (shown["voice"], shown["voice_language"], shown["voice_name"]) == (
        "tts.lessac", "en-US", None)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"control_users": []}
    )
    assert setup.options == {"control_users": []}
