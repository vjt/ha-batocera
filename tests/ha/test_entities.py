"""Entity, playtime and limit tests."""

from datetime import timedelta
import json

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_mqtt_message,
    async_fire_time_changed,
)

TOPIC = "batocera/test"  # as in conftest.py


def fire(hass, leaf, payload):
    async_fire_mqtt_message(hass, f"{TOPIC}/{leaf}", payload)


def published(mqtt_mock):
    """(topic, payload, retain) of everything the integration published."""
    return [(c.args[0], c.args[1], c.args[3]) for c in mqtt_mock.async_publish.call_args_list]


async def play(hass, minutes_ago=0, game="Sonic"):
    started = dt_util.now() - timedelta(minutes=minutes_ago)
    for leaf, payload in (
        ("availability", "online"),
        ("game", game),
        ("system", "megadrive"),
        ("emulator", "libretro/genesisplusgx"),
        ("started_at", started.isoformat()),
        ("state", "playing"),
    ):
        fire(hass, leaf, payload)
    await hass.async_block_till_done()
    return started


async def end(hass, started, frozen=()):
    """In the daemon's order: last_session, then idle and the cleared details."""
    fire(hass, "last_session", session(started, dt_util.now(), frozen))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.arcade_playing").state == STATE_ON
    fire(hass, "state", "idle")
    for leaf in ("game", "system", "emulator", "started_at"):
        fire(hass, leaf, "")
    await hass.async_block_till_done()


def spans(frozen):
    """Frozen intervals as the daemon sends them, of (start, end) datetimes."""
    return [[start.isoformat(), end.isoformat()] for start, end in frozen]


def ago(start, end):
    """A frozen interval, in minutes from now."""
    now = dt_util.now()
    return now + timedelta(minutes=start), now + timedelta(minutes=end)


async def report_frozen(hass, *frozen, until=None):
    """What the box says on the frozen topic."""
    payload = {"until": until.isoformat() if until else None, "session": spans(frozen)}
    fire(hass, "frozen", json.dumps(payload))
    await hass.async_block_till_done()


def session(started, ended, frozen=()):
    return json.dumps(
        {
            **({"frozen": spans(frozen)} if frozen else {}),
            "game": "Sonic",
            "system": "megadrive",
            "emulator": "libretro",
            "started_at": started.isoformat(),
            "ended_at": ended.isoformat(),
            "seconds": round((ended - started).total_seconds()),
        }
    )


async def advance(hass, freezer, **delta):
    freezer.tick(timedelta(**delta))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def call(hass, domain, service, entity_id, **data):
    await hass.services.async_call(
        domain, service, {"entity_id": entity_id, **data}, blocking=True
    )
    await hass.async_block_till_done()


def playtime(hass):
    return int(hass.states.get("sensor.arcade_playtime_today").state)


