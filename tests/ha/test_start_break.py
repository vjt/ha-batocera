"""A break started by hand: its lock, its end, and what else ends it."""

from datetime import timedelta

import pytest

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.exceptions import Unauthorized

from conftest import NOW
from test_break import LOCK_OFF, LOCK_ON, STOP, at, left, lock, move_to, played, rule, stored
from test_entities import advance, call, end, fire, play, published
from test_reset import NEW_BLOCK, RESET_PLAYTIME, press

START_BREAK = "button.arcade_start_break"
UNTIL = "2026-03-02T10:10:00-08:00"  # NOW and a break of 10


def available(hass):
    return hass.states.get(START_BREAK).state != STATE_UNAVAILABLE


async def test_with_no_length_a_break_until_a_new_block(hass, mqtt_mock, setup, freezer):
    assert available(hass)  # Break is 0
    mqtt_mock.async_publish.reset_mock()
    await press(hass, START_BREAK)
    assert lock(hass) == (True, "break", None)
    assert published(mqtt_mock) == [LOCK_ON]
    await advance(hass, freezer, hours=5)
    assert lock(hass) == (True, "break", None)
    await rule(hass, block=0, pause=10)  # a length set meanwhile ends nothing
    assert lock(hass) == (True, "break", None)
    await press(hass, RESET_PLAYTIME)
    assert lock(hass) == (True, "break", None)
    await press(hass, NEW_BLOCK)
    assert lock(hass) == (False, None, None)
    assert published(mqtt_mock) == [LOCK_ON, LOCK_OFF]


async def test_a_break_with_no_end_names_no_time_whatever_else_locks(hass, mqtt_mock, setup):
    await call(hass, "time", "set_value", "time.arcade_allowed_from", time="08:00:00")
    await call(hass, "time", "set_value", "time.arcade_allowed_until", time="09:00:00")
    assert lock(hass) == (True, "window", "2026-03-03T08:00:00-08:00")
    await press(hass, START_BREAK)
    assert lock(hass) == (True, "window", None)


async def test_a_new_block_after_a_break_with_no_end(hass, mqtt_mock, setup, freezer):
    await rule(hass, block=30, pause=0)  # no blocks without a break length
    started = await play(hass, minutes_ago=20)
    mqtt_mock.async_publish.reset_mock()
    await press(hass, START_BREAK)
    assert published(mqtt_mock) == [LOCK_ON, STOP]
    await advance(hass, freezer, seconds=5)
    await end(hass, started)
    await advance(hass, freezer, minutes=2)
    await press(hass, NEW_BLOCK)
    assert lock(hass) == (False, None, None)


async def test_a_break_from_now(hass, mqtt_mock, setup, freezer):
    await rule(hass, block=0, pause=10)
    mqtt_mock.async_publish.reset_mock()
    await press(hass, START_BREAK)
    assert lock(hass) == (True, "break", UNTIL)
    assert published(mqtt_mock) == [LOCK_ON]
    # It lifts at that instant.
    await move_to(hass, freezer, at(10) - timedelta(seconds=1))
    assert lock(hass)[0]
    await advance(hass, freezer, seconds=1)
    assert lock(hass) == (False, None, None)
    assert published(mqtt_mock) == [LOCK_ON, LOCK_OFF]


async def test_only_admins_start_a_break(hass, mqtt_mock, setup, hass_admin_user, kid):
    await rule(hass, block=0, pause=10)
    # allowed to play is not allowed to stop the others' play
    hass.config_entries.async_update_entry(setup, options={"control_users": [kid.id]})
    with pytest.raises(Unauthorized):
        await press(hass, START_BREAK, kid)
    assert lock(hass) == (False, None, None)
    await press(hass, START_BREAK, hass_admin_user)
    assert lock(hass) == (True, "break", UNTIL)


