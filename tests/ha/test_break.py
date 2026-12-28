"""A break after a block of play: the rule, its lock, and when it lifts."""

from datetime import timedelta

import pytest

from homeassistant.const import STATE_ON
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.batocera.box import Block, play_block
from custom_components.batocera.stats import Session

from conftest import MARIO, NOW, TOPIC, publish_catalog
from test_entities import (
    advance,
    ago,
    back_idle,
    call,
    end,
    fire,
    play,
    playtime,
    published,
    report_frozen,
    session,
)
from test_launch import launch

MINUTE = timedelta(minutes=1)
T = dt_util.parse_datetime(NOW)
LOCK_ON = (f"{TOPIC}/lock", "ON", True)
LOCK_OFF = (f"{TOPIC}/lock", "OFF", True)
STOP = (f"{TOPIC}/cmd", "stop", False)


def at(minutes):
    return T + minutes * MINUTE


@pytest.mark.parametrize(
    ("spans", "now", "minutes", "until"),
    [
        ([], 0, 0, None),
        ([(0, 10)], 12, 10, None),
        ([(0, 10), (15, 25)], 25, 20, None),  # a short pause joins them
        ([(0, 10), (20, 25)], 25, 5, None),  # one as long as the break starts over
        ([(0, 10)], 20, 0, None),  # and so does that long since the last play
        ([(0, 10), (15, 35)], 36, 30, 45),  # filled: a break from the end of the play
        ([(0, 31)], 31, 31, 41),  # still running: the break moves with it
        ([(0, 10), (15, 35), (37, 38)], 40, 30, 45),  # launched in the break: nothing moves
        ([(0, 30), (35, 47)], 47, 7, None),  # what ran past the break's end is new play
        ([(0, 30)], 40, 0, None),  # the break is over
        ([(0, 30), (33, 34), (41, 46)], 46, 5, None),  # a new block after it
        ([(0, 30), (45, 75)], 80, 30, 85),  # and its own break
    ],
)
def test_play_block(spans, now, minutes, until):
    """Sessions as (start, end) in minutes; blocks of 30, breaks of 10."""
    sessions = [Session(at(start), at(end), "megadrive", None, "Sonic") for start, end in spans]
    block = play_block(sessions, 30 * MINUTE, 10 * MINUTE, at(now))
    assert block == Block(minutes * 60, None if until is None else at(until))


async def rule(hass, block=30, pause=10):
    await call(hass, "number", "set_value", "number.arcade_play_block", value=block)
    await call(hass, "number", "set_value", "number.arcade_break", value=pause)


async def played(hass, start, end):
    """A game from start to end, in minutes from now, as the box reports it."""
    now = dt_util.now()
    fire(hass, "last_session", session(now + start * MINUTE, now + end * MINUTE))
    await hass.async_block_till_done()


def lock(hass):
    """Whether the box is locked, why, and until when."""
    state = hass.states.get("binary_sensor.arcade_locked")
    return state.state == STATE_ON, state.attributes["reason"], state.attributes["until"]


def left(hass):
    return hass.states.get("media_player.arcade").attributes["minutes_left"]


async def move_to(hass, freezer, when):
    freezer.move_to(when)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_the_block_warns_stops_and_breaks(hass, mqtt_mock, setup, freezer):
    warnings = async_capture_events(hass, "batocera_warning")
    await rule(hass)
    started = await play(hass, minutes_ago=20)
    assert left(hass) == 10
    assert lock(hass) == (False, None, None)
    assert warnings == []

    await advance(hass, freezer, minutes=6)
    assert [e.data for e in warnings] == [
        {"entry_id": setup.entry_id, "name": "Arcade", "reason": "break", "minutes_left": 4}
    ]

    mqtt_mock.async_publish.reset_mock()
    await advance(hass, freezer, minutes=4, seconds=20)  # 10:10:20, 30' 20" played
    assert published(mqtt_mock) == [LOCK_ON, STOP]
    assert lock(hass) == (True, "break", "2026-03-02T10:21:00-08:00")
    assert left(hass) == 0
    assert len(warnings) == 1

    # The break counts from the end of the play: the game closes at 10:10:25.
    await advance(hass, freezer, seconds=5)
    ended = dt_util.now()
    await end(hass, started)
    assert lock(hass) == (True, "break", "2026-03-02T10:21:00-08:00")
    assert published(mqtt_mock) == [LOCK_ON, STOP]

    # It lifts at that instant, not at the next minute's look.
    await move_to(hass, freezer, ended + 10 * MINUTE - timedelta(seconds=1))
    assert lock(hass)[0]
    await advance(hass, freezer, seconds=1)
    assert published(mqtt_mock) == [LOCK_ON, STOP, LOCK_OFF]
    assert lock(hass) == (False, None, None)

    await play(hass)
    assert left(hass) == 30  # a new block