async def test_entities_follow_the_box(hass, mqtt_mock, setup, hass_client):
    assert hass.states.get("media_player.arcade").state == STATE_UNAVAILABLE
    assert hass.states.get("sensor.arcade_playtime_today").state == "0"

    started = await play(hass)
    player = hass.states.get("media_player.arcade")
    assert player.state == "playing"
    assert player.attributes["media_title"] == "Sonic"
    assert player.attributes["source"] == "megadrive"
    assert player.attributes["app_name"] == "libretro/genesisplusgx"
    assert player.attributes["media_content_type"] == "game"
    assert "entity_picture" not in player.attributes
    assert hass.states.get("binary_sensor.arcade_playing").state == STATE_ON
    assert hass.states.get("sensor.arcade_game").state == "Sonic"
    assert hass.states.get("sensor.arcade_system").state == "megadrive"
    assert dt_util.parse_datetime(hass.states.get("sensor.arcade_session_start").state) == started

    fire(hass, "cover", b"\xff\xd8 not really a jpeg")
    await hass.async_block_till_done()
    picture = hass.states.get("media_player.arcade").attributes["entity_picture"]
    assert picture.startswith("/api/media_player_proxy/media_player.arcade?token=")
    client = await hass_client()
    response = await client.get(picture)
    assert response.status == 200
    assert response.content_type == "image/jpeg"
    assert await response.read() == b"\xff\xd8 not really a jpeg"

    await end(hass, started)
    fire(hass, "cover", b"")
    await hass.async_block_till_done()
    player = hass.states.get("media_player.arcade")
    assert player.state == "idle"
    assert "media_title" not in player.attributes
    assert "entity_picture" not in player.attributes
    assert hass.states.get("binary_sensor.arcade_playing").state == STATE_OFF
    assert hass.states.get("sensor.arcade_game").state == STATE_UNKNOWN
    assert hass.states.get("sensor.arcade_session_start").state == STATE_UNKNOWN

    # Lost connection: the will says offline, the last state is stale.
    fire(hass, "availability", "offline")
    await hass.async_block_till_done()
    assert hass.states.get("media_player.arcade").state == STATE_UNAVAILABLE
    assert hass.states.get("button.arcade_stop_game").state == STATE_UNAVAILABLE
    assert hass.states.get("sensor.arcade_playtime_today").state == "0"
    assert hass.states.get("number.arcade_daily_limit").state == "0"

    # Clean shutdown: "off", then offline.
    fire(hass, "state", "off")
    await hass.async_block_till_done()
    assert hass.states.get("media_player.arcade").state == STATE_OFF
    assert hass.states.get("binary_sensor.arcade_playing").state == STATE_OFF


async def test_screen(hass, mqtt_mock, setup, hass_client, freezer):
    assert hass.states.get("image.arcade_screen").state == STATE_UNAVAILABLE
    fire(hass, "availability", "online")
    await hass.async_block_till_done()
    assert hass.states.get("image.arcade_screen").state == STATE_UNKNOWN

    client = await hass_client()
    fire(hass, "screen", b"\xff\xd8 the menu")
    await hass.async_block_till_done()
    screen = hass.states.get("image.arcade_screen")
    assert dt_util.parse_datetime(screen.state) == dt_util.utcnow()
    response = await client.get(screen.attributes["entity_picture"])
    assert response.status == 200
    assert response.content_type == "image/jpeg"
    assert await response.read() == b"\xff\xd8 the menu"

    await advance(hass, freezer, seconds=15)
    fire(hass, "screen", b"\xff\xd8 a game")
    await hass.async_block_till_done()
    later = hass.states.get("image.arcade_screen")
    assert dt_util.parse_datetime(later.state) == dt_util.utcnow()
    assert later.state != screen.state  # cards reload the picture
    response = await client.get(later.attributes["entity_picture"])
    assert await response.read() == b"\xff\xd8 a game"

    # Cleared when the daemon cannot take one, or the box goes away.
    fire(hass, "screen", b"")
    await hass.async_block_till_done()
    assert hass.states.get("image.arcade_screen").state == STATE_UNKNOWN


async def test_search_feature(hass, mqtt_mock, setup, daemon, hass_ws_client):
    from homeassistant.components.media_player import MediaPlayerEntityFeature

    from conftest import publish_catalog

    fire(hass, "availability", "online")
    fire(hass, "state", "idle")
    await publish_catalog(hass)
    # A daemon that cannot search the descriptions: the names, as ever.
    daemon.answers["search"] = {"ok": False, "error": "bad_request"}
    features = hass.states.get("media_player.arcade").attributes["supported_features"]
    assert features & MediaPlayerEntityFeature.SEARCH_MEDIA
    client = await hass_ws_client(hass)

    async def search(query, **scope):
        await client.send_json_auto_id({"type": "media_player/search_media",
                                        "entity_id": "media_player.arcade",
                                        "search_query": query, **scope})
        msg = await client.receive_json()
        assert msg["success"], msg
        assert msg["result"]["in_description"] == []
        return [c["title"] for c in msg["result"]["result"]]

    assert await search("s") == ["Sonic the Hedgehog", "Streets of Rage", "Super Mario World"]
    snes = {"media_content_type": "directory", "media_content_id": "system:snes"}
    assert await search("s", **snes) == ["Super Mario World"]
    for cid in ("dir:megadrive:Platform", "fav:megadrive", "recent:megadrive"):
        scope = {"media_content_type": "directory", "media_content_id": cid}
        assert await search("s", **scope) == ["Sonic the Hedgehog", "Streets of Rage"], cid
    root = {"media_content_type": "directory", "media_content_id": "fav"}  # all systems
    assert await search("mario", **root) == ["Super Mario World"]


