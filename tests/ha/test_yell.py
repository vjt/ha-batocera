"""The microphone: its toggle, the level of a yell and the pads that listen."""

import json

import pytest

from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import Context
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import async_capture_events

from conftest import TOPIC, suggested
from test_entities import advance, call, fire, published

GREY, OTHER = "0c:27:56:26:bd:cb", "d4:2f:4b:a5:47:d6"
MIC = f"{TOPIC}/mic"
ON = '{"pads":["0c:27:56:26:bd:cb"],"threshold":-25,"need":8,"window":12}'
NAME = "DualSense Wireless Controller"
NEW = (
    "switch.arcade_microphone",
    "number.arcade_yell_threshold",
    "sensor.arcade_yells_today",
    "button.arcade_reset_yells",
)
SWITCH, SLIDER, YELLS, RESET = NEW


async def said(hass, driver="ok", opus=True, **states):
    """What the box reports on mic_state: one pad for each keyword."""
    ids = {"grey": GREY, "other": OTHER}
    pads = [
        {"id": ids[key], "name": NAME, "battery": 95, "state": state}
        for key, state in states.items()
    ]
    fire(hass, "mic_state", json.dumps({"driver": driver, "opus": opus, "pads": pads}))
    await hass.async_block_till_done()


async def pick(hass, entry, *pads):
    hass.config_entries.async_update_entry(entry, options={**entry.options, "mic_pads": list(pads)})
    await hass.async_block_till_done()


def mic(mqtt_mock):
    return [p for p in published(mqtt_mock) if p[0] == MIC]


