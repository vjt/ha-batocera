"""A frozen game as Home Assistant shows it: the lock, the thaw, End freeze."""

from datetime import timedelta
from unittest.mock import patch

import pytest

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.batocera.box import Box, BoxError

from conftest import MARIO, publish_catalog
from test_break import LOCK_ON, STOP, lock, played, rule
from test_entities import call, fire, play, playtime, published, report_frozen
from test_launch import launch
from test_speech import advance, asked, tts, voice  # noqa: F401 (tts: a fixture)

END = "button.arcade_end_freeze"
THAWED = "You can play again. No yelling, please, or the game stops again."


def in_minutes(minutes):
    return dt_util.now() + timedelta(minutes=minutes)


async def freeze(hass, minutes=2):
    """What the box says once it has frozen the game."""
    until = in_minutes(minutes)
    await report_frozen(hass, (dt_util.now(), until), until=until)
    return until


async def thaw(hass):
    """And once thawed with no game."""
    fire(hass, "frozen", "")
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_freeze_locks_with_its_reason(hass, mqtt_mock, setup, freezer):
    await play(hass)
    mqtt_mock.async_publish.reset_mock()
    await freeze(hass)
    assert lock(hass) == (True, "yell", "2026-03-02T10:02:00-08:00")
    await advance(hass, freezer, seconds=119)
    assert lock(hass)[0]
    await advance(hass, freezer, seconds=1)
    assert lock(hass) == (False, None, None)
    assert published(mqtt_mock) == []  # no lock, no stop


async def test_another_lock_wins(hass, mqtt_mock, setup, tts, freezer):
    await voice(hass, setup)
    # A lock that came and went before the game: not what caught it.
    await call(hass, "switch", "turn_on", "switch.arcade_manual_lock")
    await call(hass, "switch", "turn_off", "switch.arcade_manual_lock")
    await advance(hass, freezer, minutes=20)
    await play(hass, minutes_ago=15)
    await freeze(hass, 5)
    mqtt_mock.async_publish.reset_mock()
    await call(hass, "number", "set_value", "number.arcade_daily_limit", value=10)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert lock(hass) == (True, "limit", "2026-03-03T00:00:00-08:00")
    assert published(mqtt_mock)[:2] == [LOCK_ON, STOP]
    # The game was running when the limit came, frozen or not.
    assert asked(tts) == ["Time is up. That's all for today. You can play again tomorrow."]


async def test_the_later_of_two_ends(hass, mqtt_mock, setup):
    await rule(hass)
    await played(hass, -35, -5)  # a break until 10:05
    await freeze(hass, 15)
    assert lock(hass) == (True, "break", "2026-03-02T10:15:00-08:00")


async def test_no_launch_while_frozen(hass, mqtt_mock, setup, daemon):
    daemon.answers["launch"] = {"ok": True}  # an unanswered one never times out here
    await publish_catalog(hass)
    fire(hass, "availability", "online")
    fire(hass, "state", "idle")
    await freeze(hass)
    with pytest.raises(ServiceValidationError) as err:
        await launch(hass, f"game:snes:{MARIO}")
    assert err.value.translation_key == "locked_yell"
    assert err.value.translation_placeholders == {"name": "Arcade", "until": "10:02"}
    assert daemon.requests == []


async def test_no_pause_while_frozen(hass, mqtt_mock, setup, daemon):
    daemon.answers["pause"] = {"ok": False, "error": "frozen"}
    await play(hass)
    with pytest.raises(HomeAssistantError) as err:
        await call(hass, "media_player", "media_pause", "media_player.arcade")
    assert err.value.translation_key == "pause_frozen"


async def test_the_thaw_is_said(hass, mqtt_mock, setup, freezer, tts):
    await voice(hass, setup)
    await report_frozen(hass, (in_minutes(-2), in_minutes(-1)))  # thawed before
    await hass.async_block_till_done(wait_background_tasks=True)
    assert asked(tts) == []

    await freeze(hass)
    await thaw(hass)
    assert asked(tts) == [THAWED]

    # The lock can lift here before the box says it thawed.
    await freeze(hass)
    await advance(hass, freezer, minutes=2)
    await report_frozen(hass, (in_minutes(-2), dt_util.now()))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert asked(tts) == [THAWED] * 2

    await call(hass, "switch", "turn_on", "switch.arcade_manual_lock")
    await freeze(hass)
    await thaw(hass)
    assert asked(tts) == [THAWED] * 2