async def test_stop(hass, mqtt_mock, setup):
    await play(hass)
    mqtt_mock.async_publish.reset_mock()
    await call(hass, "button", "press", "button.arcade_stop_game")
    await call(hass, "media_player", "media_stop", "media_player.arcade")
    assert published(mqtt_mock) == [(f"{TOPIC}/cmd", "stop", False)] * 2


async def test_playtime_counts_each_session_once(hass, mqtt_mock, setup, freezer):
    started = await play(hass, minutes_ago=30)
    assert playtime(hass) == 30
    await advance(hass, freezer, minutes=10)
    assert playtime(hass) == 40
    await end(hass, started)
    assert playtime(hass) == 40
    fire(hass, "last_session", session(started, dt_util.now()))  # seen again
    await hass.async_block_till_done()
    assert playtime(hass) == 40

    await advance(hass, freezer, minutes=20)
    started = await play(hass, minutes_ago=5)
    assert playtime(hass) == 45
    fire(hass, "last_session", session(started, dt_util.now()))
    await hass.async_block_till_done()
    assert playtime(hass) == 45  # still "playing", but not counted twice
    await end(hass, started)
    assert playtime(hass) == 45

    await advance(hass, freezer, days=1)
    assert playtime(hass) == 0


async def back_idle(hass):
    """The box back after a power cut: the daemon says "online", then "idle"
    and clears the details, with no last_session for the game it lost."""
    fire(hass, "availability", "online")
    await hass.async_block_till_done()
    minutes = playtime(hass)  # before "idle": no phantom minutes in between
    fire(hass, "state", "idle")
    for leaf in ("game", "system", "emulator", "started_at"):
        fire(hass, leaf, "")
    await hass.async_block_till_done()
    return minutes


async def test_power_cut_mid_game_counts_until_the_box_went_away(
    hass, mqtt_mock, setup, freezer, hass_storage
):
    await play(hass, minutes_ago=30)
    gone = dt_util.now()
    fire(hass, "availability", "offline")  # the broker's will: the box is gone
    await hass.async_block_till_done()
    assert playtime(hass) == 30
    await advance(hass, freezer, hours=2)
    assert playtime(hass) == 30  # the retained state still says "playing"
    data = hass_storage[f"batocera.{setup.entry_id}"]["data"]
    assert data["played"] == 1800
    assert dt_util.parse_datetime(data["counted_until"]) == gone
    assert await back_idle(hass) == 30
    assert playtime(hass) == 30


async def test_session_goes_on_when_the_box_is_back(hass, mqtt_mock, setup, freezer):
    # The network dropped, the game did not: the daemon says it again.
    started = await play(hass, minutes_ago=30)
    fire(hass, "availability", "offline")
    await advance(hass, freezer, minutes=5)
    assert playtime(hass) == 30
    await play(hass, minutes_ago=35)
    assert playtime(hass) == 35  # the time away was played too
    await advance(hass, freezer, minutes=10)
    assert playtime(hass) == 45
    await end(hass, started)
    assert playtime(hass) == 45


async def test_game_adopted_after_a_daemon_crash_is_not_counted_twice(
    hass, mqtt_mock, setup, freezer
):
    # The daemon restarts mid-game and reports the game again, from the
    # launcher's start: a second or so from the hook's.
    await play(hass, minutes_ago=30)
    fire(hass, "availability", "offline")
    await advance(hass, freezer, minutes=1)
    adopted = dt_util.now() - timedelta(minutes=31) + timedelta(seconds=1)
    # adopt(): the details and "playing", before "online"; then all again.
    for leaf, payload in (
        ("started_at", adopted.isoformat()),
        ("state", "playing"),
        ("availability", "online"),
        ("started_at", adopted.isoformat()),
        ("state", "playing"),
    ):
        fire(hass, leaf, payload)
    await hass.async_block_till_done()
    assert playtime(hass) == 31
    await advance(hass, freezer, minutes=4)
    await end(hass, adopted)
    assert playtime(hass) == 35