async def test_the_entities_wait_to_be_enabled(hass, mqtt_mock, setup):
    registry = er.async_get(hass)
    for entity_id in NEW:
        assert registry.async_get(entity_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert hass.states.get(entity_id) is None
    assert not mic(mqtt_mock)


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_toggle_tells_the_box(hass, mqtt_mock, setup):
    await said(hass, grey="off")
    await pick(hass, setup, GREY)
    await call(hass, "switch", "turn_on", SWITCH)
    assert published(mqtt_mock)[-1] == (MIC, ON, True)
    await call(hass, "number", "set_value", SLIDER, value=-30)
    assert published(mqtt_mock)[-1] == (MIC, ON.replace("-25", "-30"), True)
    await call(hass, "switch", "turn_off", SWITCH)
    assert published(mqtt_mock)[-1] == (MIC, "", True)


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_toggle_refuses_without_a_daemon_that_listens_or_without_pads(
    hass, mqtt_mock, setup
):
    async def refused(key):
        with pytest.raises(ServiceValidationError) as error:
            await call(hass, "switch", "turn_on", SWITCH)
        assert error.value.translation_key == key
        assert hass.states.get(SWITCH).state == STATE_OFF
        assert not mic(mqtt_mock)

    await refused("mic_no_daemon")
    for garbage in ("not json", "[]"):
        fire(hass, "mic_state", garbage)
        await hass.async_block_till_done()
        await pick(hass, setup, GREY)
        await refused("mic_no_daemon")
    await pick(hass, setup)
    await said(hass, grey="off")
    await refused("mic_no_pads")


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_slider(hass, mqtt_mock, setup):
    state = hass.states.get(SLIDER)
    assert float(state.state) == -25
    assert (state.attributes["min"], state.attributes["max"], state.attributes["step"]) == (
        -40, -10, 1
    )
    assert state.attributes["unit_of_measurement"] == "dBFS"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_our_own_retained_message_is_not_published_again(
    hass, mqtt_mock, setup, freezer
):
    await said(hass, grey="off")
    await pick(hass, setup, GREY)
    await call(hass, "switch", "turn_on", SWITCH)
    mqtt_mock.async_publish.reset_mock()
    fire(hass, "mic", ON)
    await advance(hass, freezer, minutes=1)
    assert not mic(mqtt_mock)

    await call(hass, "switch", "turn_off", SWITCH)
    mqtt_mock.async_publish.reset_mock()
    fire(hass, "mic", ON)  # a store that forgot: the next evaluation puts it right
    await advance(hass, freezer, minutes=1)
    assert mic(mqtt_mock) == [(MIC, "", True)]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize(
    ("stored", "on", "level"),
    [({"mic_on": True, "yell_threshold": -30}, True, "-30"), ({}, False, "-25")],
)
async def test_the_toggle_and_the_threshold_survive_a_restart(
    hass, mqtt_mock, entry, hass_storage, freezer, stored, on, level
):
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
    hass.config_entries.async_update_entry(entry, options={"mic_pads": [GREY]})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, minutes=1)
    assert hass.states.get(SWITCH).state == (STATE_ON if on else STATE_OFF)
    assert int(float(hass.states.get(SLIDER).state)) == int(level)
    assert mic(mqtt_mock) == ([(MIC, ON.replace("-25", level), True)] if on else [])


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_attributes_tell_the_pads(hass, mqtt_mock, setup):
    def attributes():
        return hass.states.get(SWITCH).attributes

    fire(hass, "availability", "online")
    await said(hass, grey="listening", other="off")
    await pick(hass, setup, GREY)
    await call(hass, "switch", "turn_on", SWITCH)
    assert attributes()["state"] == "listening"
    assert attributes()["battery"] == 95
    assert attributes()["driver"] == "ok"
    assert attributes()["pads"] == [
        {"id": GREY, "name": NAME, "battery": 95, "state": "listening"}
    ]

    await said(hass, grey="muted")
    assert attributes()["state"] == "muted"

    await said(hass, grey="listening")
    await pick(hass, setup, GREY, OTHER)  # the box does not list the second
    assert attributes()["state"] == "absent"
    assert attributes()["pads"][1] == {"id": OTHER, "name": "", "battery": None, "state": "absent"}

    fire(hass, "availability", "offline")
    await hass.async_block_till_done()
    assert attributes()["state"] == "off"
    fire(hass, "availability", "online")
    await hass.async_block_till_done()
    assert attributes()["state"] == "absent"

    await call(hass, "switch", "turn_off", SWITCH)
    assert attributes()["state"] == "off"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_only_admins_change_the_microphone(
    hass, mqtt_mock, setup, hass_admin_user, kid
):
    async def change_as(user, domain, name, entity_id, **data):
        await hass.services.async_call(
            domain, name, {"entity_id": entity_id, **data}, blocking=True,
            context=Context(user_id=user.id if user else None),
        )
        await hass.async_block_till_done()

    # Rights come first: with no report and no pad, it would be refused as mic_no_daemon.
    hass.config_entries.async_update_entry(setup, options={"control_users": [kid.id]})
    with pytest.raises(Unauthorized):
        await change_as(kid, "switch", "turn_on", SWITCH)

    await said(hass, grey="off")
    hass.config_entries.async_update_entry(
        setup, options={"control_users": [kid.id], "mic_pads": [GREY]}
    )
    await hass.async_block_till_done()
    mqtt_mock.async_publish.reset_mock()

    for service in (("switch", "turn_on", SWITCH, {}), ("number", "set_value", SLIDER, {"value": -20})):
        domain, name, entity_id, data = service
        with pytest.raises(Unauthorized):
            await change_as(kid, domain, name, entity_id, **data)
    assert hass.states.get(SWITCH).state == STATE_OFF
    assert float(hass.states.get(SLIDER).state) == -25
    assert not mic(mqtt_mock)

    await change_as(None, "switch", "turn_on", SWITCH)  # an automation
    assert hass.states.get(SWITCH).state == STATE_ON
    with pytest.raises(Unauthorized):
        await change_as(kid, "switch", "turn_off", SWITCH)
    assert hass.states.get(SWITCH).state == STATE_ON
    await change_as(hass_admin_user, "switch", "turn_off", SWITCH)
    assert hass.states.get(SWITCH).state == STATE_OFF
    await change_as(hass_admin_user, "number", "set_value", SLIDER, value=-20)
    assert float(hass.states.get(SLIDER).state) == -20


