"""The microphone: its toggle, the level of a yell and the pads that listen."""

import json

import pytest

from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import Context
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er

from conftest import TOPIC, suggested
from test_entities import advance, call, fire, published

GREY, OTHER = "0c:27:56:26:bd:cb", "d4:2f:4b:a5:47:d6"
MIC = f"{TOPIC}/mic"
ON = '{"pads":["0c:27:56:26:bd:cb"],"threshold":-25,"need":8,"window":12}'
NAME = "DualSense Wireless Controller"
NEW = ("switch.arcade_microphone", "number.arcade_yell_threshold")
SWITCH, SLIDER = NEW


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


async def test_without_pads_the_options_have_no_such_field(hass, mqtt_mock, setup):
    result = await hass.config_entries.options.async_init(setup.entry_id)
    assert "mic_pads" not in [str(key) for key in result["data_schema"].schema]
