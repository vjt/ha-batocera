"""Who may launch, pause and stop games: admins and the users in the options."""

import pytest

from homeassistant.core import Context
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import Unauthorized

from conftest import TOPIC
from test_entities import call, play, published


async def stop_as(hass, user, service=("button", "press", "button.arcade_stop_game")):
    domain, name, entity_id = service
    await hass.services.async_call(
        domain, name, {"entity_id": entity_id}, blocking=True,
        context=Context(user_id=user.id if user else None),
    )


@pytest.mark.parametrize(
    "service",
    [("button", "press", "button.arcade_stop_game"),
     ("media_player", "media_stop", "media_player.arcade")],
)
async def test_stop_is_for_admins_and_chosen_users(
    hass, mqtt_mock, setup, hass_admin_user, kid, service
):
    await play(hass)
    mqtt_mock.async_publish.reset_mock()
    with pytest.raises(Unauthorized):
        await stop_as(hass, kid, service)
    assert published(mqtt_mock) == []

    await stop_as(hass, hass_admin_user, service)
    await stop_as(hass, None, service)  # an automation
    assert published(mqtt_mock) == [(f"{TOPIC}/cmd", "stop", False)] * 2

    hass.config_entries.async_update_entry(
        setup, options={"control_users": [kid.id]}
    )
    await stop_as(hass, kid, service)
    assert len(published(mqtt_mock)) == 3


@pytest.mark.parametrize(
    "service",
    [("number", "set_value", "number.arcade_daily_limit", {"value": 30}),
     ("number", "set_value", "number.arcade_play_block", {"value": 30}),
     ("number", "set_value", "number.arcade_break", {"value": 30}),
     ("number", "set_value", "number.arcade_warning", {"value": 10}),
     ("time", "set_value", "time.arcade_allowed_from", {"time": "08:00:00"}),
     ("time", "set_value", "time.arcade_allowed_until", {"time": "20:00:00"}),
     ("switch", "turn_on", "switch.arcade_manual_lock", {})],
)
async def test_limits_are_for_admins_only(
    hass, mqtt_mock, setup, hass_admin_user, kid, service
):
    domain, name, entity_id, data = service

    async def change_as(user):
        await hass.services.async_call(
            domain, name, {"entity_id": entity_id, **data}, blocking=True,
            context=Context(user_id=user.id if user else None),
        )
        await hass.async_block_till_done()

    before = hass.states.get(entity_id).state
    # allowed to play is not allowed to change the limits
    hass.config_entries.async_update_entry(setup, options={"control_users": [kid.id]})
    with pytest.raises(Unauthorized):
        await change_as(kid)
    assert hass.states.get(entity_id).state == before

    await change_as(None)  # an automation
    assert hass.states.get(entity_id).state != before
    await change_as(hass_admin_user)


async def test_inactive_user_may_not(hass, mqtt_mock, setup, kid):
    await play(hass)
    hass.config_entries.async_update_entry(
        setup, options={"control_users": [kid.id]}
    )
    kid.is_active = False
    with pytest.raises(Unauthorized):
        await stop_as(hass, kid)


async def test_options_flow_lists_non_admin_users(
    hass, mqtt_mock, setup, hass_admin_user, kid
):
    await hass.auth.async_create_user("Gone", group_ids=["system-users"])
    gone = [u for u in await hass.auth.async_get_users() if u.name == "Gone"][0]
    await hass.auth.async_deactivate_user(gone)
    result = await hass.config_entries.options.async_init(setup.entry_id)
    assert result["type"] is FlowResultType.FORM
    options = result["data_schema"].schema["control_users"].config["options"]
    assert options == [{"value": kid.id, "label": "Kid"}]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"control_users": [kid.id]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup.options == {"control_users": [kid.id]}


async def access(client, entry_id):
    await client.send_json_auto_id({"type": "batocera/access", "entry_id": entry_id})
    return await client.receive_json()


async def test_access_command(hass, mqtt_mock, setup, kid, hass_ws_client):
    admin = await hass_ws_client(hass)
    assert (await access(admin, setup.entry_id))["result"] == {"control": True}
    assert (await access(admin, "nope"))["error"]["code"] == "not_found"

    refresh = await hass.auth.async_create_refresh_token(kid, "https://example.com/app")
    client = await hass_ws_client(hass, hass.auth.async_create_access_token(refresh))
    assert (await access(client, setup.entry_id))["result"] == {"control": False}
    hass.config_entries.async_update_entry(setup, options={"control_users": [kid.id]})
    assert (await access(client, setup.entry_id))["result"] == {"control": True}