def pad_field(result):
    return result["data_schema"].schema["mic_pads"].config["options"]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_options_pick_the_listening_pads(hass, mqtt_mock, setup):
    await said(hass, grey="off", other="off")
    result = await hass.config_entries.options.async_init(setup.entry_id)
    assert pad_field(result) == [
        {"value": GREY, "label": f"{NAME} ({GREY})"},
        {"value": OTHER, "label": f"{NAME} ({OTHER})"},
    ]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"control_users": [], "mic_pads": [GREY]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert setup.options == {"control_users": [], "mic_pads": [GREY]}

    result = await hass.config_entries.options.async_init(setup.entry_id)
    assert suggested(result)["mic_pads"] == [GREY]

    # Saved without the pads while the microphone is on: the box is told to stop.
    await call(hass, "switch", "turn_on", SWITCH)
    assert published(mqtt_mock)[-1] == (MIC, ON, True)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"control_users": []}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert setup.options == {"control_users": []}
    assert published(mqtt_mock)[-1] == (MIC, "", True)


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_picked_pad_the_box_no_longer_lists_is_still_offered(hass, mqtt_mock, setup):
    await said(hass, other="off")
    await pick(hass, setup, GREY)
    result = await hass.config_entries.options.async_init(setup.entry_id)
    assert pad_field(result) == [
        {"value": GREY, "label": GREY},
        {"value": OTHER, "label": f"{NAME} ({OTHER})"},
    ]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_what_the_box_says_of_its_pads_is_checked(hass, mqtt_mock, setup):
    def pad(pad_id=GREY, name=NAME, battery=95, state="off"):
        return {"id": pad_id, "name": name, "battery": battery, "state": state}

    async def report(*pads, driver="ok"):
        fire(hass, "mic_state", json.dumps({"driver": driver, "opus": True, "pads": list(pads)}))
        await hass.async_block_till_done()

    await report(
        pad(), pad("not a pad"), pad(OTHER, name="x" * 65), pad("aa:bb:cc:dd:ee:ff", state="loud")
    )
    result = await hass.config_entries.options.async_init(setup.entry_id)
    assert pad_field(result) == [{"value": GREY, "label": f"{NAME} ({GREY})"}]

    await pick(hass, setup, GREY)
    for battery in (101, -1, True):
        await report(pad(battery=battery))
        assert hass.states.get(SWITCH).attributes["pads"] == [pad(battery=None)]

    await report(pad(), driver="patched")
    assert hass.states.get(SWITCH).attributes["driver"] is None
    with pytest.raises(ServiceValidationError) as error:
        await call(hass, "switch", "turn_on", SWITCH)
    assert error.value.translation_key == "mic_no_daemon"


async def test_without_pads_the_options_have_no_such_field(hass, mqtt_mock, setup):
    result = await hass.config_entries.options.async_init(setup.entry_id)
    assert "mic_pads" not in [str(key) for key in result["data_schema"].schema]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize(("on", "expected"), [(True, [(MIC, "", True)]), (False, [])])
async def test_deleting_the_box_turns_its_microphone_off(
    hass, mqtt_mock, setup, freezer, on, expected
):
    await said(hass, grey="off")
    await pick(hass, setup, GREY)
    if on:
        await call(hass, "switch", "turn_on", SWITCH)
    await advance(hass, freezer, seconds=5)  # the store is written
    mqtt_mock.async_publish.reset_mock()
    await hass.config_entries.async_remove(setup.entry_id)
    await hass.async_block_till_done()
    assert mic(mqtt_mock) == expected


# --- the yells of today ---------------------------------------------------


async def yell(hass, at, pad=GREY, levels=(-15.0,) * 8):
    payload = {"at": at, "pad": pad, "levels": list(levels), "threshold": -25}
    fire(hass, "yell", payload if isinstance(payload, str) else json.dumps(payload))
    await hass.async_block_till_done()


async def listening(hass, entry):
    await said(hass, grey="off")
    await pick(hass, entry, GREY)
    await call(hass, "switch", "turn_on", SWITCH)


def count(hass):
    return int(hass.states.get(YELLS).state)


