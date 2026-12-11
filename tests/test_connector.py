"""Registering as a connector, token roles, and schedules."""

import copy
from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType

from custom_components.horae.const import (
    CONF_ACTION_ENTITIES,
    CONF_ACTIONS_ENABLED,
    CONF_SYSTEM_EVENTS,
    CONF_TOKEN,
    CONF_URL,
    DOMAIN,
)

from .conftest import ANOMALY, RECOMMENDATION, SCHEDULE, TOKEN, URL, VERSION, action, setup, wait_for
from .test_deciding import open_dialog, rival_set_about_the_fan

QUIET = {CONF_SYSTEM_EVENTS: False}
HEATING = {**QUIET, CONF_ACTIONS_ENABLED: True, CONF_ACTION_ENTITIES: ["switch.heater"]}
SWITCH = "switch.horae_horae_test_8750_allow_actions"


def schedule_action(id_, kind, state, at):
    return {
        **action(id_, kind, state, entity="switch.heater"),
        "recommendation_id": 31, "rival_set_id": 0, "hypothesis_id": None,
        "lever": "physical/switchable", "not_before": at,
    }  # fmt: skip


# Registering


async def test_registers_what_it_does_and_keeps_it_up(hass, horae, entry):
    """Without actions it says only that it sends events, topology and changes,
    and registering again every few minutes is the heartbeat."""
    with patch("custom_components.horae.connector.REGISTER_INTERVAL", 0.01):
        await setup(hass, entry)
        await wait_for(lambda: horae.registrations >= 3)
    assert horae.connector == {
        "system": "home_assistant",
        "version": VERSION,
        "parts": ["events", "topology", "changes"],
        "capabilities": [],
    }
    assert entry.runtime_data.registration.last_error is None


async def test_a_token_without_execute_registers_without_actions(hass, horae, entry):
    horae.roles -= {"execute"}
    hass.config_entries.async_update_entry(entry, options=HEATING)
    await setup(hass, entry)
    await wait_for(lambda: horae.connector is not None)
    assert horae.connector["parts"] == ["events", "topology"]
    assert horae.connector["capabilities"] == []
    registration = entry.runtime_data.registration
    assert "execute role" in registration.limited
    assert registration.last_error is None
    reachable = hass.states.get("binary_sensor.horae_horae_test_8750_reachable")
    assert reachable.attributes["roles"] == ["approve", "ingest", "propose", "read"]


async def test_an_older_server_without_registration_still_works(hass, horae, entry):
    horae.old = True
    await setup(hass, entry)
    registration = entry.runtime_data.registration
    await wait_for(lambda: registration.last_error is not None)
    assert registration.last_error == "this Horae server does not take registrations"
    assert entry.runtime_data.coordinator.data.reachable
    assert entry.runtime_data.coordinator.data.roles is None  # so every control is offered


# Roles


async def test_config_flow_needs_read_and_ingest(hass, horae):
    horae.roles = {"read", "propose"}
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: URL, CONF_TOKEN: TOKEN}
    )
    assert result["errors"] == {"base": "missing_roles"}
    assert result["description_placeholders"] == {"missing": "ingest"}

    horae.roles = {"read", "ingest"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: URL, CONF_TOKEN: TOKEN}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_config_flow_accepts_an_older_server_without_whoami(hass, horae):
    horae.old = True
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: URL, CONF_TOKEN: TOKEN}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_a_missing_role_is_not_a_refused_token(hass, horae, entry):
    """A 403 means the token lacks a role: events are kept, not discarded as
    invalid, and the user is not asked to re-enter the token."""
    horae.roles = {"read"}
    hass.states.async_set("sensor.attic_temperature", "9")
    await setup(hass, entry)
    forwarder = entry.runtime_data.forwarder
    hass.states.async_set("sensor.attic_temperature", "10")
    await wait_for(lambda: forwarder.last_error is not None)
    assert forwarder.last_error == "this token lacks the role"
    assert forwarder.buffered >= 1 and forwarder.rejected == 0
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_without_approve_the_dialog_only_informs(hass, horae, entry):
    horae.roles -= {"approve"}
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    horae.anomalies = [copy.deepcopy(ANOMALY)]
    horae.rival_sets = [rival_set_about_the_fan()]
    hass.config_entries.async_update_entry(
        entry, options={**QUIET, CONF_ACTIONS_ENABLED: True, CONF_ACTION_ENTITIES: ["fan.attic"]}
    )
    await setup(hass, entry)
    _, result = await open_dialog(hass, entry)
    assert result["menu_options"] == ["leave"]
    assert "approve role" in result["description_placeholders"]["note"]
    # Halting and resuming need the role too.
    assert hass.states.get(SWITCH).state == "unavailable"