async def test_end_freeze_waits_to_be_enabled(hass, mqtt_mock, setup):
    entity = er.async_get(hass).async_get(END)
    assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def press(hass, user=None):
    await hass.services.async_call(
        "button", "press", {"entity_id": END}, blocking=True,
        context=Context(user_id=user.id if user else None),
    )
    await hass.async_block_till_done()


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_end_freeze(hass, mqtt_mock, setup, daemon, hass_admin_user, kid):
    hass.config_entries.async_update_entry(setup, options={"control_users": [kid.id]})
    assert hass.states.get(END).state == STATE_UNAVAILABLE
    await freeze(hass)
    assert hass.states.get(END).state != STATE_UNAVAILABLE
    with pytest.raises(Unauthorized):
        await press(hass, kid)
    assert daemon.requests == []

    daemon.answers["thaw"] = {"ok": True}
    await press(hass, hass_admin_user)
    assert [r["op"] for r in daemon.requests] == ["thaw"]
    # The box's word ends it, not the answer.
    assert hass.states.get("binary_sensor.arcade_locked").state == STATE_ON
    await thaw(hass)
    assert hass.states.get("binary_sensor.arcade_locked").state == STATE_OFF
    assert hass.states.get(END).state == STATE_UNAVAILABLE


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_thaw_the_box_does_not_do(hass, mqtt_mock, setup, daemon):
    async def failed(reason):
        with pytest.raises(HomeAssistantError) as err:
            await press(hass)
        assert err.value.translation_key == "thaw_failed"
        assert err.value.translation_placeholders == {"name": "Arcade", "reason": reason}

    await freeze(hass)
    daemon.answers["thaw"] = {"ok": False, "error": "bad_request"}
    await failed("bad_request")
    with patch.object(Box, "async_request", side_effect=BoxError("timeout")):
        await failed("timeout")


async def test_a_restart_mid_freeze(hass, mqtt_mock, setup):
    """What the box retains is enough: nothing of a freeze's end is stored."""
    until, start = in_minutes(5), in_minutes(-10)
    await report_frozen(hass, (start, until), until=until)
    await play(hass, minutes_ago=20)
    assert await hass.config_entries.async_unload(setup.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(setup.entry_id)
    await hass.async_block_till_done()
    assert lock(hass) == (False, None, None)  # nothing heard from the box yet
    # The freeze before the box says it is online: retained, in no order.
    await report_frozen(hass, (start, until), until=until)
    await play(hass, minutes_ago=20)
    assert lock(hass) == (True, "yell", "2026-03-02T10:05:00-08:00")
    assert playtime(hass) == 10


async def online(hass, state="online"):
    fire(hass, "availability", state)
    await hass.async_block_till_done()


async def test_a_power_cut_mid_freeze(hass, mqtt_mock, setup, freezer, tts):
    """The broker keeps the freeze of a box that is gone, until the box, back,
    says there is none."""
    await voice(hass, setup)
    await play(hass)
    await freeze(hass, 15)
    await online(hass, "offline")
    assert lock(hass) == (False, None, None)
    await advance(hass, freezer, days=2)
    await online(hass)
    await thaw(hass)
    assert lock(hass) == (False, None, None)
    assert asked(tts) == []


async def test_the_freeze_of_a_box_that_is_off_is_not_shown(hass, mqtt_mock, setup):
    """At Home Assistant's start the will can come before what was retained."""
    await online(hass, "offline")
    await freeze(hass, 15)
    assert lock(hass) == (False, None, None)


async def test_a_network_blip_mid_freeze(hass, mqtt_mock, setup, tts):
    await voice(hass, setup)
    await play(hass)
    until = await freeze(hass, 5)
    await online(hass, "offline")
    assert lock(hass) == (False, None, None)
    await online(hass)
    await report_frozen(hass, (dt_util.now(), until), until=until)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert lock(hass) == (True, "yell", "2026-03-02T10:05:00-08:00")
    assert asked(tts) == []


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        "[1]",
        '{"until": "2026-03-02T10:05:00", "session": []}',  # naive
        '{"until": "2026-13-02T10:05:00-08:00", "session": []}',
        '{"until": 5, "session": "all"}',
        '{"until": "2026-03-02T09:55:00-08:00", "session": []}',  # over
    ],
)
async def test_what_is_no_freeze_is_dropped(hass, mqtt_mock, setup, caplog, payload):
    fire(hass, "frozen", payload)
    await hass.async_block_till_done()
    assert lock(hass) == (False, None, None)
    assert "Traceback" not in caplog.text