async def press_reset(hass, user=None):
    await hass.services.async_call(
        "button", "press", {"entity_id": RESET}, blocking=True,
        context=Context(user_id=user.id if user else None),
    )
    await hass.async_block_till_done()


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_yell_counts_and_fires_the_event(hass, mqtt_mock, setup):
    events = async_capture_events(hass, "batocera_yell")
    await listening(hass, setup)
    await yell(hass, "2026-03-02T18:00:05+00:00")
    assert count(hass) == 1
    assert [e.data for e in events] == [{
        "entry_id": setup.entry_id, "name": "Arcade", "action": "detected", "count": 1,
        "pad": GREY, "levels": [-15.0] * 8, "threshold": -25}]
    assert hass.states.get(YELLS).attributes["last"] == "2026-03-02T10:00:05-08:00"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_yell_seen_twice_counts_once(hass, mqtt_mock, setup):
    events = async_capture_events(hass, "batocera_yell")
    await listening(hass, setup)
    await yell(hass, "2026-03-02T18:00:05+00:00")
    await yell(hass, "2026-03-02T18:00:05+00:00")
    assert count(hass) == 1
    assert len(events) == 1
    await yell(hass, "2026-03-02T18:00:35+00:00")
    assert count(hass) == 2
    assert len(events) == 2


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_yell_out_of_order_counts(hass, mqtt_mock, setup):
    await listening(hass, setup)
    await yell(hass, "2026-03-02T18:00:10+00:00")
    await yell(hass, "2026-03-02T18:00:05+00:00")  # the box's clock was corrected
    assert count(hass) == 2
    await yell(hass, "2026-03-02T18:00:10+00:00", pad=GREY)  # not the last one any more
    assert count(hass) == 3
    await yell(hass, "2026-03-02T18:00:20+00:00", pad=GREY)
    await yell(hass, "2026-03-02T18:00:19+00:00", pad=OTHER)  # another pad, earlier
    assert count(hass) == 5


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_with_the_toggle_off_a_yell_is_nothing(hass, mqtt_mock, setup):
    events = async_capture_events(hass, "batocera_yell")
    await said(hass, grey="off")
    await pick(hass, setup, GREY)
    await yell(hass, "2026-03-02T18:00:05+00:00")
    assert count(hass) == 0
    assert not events
    await call(hass, "switch", "turn_on", SWITCH)
    await yell(hass, "2026-03-02T18:00:35+00:00")
    assert count(hass) == 1
    await call(hass, "switch", "turn_off", SWITCH)
    await yell(hass, "2026-03-02T18:01:05+00:00")
    assert count(hass) == 1
    assert len(events) == 1


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_count_starts_over_at_midnight(hass, mqtt_mock, entry, freezer):
    freezer.move_to("2026-03-02T23:59:30-08:00")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    events = async_capture_events(hass, "batocera_yell")
    await listening(hass, entry)
    await yell(hass, "2026-03-03T07:59:31+00:00")
    await yell(hass, "2026-03-03T07:59:41+00:00")
    assert count(hass) == 2
    freezer.move_to("2026-03-03T00:00:20-08:00")  # no time fired: the yell rolls the day
    await yell(hass, "2026-03-03T08:00:20+00:00")
    assert count(hass) == 1
    assert events[-1].data["count"] == 1
    # And with no yell at all, the clock does it.
    await advance(hass, freezer, hours=24)
    assert count(hass) == 0
    assert hass.states.get(YELLS).attributes["last"] == "2026-03-03T00:00:20-08:00"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_clock_alone_starts_the_count_over(hass, mqtt_mock, entry, freezer):
    freezer.move_to("2026-03-02T23:59:30-08:00")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await listening(hass, entry)
    await yell(hass, "2026-03-03T07:59:31+00:00")
    assert count(hass) == 1
    await advance(hass, freezer, minutes=1)
    assert count(hass) == 0
    assert hass.states.get(YELLS).attributes["last"] == "2026-03-02T23:59:31-08:00"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_reset_yells(hass, mqtt_mock, setup, hass_admin_user, kid):
    hass.config_entries.async_update_entry(
        setup, options={"control_users": [kid.id], "mic_pads": [GREY]}
    )
    await said(hass, grey="off")
    await call(hass, "switch", "turn_on", SWITCH)
    for second in (5, 15, 25):
        await yell(hass, f"2026-03-02T18:00:{second:02d}+00:00")
    assert count(hass) == 3
    with pytest.raises(Unauthorized):
        await press_reset(hass, kid)
    assert count(hass) == 3
    await press_reset(hass, hass_admin_user)
    assert count(hass) == 0
    assert hass.states.get(YELLS).attributes["last"] == "2026-03-02T10:00:25-08:00"
    await yell(hass, "2026-03-02T18:00:25+00:00")  # the same one again: still nothing
    assert count(hass) == 0