@pytest.mark.parametrize(("block", "pause"), [(30, 0), (0, 10)])
async def test_no_rule_without_both(hass, mqtt_mock, setup, block, pause):
    await rule(hass, block, pause)
    await played(hass, -45, -5)
    await play(hass)
    assert lock(hass) == (False, None, None)
    assert left(hass) is None


async def test_a_launch_in_the_break_is_stopped_and_moves_nothing(
    hass, mqtt_mock, setup, freezer
):
    await rule(hass)
    await played(hass, -35, -5)
    assert lock(hass) == (True, "break", "2026-03-02T10:05:00-08:00")

    mqtt_mock.async_publish.reset_mock()
    await advance(hass, freezer, seconds=10)
    started = await play(hass)
    assert published(mqtt_mock) == [STOP]
    await advance(hass, freezer, seconds=5)
    await end(hass, started)
    # Again within the minute: the daemon stops it by itself.
    await advance(hass, freezer, seconds=20)
    started = await play(hass)
    await advance(hass, freezer, seconds=5)
    await end(hass, started)
    assert published(mqtt_mock) == [STOP]
    assert lock(hass) == (True, "break", "2026-03-02T10:05:00-08:00")

    await move_to(hass, freezer, at(5))
    assert published(mqtt_mock) == [STOP, LOCK_OFF]
    await play(hass)
    assert left(hass) == 30


async def test_no_launch_from_home_assistant_in_the_break(hass, mqtt_mock, setup, daemon):
    await publish_catalog(hass)
    fire(hass, "availability", "online")
    fire(hass, "state", "idle")
    await rule(hass)
    await played(hass, -35, -5)
    with pytest.raises(ServiceValidationError) as err:
        await launch(hass, f"game:snes:{MARIO}")
    assert err.value.translation_key == "locked_break"
    assert err.value.translation_placeholders == {"name": "Arcade", "until": "10:05"}
    assert daemon.requests == []


def stored(hass_storage, entry, sessions, **settings):
    """What Home Assistant kept of a box before it restarted."""
    key = f"batocera.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {
            "daily_limit": 0,
            "allowed_from": "00:00:00",
            "allowed_until": "00:00:00",
            "manual_lock": False,
            "day": "2026-03-02",
            "played": 0.0,
            "counted_until": None,
            **settings,
        },
    }
    hass_storage[f"{key}.sessions"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"{key}.sessions",
        "data": {
            "sessions": [
                [at(start).isoformat(), at(end).isoformat(), "megadrive", None, "Sonic", False]
                for start, end in sessions
            ]
        },
    }


async def test_a_restart_keeps_the_break(hass, mqtt_mock, entry, hass_storage, freezer):
    freezer.move_to(NOW)
    stored(hass_storage, entry, [(-35, -5)], play_block=30, play_break=10, warn_before=5)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("number.arcade_play_block").state == "30"
    assert hass.states.get("number.arcade_break").state == "10"
    fire(hass, "availability", "online")
    fire(hass, "state", "idle")
    await hass.async_block_till_done()
    assert lock(hass) == (True, "break", "2026-03-02T10:05:00-08:00")
    assert LOCK_ON in published(mqtt_mock)
    await move_to(hass, freezer, at(5))
    assert lock(hass) == (False, None, None)


async def test_a_restart_keeps_the_block_and_its_warning(
    hass, mqtt_mock, entry, hass_storage, freezer
):
    freezer.move_to(NOW)
    warnings = async_capture_events(hass, "batocera_warning")
    started = at(-10)  # running since, 4 minutes left: warned before the restart
    stored(hass_storage, entry, [(-30, -14)],
           play_block=30, play_break=10, warn_before=5, warned=started.isoformat())
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await play(hass, minutes_ago=10) == started
    assert left(hass) == 4
    assert warnings == []
    assert lock(hass) == (False, None, None)


