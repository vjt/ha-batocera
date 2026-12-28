"""A frozen game as Home Assistant shows it: the lock, the thaw, End freeze."""

from datetime import timedelta
import logging
from unittest.mock import patch

import pytest

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.batocera import speech
from custom_components.batocera.box import Box, BoxError

from conftest import MARIO, publish_catalog
from test_break import LOCK_ON, STOP, lock, played, rule
from test_entities import call, fire, play, playtime, published, report_frozen
from test_launch import launch
from test_speech import advance, asked, tts, voice  # noqa: F401 (tts: a fixture)
from test_yell import GREY, RESET, YELLS, listening, yell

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


# --- the ladder ------------------------------------------------------------

SELECT = "select.arcade_yell_guard"
WARNINGS = [
    "Too loud. Quieter, please. Warning 1 of 3.",
    "Too loud. Quieter, please. Warning 2 of 3.",
    "Too loud. Last warning: next time the game stops.",
]


@pytest.mark.parametrize(
    ("count", "minutes"),
    [(1, 0), (2, 0), (3, 0), (4, 1), (5, 0), (7, 0), (8, 2), (12, 5), (16, 10), (20, 15), (23, 0), (24, 15)],
)
def test_the_steps(count, minutes):
    from custom_components.batocera.box import yell_step

    assert yell_step(count) == minutes


def test_what_the_ladder_says():
    assert [speech.too_loud(n, 3) for n in (1, 2, 3)] == WARNINGS
    assert speech.frozen(1, True) == "Too loud. The game is frozen for 1 minute."
    assert speech.frozen(2, True) == "Too loud. The game is frozen for 2 minutes."
    assert speech.frozen(2, False) == "Too loud. No games for 2 minutes."


async def mode(hass, option):
    await call(hass, "select", "select_option", SELECT, option=option)


async def guard(hass, entry, daemon, option="on", game=True):
    """The box listening, with a voice, and freezing when asked."""
    daemon.answers["freeze"] = {"ok": True, "until": in_minutes(1).isoformat(), "game": game}
    await listening(hass, entry)
    await voice(hass, entry, mic_pads=[GREY])
    await mode(hass, option)


async def yells(hass, times, minute=0):
    for n in range(times):
        await yell(hass, f"2026-03-02T18:{minute:02}:{n:02}+00:00")
        await hass.async_block_till_done(wait_background_tasks=True)