async def test_box_found_off_mid_game_adds_nothing(hass, mqtt_mock, setup):
    # Home Assistant starts while the box is off after a power cut: what is
    # retained says "playing" since hours, and "offline", in any order.
    fire(hass, "started_at", (dt_util.now() - timedelta(hours=3)).isoformat())
    fire(hass, "state", "playing")
    fire(hass, "availability", "offline")
    await hass.async_block_till_done()
    assert playtime(hass) == 0
    assert await back_idle(hass) == 0
    assert playtime(hass) == 0


async def test_session_across_midnight_counts_today_only(hass, mqtt_mock, setup):
    midnight = dt_util.start_of_local_day()
    minutes = lambda m: midnight + timedelta(minutes=m)  # noqa: E731
    fire(hass, "last_session", session(minutes(-60), minutes(-10)))
    await hass.async_block_till_done()
    assert playtime(hass) == 0
    fire(hass, "last_session", session(minutes(-5), minutes(20)))
    await hass.async_block_till_done()
    assert playtime(hass) == 20


async def test_daily_limit_warns_then_stops(hass, mqtt_mock, setup, freezer):
    warnings = async_capture_events(hass, "batocera_warning")
    await call(hass, "number", "set_value", "number.arcade_daily_limit", value=40)
    started = await play(hass, minutes_ago=30)
    assert (f"{TOPIC}/lock", "OFF", True) in published(mqtt_mock)
    assert warnings == []

    await advance(hass, freezer, minutes=6)
    assert [e.data for e in warnings] == [
        {"entry_id": setup.entry_id, "name": "Arcade", "reason": "limit", "minutes_left": 4}
    ]
    await advance(hass, freezer, minutes=1)
    assert len(warnings) == 1

    mqtt_mock.async_publish.reset_mock()
    await advance(hass, freezer, minutes=3)
    assert published(mqtt_mock) == [(f"{TOPIC}/lock", "ON", True), (f"{TOPIC}/cmd", "stop", False)]
    locked = hass.states.get("binary_sensor.arcade_locked")
    assert locked.state == STATE_ON
    assert locked.attributes["reason"] == "limit"

    mqtt_mock.async_publish.reset_mock()
    await advance(hass, freezer, seconds=30)
    assert published(mqtt_mock) == []  # stop is not repeated too often
    await advance(hass, freezer, seconds=30)
    assert published(mqtt_mock) == [(f"{TOPIC}/cmd", "stop", False)]

    mqtt_mock.async_publish.reset_mock()
    await end(hass, started)
    assert published(mqtt_mock) == []
    assert hass.states.get("binary_sensor.arcade_locked").state == STATE_ON

    await call(hass, "number", "set_value", "number.arcade_daily_limit", value=0)
    assert published(mqtt_mock) == [(f"{TOPIC}/lock", "OFF", True)]
    assert hass.states.get("binary_sensor.arcade_locked").state == STATE_OFF


@pytest.mark.parametrize(("lead", "warned"), [(10, [10]), (0, [])])
async def test_the_warning_comes_when_its_number_says(
    hass, mqtt_mock, setup, freezer, lead, warned
):
    warnings = async_capture_events(hass, "batocera_warning")
    assert hass.states.get("number.arcade_warning").state == "5"
    await call(hass, "number", "set_value", "number.arcade_warning", value=lead)
    await call(hass, "number", "set_value", "number.arcade_daily_limit", value=60)
    await play(hass, minutes_ago=45)
    assert warnings == []
    await advance(hass, freezer, minutes=5)
    assert [e.data["minutes_left"] for e in warnings] == warned
    await advance(hass, freezer, minutes=9)
    assert [e.data["minutes_left"] for e in warnings] == warned


