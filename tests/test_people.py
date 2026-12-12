"""Naming the person who decided, for a token that fronts people."""

import copy
from unittest.mock import patch

import pytest
from homeassistant.core import Context
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError

from custom_components.horae.const import (
    CONF_ACTION_ENTITIES,
    CONF_ACTIONS_ENABLED,
    CONF_PEOPLE,
    CONF_SYSTEM_EVENTS,
    DOMAIN,
)

from .conftest import ANOMALY, RECOMMENDATION, action, setup
from .test_actions import SWITCH
from .test_deciding import open_dialog, rival_set_about_the_fan

ACTING = {CONF_SYSTEM_EVENTS: False, CONF_ACTIONS_ENABLED: True, CONF_ACTION_ENTITIES: ["fan.attic"]}
EVERYTHING = {"read", "propose", "approve"}


def fronting(horae, people=None):
    horae.fronts = True
    horae.people = people if people is not None else {"mike": set(EVERYTHING)}


def as_user(user_id):
    """The dialog's requests coming from this Home Assistant user."""
    return patch("custom_components.horae.repairs.request_user", return_value=user_id)


async def test_a_decision_by_action_is_recorded_as_the_caller(hass, horae, entry, hass_admin_user):
    fronting(horae)
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    hass.config_entries.async_update_entry(
        entry, options={**ACTING, CONF_PEOPLE: {hass_admin_user.id: "mike"}}
    )
    await setup(hass, entry)
    await hass.services.async_call(
        DOMAIN,
        "decide_recommendation",
        {"recommendation_id": 21, "decision": "accept"},
        blocking=True,
        context=Context(user_id=hass_admin_user.id),
    )
    assert horae.recommendations[21]["status"] == "accepted"
    assert horae.decided_by == [("/recommendations/21/accept", "mike")]


async def test_no_one_decides_through_a_fronting_token(hass, horae, entry, hass_admin_user):
    fronting(horae)
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    hass.config_entries.async_update_entry(
        entry, options={**ACTING, CONF_PEOPLE: {hass_admin_user.id: "mike"}}
    )
    await setup(hass, entry)
    # An automation is no one, and nor is a user not linked to a person.
    for context in (None, Context(user_id="someone-else")):
        with pytest.raises(ServiceValidationError, match="not linked to a Horae person"):
            await hass.services.async_call(
                DOMAIN,
                "decide_recommendation",
                {"recommendation_id": 21, "decision": "accept"},
                blocking=True,
                context=context,
            )
    assert horae.recommendations[21]["status"] == "open" and not horae.decided_by


async def test_a_token_that_does_not_front_people_names_no_one(hass, horae, entry, hass_admin_user):
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    hass.config_entries.async_update_entry(
        entry, options={**ACTING, CONF_PEOPLE: {hass_admin_user.id: "mike"}}
    )
    await setup(hass, entry)
    await hass.services.async_call(
        DOMAIN,
        "decide_recommendation",
        {"recommendation_id": 21, "decision": "reject"},
        blocking=True,
        context=Context(user_id=hass_admin_user.id),
    )
    # Horae refuses a name from a token that does not front people.
    assert horae.decided_by == [("/recommendations/21/reject", None)]


async def test_a_plan_approved_in_its_dialog_names_who_approved(hass, horae, entry, hass_admin_user):
    fronting(horae)
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    horae.anomalies = [copy.deepcopy(ANOMALY)]
    horae.rival_sets = [rival_set_about_the_fan()]
    horae.plan = [action(31, "test", "on"), action(32, "restore", "off")]
    hass.states.async_set("fan.attic", "off")
    hass.config_entries.async_update_entry(
        entry, options={**ACTING, CONF_PEOPLE: {hass_admin_user.id: "mike"}}
    )
    await setup(hass, entry)
    with as_user(hass_admin_user.id):
        manager, result = await open_dialog(hass, entry)
        assert result["menu_options"][0] == "approve"
        result = await manager.async_configure(result["flow_id"], {"next_step_id": "approve"})
        result = await manager.async_configure(result["flow_id"], {})
    assert result["step_id"] == "approved"
    assert horae.decided_by == [("/recommendations/21/approve", "mike")]