async def test_the_game_stops_and_the_block_starts_over(hass, mqtt_mock, setup, freezer):
    await rule(hass)  # blocks of 30, breaks of 10
    started = await play(hass, minutes_ago=20)
    assert left(hass) == 10
    mqtt_mock.async_publish.reset_mock()
    await press(hass, START_BREAK)
    assert published(mqtt_mock) == [LOCK_ON, STOP]
    # The game takes its time to close: the break does not move with it.
    await advance(hass, freezer, seconds=5)
    await end(hass, started)
    assert lock(hass) == (True, "break", UNTIL)
    await move_to(hass, freezer, at(10))
    assert lock(hass) == (False, None, None)
    await play(hass)
    assert left(hass) == 30  # the 20 minutes before count for no block


async def test_a_new_block_ends_it_and_a_new_day_does_not(hass, mqtt_mock, setup):
    await rule(hass, block=0, pause=10)
    await press(hass, START_BREAK)
    await press(hass, RESET_PLAYTIME)
    assert lock(hass) == (True, "break", UNTIL)
    await press(hass, NEW_BLOCK)
    assert lock(hass) == (False, None, None)


async def test_the_later_end_of_two_breaks(hass, mqtt_mock, setup):
    await rule(hass)
    await played(hass, -35, -5)
    assert lock(hass) == (True, "break", "2026-03-02T10:05:00-08:00")
    await press(hass, START_BREAK)
    assert lock(hass) == (True, "break", UNTIL)
    await press(hass, NEW_BLOCK)  # ends both
    assert lock(hass) == (False, None, None)


async def test_the_daily_limit_hides_it(hass, mqtt_mock, setup):
    await rule(hass, block=0, pause=10)
    await call(hass, "number", "set_value", "number.arcade_daily_limit", value=30)
    await played(hass, -35, -5)
    await press(hass, START_BREAK)
    assert lock(hass) == (True, "limit", "2026-03-03T00:00:00-08:00")
    await press(hass, RESET_PLAYTIME)
    assert lock(hass) == (True, "break", UNTIL)


async def test_a_break_past_the_window_s_end_lasts_until_it_opens(
    hass, mqtt_mock, setup, freezer
):
    await rule(hass, block=0, pause=10)
    await call(hass, "time", "set_value", "time.arcade_allowed_from", time="08:00:00")
    await call(hass, "time", "set_value", "time.arcade_allowed_until", time="10:05:00")
    await press(hass, START_BREAK)
    assert lock(hass) == (True, "break", "2026-03-03T08:00:00-08:00")
    await advance(hass, freezer, minutes=6)
    assert lock(hass) == (True, "window", "2026-03-03T08:00:00-08:00")


async def test_a_restart_keeps_it(hass, mqtt_mock, setup, hass_storage, freezer):
    await rule(hass, block=0, pause=10)
    await press(hass, START_BREAK)
    await advance(hass, freezer, seconds=5)
    data = hass_storage[f"batocera.{setup.entry_id}"]["data"]
    assert (data["break_until"], data["break_open"]) == (UNTIL, False)
    await press(hass, NEW_BLOCK)
    await rule(hass, block=0, pause=0)
    await press(hass, START_BREAK)
    await advance(hass, freezer, seconds=5)
    data = hass_storage[f"batocera.{setup.entry_id}"]["data"]
    assert (data["break_until"], data["break_open"]) == (None, True)


async def test_a_restart_in_the_break(hass, mqtt_mock, entry, hass_storage, freezer):
    freezer.move_to(NOW)
    stored(hass_storage, entry, [], play_break=10, break_until=at(5).isoformat())
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    fire(hass, "availability", "online")
    fire(hass, "state", "idle")
    await hass.async_block_till_done()
    assert lock(hass) == (True, "break", "2026-03-02T10:05:00-08:00")
    await move_to(hass, freezer, at(5))
    assert lock(hass) == (False, None, None)


async def test_a_restart_in_a_break_with_no_end(hass, mqtt_mock, entry, hass_storage, freezer):
    freezer.move_to(NOW)
    stored(hass_storage, entry, [], break_open=True)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    fire(hass, "availability", "online")
    fire(hass, "state", "idle")
    await hass.async_block_till_done()
    assert lock(hass) == (True, "break", None)
