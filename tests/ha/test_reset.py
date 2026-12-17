"""A new block or a new day of play, given by hand."""

import pytest

from homeassistant.core import Context
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_capture_events

from conftest import NOW
from test_break import LOCK_OFF, at, left, lock, played, rule, stored
from test_entities import advance, call, end, fire, play, playtime, published

NEW_BLOCK = "button.arcade_end_break"
RESET_PLAYTIME = "button.arcade_reset_playtime_today"


async def press(hass, entity_id, user=None):
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True,
        context=Context(user_id=user.id if user else None),
    )
    await hass.async_block_till_done()


async def test_only_admins_reset(hass, mqtt_mock, setup, hass_admin_user, kid):
    await rule(hass)
    await played(hass, -35, -5)
    # allowed to play is not allowed to play more
    hass.config_entries.async_update_entry(setup, options={"control_users": [kid.id]})
    for entity_id in (NEW_BLOCK, RESET_PLAYTIME):
        with pytest.raises(Unauthorized):
            await press(hass, entity_id, kid)
    assert lock(hass)[:2] == (True, "break")
    assert playtime(hass) == 30
    await press(hass, RESET_PLAYTIME, hass_admin_user)
    assert playtime(hass) == 0
    await press(hass, NEW_BLOCK, hass_admin_user)
    assert lock(hass) == (False, None, None)


async def test_the_old_name_keeps_its_entity_id(hass, mqtt_mock, entry, freezer):
    """New play block is End break now: a box set up before keeps its id."""
    er.async_get(hass).async_get_or_create(
        "button", "batocera", f"{entry.entry_id}_new_block",
        config_entry=entry, suggested_object_id="arcade_new_play_block",
    )
    freezer.move_to(NOW)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get("button.arcade_new_play_block")
    assert state.attributes["friendly_name"] == "Arcade End break"
    assert hass.states.get(NEW_BLOCK) is None


async def test_a_new_block_ends_the_break(hass, mqtt_mock, setup):
    await rule(hass)
    await played(hass, -35, -5)
    assert lock(hass) == (True, "break", "2026-03-02T10:05:00-08:00")
    mqtt_mock.async_publish.reset_mock()
    await press(hass, NEW_BLOCK)
    assert lock(hass) == (False, None, None)
    assert published(mqtt_mock) == [LOCK_OFF]
    await play(hass)
    assert left(hass) == 30


async def test_a_new_block_mid_game_warns_again(hass, mqtt_mock, setup, freezer):
    warnings = async_capture_events(hass, "batocera_warning")
    await rule(hass)
    await play(hass, minutes_ago=26)
    assert left(hass) == 4
    assert len(warnings) == 1
    await press(hass, NEW_BLOCK)
    assert left(hass) == 30  # the game's 26 minutes count for no block
    await advance(hass, freezer, minutes=26)
    assert [e.data["minutes_left"] for e in warnings] == [4, 4]
    await advance(hass, freezer, minutes=4, seconds=1)
    assert lock(hass)[:2] == (True, "break")


async def test_a_restart_keeps_the_new_block(hass, mqtt_mock, entry, hass_storage, freezer):
    freezer.move_to(NOW)
    stored(hass_storage, entry, [(-35, -5)], play_block=30, play_break=10,
           warn_before=5, block_from=at(-2).isoformat())
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    fire(hass, "availability", "online")
    fire(hass, "state", "idle")
    await hass.async_block_till_done()
    assert lock(hass) == (False, None, None)
    await play(hass)
    assert left(hass) == 30


async def test_reset_playtime_lifts_the_daily_limit(hass, mqtt_mock, setup, freezer):
    await call(hass, "number", "set_value", "number.arcade_daily_limit", value=60)
    await played(hass, -70, -5)
    assert playtime(hass) == 65
    assert lock(hass)[:2] == (True, "limit")
    await press(hass, RESET_PLAYTIME)
    assert lock(hass) == (False, None, None)
    assert playtime(hass) == 0
    await played(hass, -70, -5)  # reported again: nothing to add
    assert playtime(hass) == 0
    started = await play(hass)
    await advance(hass, freezer, minutes=20)
    assert playtime(hass) == 20
    await end(hass, started)
    assert playtime(hass) == 20


async def test_reset_playtime_mid_game(hass, mqtt_mock, setup, freezer):
    started = await play(hass, minutes_ago=30)
    assert playtime(hass) == 30
    await press(hass, RESET_PLAYTIME)
    assert playtime(hass) == 0
    await advance(hass, freezer, minutes=10)
    assert playtime(hass) == 10
    await end(hass, started)
    assert playtime(hass) == 10