@pytest.mark.parametrize(("away", "minutes_left"), [(5, 10), (10, 30)])
async def test_the_box_gone_mid_block(hass, mqtt_mock, setup, freezer, away, minutes_left):
    await rule(hass)
    await play(hass, minutes_ago=20)
    fire(hass, "availability", "offline")  # a power cut
    await hass.async_block_till_done()
    await advance(hass, freezer, minutes=away)
    await back_idle(hass)
    await play(hass)
    assert left(hass) == minutes_left


async def test_the_time_away_counts_when_the_game_went_on(hass, mqtt_mock, setup, freezer):
    await rule(hass)
    await play(hass, minutes_ago=20)
    fire(hass, "availability", "offline")  # the network, not the game
    await hass.async_block_till_done()
    await advance(hass, freezer, minutes=15)
    mqtt_mock.async_publish.reset_mock()
    await play(hass, minutes_ago=35)
    assert published(mqtt_mock) == [LOCK_ON, STOP]
    assert lock(hass) == (True, "break", "2026-03-02T10:25:00-08:00")


async def test_a_block_goes_on_across_midnight(hass, mqtt_mock, setup, freezer):
    await rule(hass)
    freezer.move_to("2026-03-02T23:50:00-08:00")
    await play(hass)
    await advance(hass, freezer, minutes=20)
    assert playtime(hass) == 10  # today's
    assert left(hass) == 10  # the block's


async def test_the_daily_limit_wins_and_lasts_until_midnight(hass, mqtt_mock, setup):
    await rule(hass)
    await call(hass, "number", "set_value", "number.arcade_daily_limit", value=30)
    await played(hass, -35, -5)
    assert lock(hass) == (True, "limit", "2026-03-03T00:00:00-08:00")
    await call(hass, "number", "set_value", "number.arcade_daily_limit", value=60)
    assert lock(hass) == (True, "break", "2026-03-02T10:05:00-08:00")


async def test_a_break_past_the_window_s_end_lasts_until_it_opens(hass, mqtt_mock, setup, freezer):
    await rule(hass)
    await call(hass, "time", "set_value", "time.arcade_allowed_from", time="08:00:00")
    await call(hass, "time", "set_value", "time.arcade_allowed_until", time="10:03:00")
    await played(hass, -35, -5)
    assert lock(hass) == (True, "break", "2026-03-03T08:00:00-08:00")
    await advance(hass, freezer, minutes=4)
    assert lock(hass) == (True, "window", "2026-03-03T08:00:00-08:00")


async def test_the_manual_lock_hides_the_break(hass, mqtt_mock, setup):
    await rule(hass)
    await played(hass, -35, -5)
    mqtt_mock.async_publish.reset_mock()
    await call(hass, "switch", "turn_on", "switch.arcade_manual_lock")
    assert lock(hass) == (True, "manual", None)
    await call(hass, "switch", "turn_off", "switch.arcade_manual_lock")
    assert lock(hass) == (True, "break", "2026-03-02T10:05:00-08:00")
    assert published(mqtt_mock) == []  # locked all along


async def test_settings_changed_in_a_break(hass, mqtt_mock, setup):
    await rule(hass)
    await played(hass, -35, -5)
    assert lock(hass) == (True, "break", "2026-03-02T10:05:00-08:00")
    await call(hass, "number", "set_value", "number.arcade_break", value=20)
    assert lock(hass) == (True, "break", "2026-03-02T10:15:00-08:00")
    await call(hass, "number", "set_value", "number.arcade_break", value=5)
    assert lock(hass) == (False, None, None)  # over since 10:00
    await call(hass, "number", "set_value", "number.arcade_break", value=10)
    assert lock(hass)[0]
    await call(hass, "number", "set_value", "number.arcade_play_block", value=0)
    assert lock(hass) == (False, None, None)


@pytest.mark.parametrize(("frozen", "minutes_left"), [((-20, -10), 15), ((-20, -5), 20)])
async def test_a_block_does_not_count_the_freeze(hass, mqtt_mock, setup, frozen, minutes_left):
    """The second freeze is longer than the break: it starts no new block."""
    await rule(hass)
    await report_frozen(hass, ago(*frozen))
    await play(hass, minutes_ago=25)
    assert left(hass) == minutes_left


def test_a_freeze_is_neither_play_nor_a_break():
    frozen = ((at(10), at(30)),)
    sessions = [Session(at(0), at(40), "megadrive", None, "Sonic", frozen=frozen)]
    assert play_block(sessions, 30 * MINUTE, 10 * MINUTE, at(40)) == Block(20 * 60, None)