async def test_a_user_with_no_person_is_offered_no_decision(hass, horae, entry, hass_admin_user):
    fronting(horae)
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    horae.anomalies = [copy.deepcopy(ANOMALY)]
    horae.rival_sets = [rival_set_about_the_fan()]
    hass.config_entries.async_update_entry(
        entry, options={**ACTING, CONF_PEOPLE: {hass_admin_user.id: "mike"}}
    )
    await setup(hass, entry)
    with as_user("someone-else"):
        _, result = await open_dialog(hass, entry)
    assert not {"approve", "accept", "reject"} & set(result["menu_options"])
    assert "not linked to a Horae person" in result["description_placeholders"]["note"]


async def test_a_person_horae_does_not_let_approve_is_offered_no_decision(
    hass, horae, entry, hass_admin_user
):
    fronting(horae, {"guest": {"read"}})
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    hass.config_entries.async_update_entry(
        entry, options={**ACTING, CONF_PEOPLE: {hass_admin_user.id: "guest"}}
    )
    await setup(hass, entry)
    with as_user(hass_admin_user.id):
        _, result = await open_dialog(hass, entry)
    assert not {"approve", "accept", "reject"} & set(result["menu_options"])
    assert "Horae does not let guest decide" in result["description_placeholders"]["note"]


async def test_the_stop_switch_names_who_turned_it(hass, horae, entry, hass_admin_user):
    fronting(horae)
    horae.recommendations = {21: {**copy.deepcopy(RECOMMENDATION), "status": "approved"}}
    hass.config_entries.async_update_entry(
        entry, options={**ACTING, CONF_PEOPLE: {hass_admin_user.id: "mike"}}
    )
    await setup(hass, entry)
    assert hass.states.get(SWITCH).state == "on"
    await hass.services.async_call(
        "switch",
        "turn_off",
        {"entity_id": SWITCH},
        blocking=True,
        context=Context(user_id=hass_admin_user.id),
    )
    assert horae.health["actions"]["halted"] is True
    assert horae.decided_by == [("/actions/halt", "mike")]


async def test_the_stop_switch_is_unavailable_when_no_one_may_approve(hass, horae, entry):
    fronting(horae)
    hass.config_entries.async_update_entry(entry, options=ACTING)
    await setup(hass, entry)
    # The token by itself may not approve, and no person is linked.
    assert hass.states.get(SWITCH).state == "unavailable"


async def test_linking_users_to_people(hass, horae, entry, hass_admin_user):
    fronting(horae)
    await setup(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "people"})
    assert result["step_id"] == "people"
    field = hass_admin_user.name
    assert field in result["data_schema"].schema

    result = await hass.config_entries.options.async_configure(result["flow_id"], {field: "nobody"})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {field: "unknown_person"}

    result = await hass.config_entries.options.async_configure(result["flow_id"], {field: " mike "})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_PEOPLE] == {hass_admin_user.id: "mike"}


async def test_the_dialog_knows_who_opened_it(hass, horae, entry, hass_client, hass_admin_user):
    """Through Home Assistant's own HTTP API, as the frontend opens a repair."""
    from homeassistant.setup import async_setup_component

    fronting(horae)
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    hass.config_entries.async_update_entry(
        entry, options={**ACTING, CONF_PEOPLE: {hass_admin_user.id: "mike"}}
    )
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "repairs", {})
    await setup(hass, entry)
    client = await hass_client()
    resp = await client.post(
        "/api/repairs/issues/fix",
        json={"handler": DOMAIN, "issue_id": f"{entry.entry_id}_recommendation_21"},
    )
    flow = await resp.json()
    assert "accept" in flow["menu_options"]
    resp = await client.post(f"/api/repairs/issues/fix/{flow['flow_id']}", json={"next_step_id": "accept"})
    assert resp.status == 200
    assert horae.decided_by == [("/recommendations/21/accept", "mike")]