async def test_a_restart_does_not_warn_again(hass, mqtt_mock, entry, hass_storage, freezer):
    freezer.move_to("2026-03-02T10:00:00-08:00")
    warnings = async_capture_events(hass, "batocera_warning")
    hass_storage[f"batocera.{entry.entry_id}"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"batocera.{entry.entry_id}",
        "data": {
            "daily_limit": 30,
            "allowed_from": "00:00:00",
            "allowed_until": "00:00:00",
            "manual_lock": False,
            "warn_before": 5,
            "warned": "2026-03-02T09:34:00-08:00",  # the running game was
            "day": "2026-03-02",
            "played": 0.0,
            "counted_until": None,
        },
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    started = await play(hass, minutes_ago=26)
    assert hass.states.get("media_player.arcade").attributes["minutes_left"] == 4
    assert warnings == []
    await advance(hass, freezer, seconds=5)
    await end(hass, started)
    await play(hass)  # the next game is warned
    assert len(warnings) == 1


async def test_time_window(hass, mqtt_mock, setup, freezer):
    warnings = async_capture_events(hass, "batocera_warning")
    # It is 10:00.
    await call(hass, "time", "set_value", "time.arcade_allowed_from", time="12:00:00")
    await call(hass, "time", "set_value", "time.arcade_allowed_until", time="20:00:00")
    await play(hass)
    locked = hass.states.get("binary_sensor.arcade_locked")
    assert (locked.state, locked.attributes["reason"]) == (STATE_ON, "window")
    assert (f"{TOPIC}/cmd", "stop", False) in published(mqtt_mock)

    await call(hass, "time", "set_value", "time.arcade_allowed_from", time="08:00:00")
    await call(hass, "time", "set_value", "time.arcade_allowed_until", time="10:03:00")
    assert hass.states.get("binary_sensor.arcade_locked").state == STATE_OFF
    assert [(e.data["reason"], e.data["minutes_left"]) for e in warnings] == [("window", 3)]

    # Overnight window, 20:00 to 11:00: 10:00 is inside, 11:00 is not.
    await call(hass, "time", "set_value", "time.arcade_allowed_from", time="20:00:00")
    await call(hass, "time", "set_value", "time.arcade_allowed_until", time="11:00:00")
    assert hass.states.get("binary_sensor.arcade_locked").state == STATE_OFF
    await advance(hass, freezer, hours=1)
    assert hass.states.get("binary_sensor.arcade_locked").state == STATE_ON

    # Equal ends: no window.
    await call(hass, "time", "set_value", "time.arcade_allowed_until", time="20:00:00")
    assert hass.states.get("binary_sensor.arcade_locked").state == STATE_OFF


async def test_manual_lock(hass, mqtt_mock, setup):
    await call(hass, "switch", "turn_on", "switch.arcade_manual_lock")
    locked = hass.states.get("binary_sensor.arcade_locked")
    assert (locked.state, locked.attributes["reason"]) == (STATE_ON, "manual")
    assert published(mqtt_mock)[-1] == (f"{TOPIC}/lock", "ON", True)
    await call(hass, "switch", "turn_off", "switch.arcade_manual_lock")
    assert published(mqtt_mock)[-1] == (f"{TOPIC}/lock", "OFF", True)


async def test_retained_lock_is_not_republished(hass, mqtt_mock, setup):
    fire(hass, "lock", "OFF")
    await play(hass)
    assert not [p for p in published(mqtt_mock) if p[0].endswith("/lock")]


async def test_settings_and_playtime_survive_restart(hass, mqtt_mock, entry, hass_storage, freezer):
    freezer.move_to("2026-03-02T10:00:00-08:00")
    hass_storage[f"batocera.{entry.entry_id}"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"batocera.{entry.entry_id}",
        "data": {
            "daily_limit": 90,
            "allowed_from": "08:00:00",
            "allowed_until": "21:30:00",
            "manual_lock": False,
            "day": "2026-03-02",
            "played": 1500.0,
            "counted_start": "2026-03-02T08:00:00-08:00",
        },
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("number.arcade_daily_limit").state == "90"
    assert hass.states.get("time.arcade_allowed_until").state == "21:30:00"
    # Not in a store of before: no block, no break, the warning at 5.
    assert hass.states.get("number.arcade_play_block").state == "0"
    assert hass.states.get("number.arcade_break").state == "0"
    assert hass.states.get("number.arcade_warning").state == "5"
    assert playtime(hass) == 25
    # A store of before kept the start of the last session counted, not its
    # end: that session, retained and seen again, is not counted twice.
    counted = dt_util.parse_datetime("2026-03-02T08:00:00-08:00")
    fire(hass, "last_session", session(counted, counted + timedelta(minutes=25)))
    await hass.async_block_till_done()
    assert playtime(hass) == 25

    await call(hass, "number", "set_value", "number.arcade_daily_limit", value=60)
    await call(hass, "number", "set_value", "number.arcade_warning", value=10)
    await call(hass, "number", "set_value", "number.arcade_play_block", value=90)
    await call(hass, "number", "set_value", "number.arcade_break", value=120)
    await advance(hass, freezer, seconds=5)
    data = hass_storage[f"batocera.{entry.entry_id}"]["data"]
    assert (data["daily_limit"], data["warn_before"], data["warned"]) == (60, 10, None)
    assert (data["play_block"], data["play_break"]) == (90, 120)


async def test_the_daily_limit_does_not_count_the_freeze(hass, mqtt_mock, setup):
    await call(hass, "number", "set_value", "number.arcade_daily_limit", value=30)
    frozen = ago(-30, -15)
    await report_frozen(hass, frozen)
    mqtt_mock.async_publish.reset_mock()
    started = await play(hass, minutes_ago=40)
    assert playtime(hass) == 25
    assert hass.states.get("binary_sensor.arcade_locked").state == STATE_OFF
    await end(hass, started, [frozen])
    assert playtime(hass) == 25
    assert hass.states.get("binary_sensor.arcade_locked").state == STATE_OFF
    assert (f"{TOPIC}/cmd", "stop", False) not in published(mqtt_mock)


async def test_an_open_freeze_stops_the_clock(hass, mqtt_mock, setup, freezer):
    await play(hass, minutes_ago=10)
    until = dt_util.now() + timedelta(minutes=5)
    await report_frozen(hass, (dt_util.now(), until), until=until)
    await advance(hass, freezer, minutes=4)
    assert playtime(hass) == 10


async def test_a_game_cut_short_keeps_its_freeze(hass, mqtt_mock, setup, freezer):
    await play(hass, minutes_ago=30)
    await report_frozen(hass, ago(-20, -10))
    fire(hass, "availability", "offline")
    await hass.async_block_till_done()
    assert playtime(hass) == 20
    await advance(hass, freezer, hours=1)
    assert playtime(hass) == 20
    [kept] = setup.runtime_data.session_log.sessions
    assert kept.cut and len(kept.frozen) == 1


async def test_a_restart_does_not_count_the_freeze_before_the_box_says_it(
    hass, mqtt_mock, setup, freezer
):
    """The retained topics come one at a time, in no order: a game reported
    before its freeze must not fill the daily limit meanwhile."""
    await call(hass, "number", "set_value", "number.arcade_daily_limit", value=30)
    await report_frozen(hass, ago(-30, -15))
    started = await play(hass, minutes_ago=40)
    await advance(hass, freezer, seconds=5)  # the store is written
    assert await hass.config_entries.async_unload(setup.entry_id)
    await hass.async_block_till_done()
    mqtt_mock.async_publish.reset_mock()
    assert await hass.config_entries.async_setup(setup.entry_id)
    await hass.async_block_till_done()
    for leaf, payload in (
        ("availability", "online"),
        ("started_at", started.isoformat()),
        ("state", "playing"),
    ):
        fire(hass, leaf, payload)
    await hass.async_block_till_done()
    assert playtime(hass) == 25
    assert (f"{TOPIC}/cmd", "stop", False) not in published(mqtt_mock)