def freezes(daemon):
    return [r["seconds"] for r in daemon.requests if r["op"] == "freeze"]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_ladder(hass, mqtt_mock, setup, daemon, tts):
    await guard(hass, setup, daemon)
    await yells(hass, 3)
    assert asked(tts) == WARNINGS
    assert daemon.requests == []
    await yells(hass, 17, minute=1)
    assert freezes(daemon) == [60, 120, 300, 600, 900]
    said = asked(tts)
    assert [said[n:n + 3] for n in range(0, 20, 4)] == [WARNINGS] * 5
    assert said[3::4] == [
        f"Too loud. The game is frozen for {span}."
        for span in ("1 minute", "2 minutes", "5 minutes", "10 minutes", "15 minutes")
    ]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_freeze_with_no_game(hass, mqtt_mock, setup, daemon, tts):
    await guard(hass, setup, daemon, game=False)
    await yells(hass, 4)
    assert asked(tts)[3:] == ["Too loud. No games for 1 minute."]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_watch_only_counts(hass, mqtt_mock, setup, daemon, tts):
    events = async_capture_events(hass, "batocera_yell")
    await guard(hass, setup, daemon, option="watch")
    await yells(hass, 5)
    assert daemon.requests == [] and asked(tts) == []
    assert [(e.data["action"], e.data["minutes"]) for e in events] == [("detected", None)] * 5


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_event_says_the_step(hass, mqtt_mock, setup, daemon, tts):
    events = async_capture_events(hass, "batocera_yell")
    await guard(hass, setup, daemon)
    await yells(hass, 4)
    assert [(e.data["action"], e.data["minutes"]) for e in events] == [
        ("warning", None)] * 3 + [("freeze", 1)]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_yell_under_another_lock_is_only_counted(hass, mqtt_mock, setup, daemon, tts):
    events = async_capture_events(hass, "batocera_yell")
    await guard(hass, setup, daemon)
    await rule(hass)
    await played(hass, -35, -5)  # a break
    await yells(hass, 4)
    assert daemon.requests == [] and asked(tts) == []
    assert [(e.data["action"], e.data["minutes"]) for e in events] == [("detected", None)] * 4
    assert hass.states.get(YELLS).state == "4"
    # The ladder stands where the count left it.
    await call(hass, "number", "set_value", "number.arcade_play_block", value=0)
    await yells(hass, 4, minute=1)
    assert asked(tts)[:3] == WARNINGS
    assert freezes(daemon) == [120]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_yell_seen_twice_is_one_step(hass, mqtt_mock, setup, daemon, tts):
    await guard(hass, setup, daemon)
    await yells(hass, 1)
    await yells(hass, 1)
    assert asked(tts) == WARNINGS[:1]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_ladder_starts_over(hass, mqtt_mock, setup, daemon, tts, freezer):
    await guard(hass, setup, daemon)

    await yells(hass, 2)
    await call(hass, "button", "press", RESET)
    await yells(hass, 1, minute=1)
    assert asked(tts)[-1] == WARNINGS[0]

    await yells(hass, 1, minute=2)
    freezer.move_to("2026-03-03T10:00:00-08:00")
    await yells(hass, 1, minute=3)
    assert asked(tts)[-1] == WARNINGS[0]

    await yells(hass, 1, minute=4)
    await mode(hass, "on")  # no change: nothing starts over
    assert hass.states.get(YELLS).state == "2"
    await mode(hass, "watch")
    assert hass.states.get(YELLS).state == "0"
    await yells(hass, 1, minute=5)
    await mode(hass, "on")
    assert hass.states.get(YELLS).state == "0"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("error", ["timeout", "bad_request"])
async def test_a_refused_freeze_is_a_line_in_the_log(
    hass, mqtt_mock, setup, daemon, tts, caplog, error
):
    await guard(hass, setup, daemon)
    await yells(hass, 3)
    with patch.object(Box, "async_request", side_effect=BoxError(error)):
        await yells(hass, 1, minute=1)
    warned = [
        r.message for r in caplog.records
        if r.levelno == logging.WARNING and r.name == "custom_components.batocera.box"
    ]
    assert warned == [f"Arcade: the box did not freeze: {error}"]
    assert asked(tts) == WARNINGS
    assert hass.states.get(YELLS).state == "4"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_next(hass, mqtt_mock, setup, daemon, tts):
    def following():
        return hass.states.get(YELLS).attributes["next"]

    await guard(hass, setup, daemon, option="watch")
    assert following() is None
    await mode(hass, "on")
    assert following() == "warning"
    await yells(hass, 3)
    assert following() == 1
    await yells(hass, 1, minute=1)
    assert following() == "warning"
    await yells(hass, 3, minute=2)
    assert following() == 2


async def test_the_mode_waits_to_be_enabled(hass, mqtt_mock, setup):
    entity = er.async_get(hass).async_get(SELECT)
    assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize(("stored", "kept"), [({"yell_mode": "on"}, "on"), ({}, "watch")])
async def test_the_mode_is_kept(hass, mqtt_mock, entry, hass_storage, freezer, stored, kept):
    freezer.move_to("2026-03-02T10:00:00-08:00")
    hass_storage[f"batocera.{entry.entry_id}"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"batocera.{entry.entry_id}",
        "data": {
            "daily_limit": 0,
            "allowed_from": "00:00:00",
            "allowed_until": "00:00:00",
            "manual_lock": False,
            "day": "2026-03-02",
            "played": 0.0,
            **stored,
        },
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(SELECT)
    assert state.state == kept
    assert state.attributes["options"] == ["watch", "on"]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_only_admins_change_the_mode(hass, mqtt_mock, setup, kid):
    hass.config_entries.async_update_entry(setup, options={"control_users": [kid.id]})
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            "select", "select_option", {"entity_id": SELECT, "option": "on"},
            blocking=True, context=Context(user_id=kid.id),
        )
    assert hass.states.get(SELECT).state == "watch"