@pytest.mark.parametrize(
    ("day", "expected"), [("2026-03-02", 3), ("2026-03-01", 0)]
)
@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_count_survives_a_restart(hass, mqtt_mock, entry, hass_storage, freezer, day, expected):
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
            "day": day,
            "played": 0.0,
            "yell_count": 3,
            "yell_last": "2026-03-02T17:00:00+00:00",
            "yell_pad": GREY,
        },
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert count(hass) == expected
    assert hass.states.get(YELLS).attributes["last"] == "2026-03-02T09:00:00-08:00"
    await said(hass, grey="off")
    hass.config_entries.async_update_entry(entry, options={"mic_pads": [GREY]})
    await call(hass, "switch", "turn_on", SWITCH)
    await yell(hass, "2026-03-02T17:00:00+00:00")  # delivered again after the restart
    assert count(hass) == expected


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_count_is_saved(hass, mqtt_mock, setup, hass_storage, freezer):
    await listening(hass, setup)
    await yell(hass, "2026-03-02T18:00:05+00:00")
    await advance(hass, freezer, seconds=5)
    data = hass_storage[f"batocera.{setup.entry_id}"]["data"]
    assert data["yell_count"] == 1
    assert data["yell_last"] == "2026-03-02T18:00:05+00:00"
    assert data["yell_pad"] == GREY


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_what_is_no_yell_is_dropped(hass, mqtt_mock, setup, caplog):
    events = async_capture_events(hass, "batocera_yell")
    await listening(hass, setup)
    good = {"at": "2026-03-02T18:00:05+00:00", "pad": GREY, "levels": [-15.0], "threshold": -25}
    for bad in (
        "not json",
        "{}",
        "[]",
        {**good, "at": "soon"},
        {**good, "at": "2026-03-02T18:00:05"},
        {**good, "at": "2026-02-30T25:00:00+00:00"},
        {**good, "levels": "loud"},
        {**good, "levels": [-15.0] * 61},
        {**good, "levels": ["x"]},
        {**good, "pad": 3},
        {**good, "pad": "the grey one"},
        {**good, "levels": [float("nan")]},
        {**good, "threshold": float("inf")},
        {**good, "threshold": "low"},
    ):
        fire(hass, "yell", bad if isinstance(bad, str) else json.dumps(bad))
        await hass.async_block_till_done()
    assert count(hass) == 0
    assert not events
    assert "Exception in" not in caplog.text  # dropped, not raised
    for ok in ({**good, "levels": [None, -15.0]}, {**good, "at": "2026-03-02T18:00:06+00:00", "levels": [-15.0] * 60}):
        fire(hass, "yell", json.dumps(ok))
        await hass.async_block_till_done()
    assert count(hass) == 2


def driver_issue(hass, entry):
    return ir.async_get(hass).async_get_issue("batocera", f"mic_driver_{entry.entry_id}")


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_stock_driver_is_a_repair_while_the_toggle_is_on(hass, mqtt_mock, setup):
    await said(hass, driver="stock", grey="off")
    await pick(hass, setup, GREY)
    assert driver_issue(hass, setup) is None
    await call(hass, "switch", "turn_on", SWITCH)  # a stock driver does not refuse it
    found = driver_issue(hass, setup)
    assert found.translation_key == "mic_driver"
    assert found.severity == ir.IssueSeverity.ERROR
    assert not found.is_fixable
    assert found.translation_placeholders == {
        "name": "Arcade",
        "url": "https://github.com/vjt/dualsense-mic",
    }
    await said(hass, driver="ok", grey="off")
    assert driver_issue(hass, setup) is None
    await said(hass, driver="stock", grey="off")
    assert driver_issue(hass, setup) is not None
    await call(hass, "switch", "turn_off", SWITCH)
    assert driver_issue(hass, setup) is None
    await call(hass, "switch", "turn_on", SWITCH)
    assert driver_issue(hass, setup) is not None
    await hass.config_entries.async_remove(setup.entry_id)
    assert driver_issue(hass, setup) is None


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_repair_left_by_an_earlier_load_goes(hass, mqtt_mock, setup, freezer):
    await said(hass, driver="stock", grey="off")
    await pick(hass, setup, GREY)
    await call(hass, "switch", "turn_on", SWITCH)
    await advance(hass, freezer, seconds=5)  # the store is written
    assert driver_issue(hass, setup) is not None
    assert await hass.config_entries.async_reload(setup.entry_id)
    await hass.async_block_till_done()
    await said(hass, driver="ok", grey="off")  # the driver was put right meanwhile
    assert driver_issue(hass, setup) is None