# Schedules


async def test_a_schedule_is_shown_step_by_step_and_on_the_sensor(hass, horae, entry):
    horae.recommendations = {31: copy.deepcopy(SCHEDULE)}
    hass.config_entries.async_update_entry(entry, options=HEATING)
    await setup(hass, entry)

    _, result = await open_dialog(hass, entry, 31)
    assert result["menu_options"] == ["approve", "accept", "reject", "leave"]
    details = result["description_placeholders"]["details"]
    # Local times: 12:15 UTC is 04:15 in the test instance's US/Pacific.
    assert "- Sun 29 Nov 04:15: turn `switch.heater` on" in details
    assert "- Sun 29 Nov 04:45: turn `switch.heater` off" in details
    assert (
        "`reading:sensor.hall_temperature`: about 19.8 on average (90% band 19.2 to 20.2); "
        "about 18.7 if left alone"
    ) in details
    assert "Hall comfort (at_risk): -2 hours outside its bounds over 12 hours" in details

    listed = hass.states.get("sensor.horae_horae_test_8750_open_recommendations").attributes
    schedule = listed["recommendations"][0]["schedule"]
    assert schedule["start"] == "2026-11-29T12:00:00+00:00"
    assert schedule["if_left"] == SCHEDULE["plan"]["if_left"]


async def test_approval_names_the_plan_shown_and_a_changed_plan_is_shown_again(hass, horae, entry):
    horae.recommendations = {31: copy.deepcopy(SCHEDULE)}
    horae.plan = [
        schedule_action(41, "schedule", "on", "2026-11-29T12:15:00+00:00"),
        schedule_action(42, "schedule", "off", "2026-11-29T12:45:00+00:00"),
    ]
    hass.config_entries.async_update_entry(entry, options=HEATING)
    await setup(hass, entry)

    manager, result = await open_dialog(hass, entry, 31)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "approve"})
    assert result["step_id"] == "approve"
    assert "`switch.heater`" in result["description_placeholders"]["note"]

    # Horae plans again while the person reads, so the plan they saw is refused.
    horae.recommendations[31]["plan"]["start"] = "2026-11-29T12:15:00+00:00"
    horae.recommendations[31]["plan"]["steps"][0]["at"] = "2026-11-29T12:30:00+00:00"
    result = await manager.async_configure(result["flow_id"], {})
    assert horae.approvals == [{"start": "2026-11-29T12:00:00+00:00"}]
    assert result["step_id"] == "approve" and not horae.actions
    assert "The plan changed after it was shown" in result["description_placeholders"]["note"]
    assert "04:30: turn `switch.heater` on" in result["description_placeholders"]["details"]

    result = await manager.async_configure(result["flow_id"], {})
    assert horae.approvals[-1] == {"start": "2026-11-29T12:15:00+00:00"}
    assert result["step_id"] == "approved"
    assert "turn `switch.heater` on [approved]" in result["description_placeholders"]["actions"]


async def test_a_schedule_off_the_allow_list_cannot_be_approved(hass, horae, entry):
    horae.recommendations = {31: copy.deepcopy(SCHEDULE)}
    hass.config_entries.async_update_entry(entry, options={**HEATING, CONF_ACTION_ENTITIES: ["fan.attic"]})
    await setup(hass, entry)
    _, result = await open_dialog(hass, entry, 31)
    assert "approve" not in result["menu_options"]
    assert "`switch.heater` is not on the list" in result["description_placeholders"]["note"]


async def test_schedule_actions_are_carried_out(hass, horae, entry):
    horae.recommendations = {31: {**copy.deepcopy(SCHEDULE), "status": "approved"}}
    horae.actions = {41: schedule_action(41, "schedule", "on", "2026-11-29T12:15:00+00:00")}
    hass.states.async_set("switch.heater", "off")
    hass.config_entries.async_update_entry(entry, options=HEATING)
    await setup(hass, entry)
    await wait_for(lambda: horae.results)
    assert horae.results == [{"id": 41, "outcome": "succeeded", "previous_state": "off", "note": None}]
    assert entry.runtime_data.actions.carried_out == 1
