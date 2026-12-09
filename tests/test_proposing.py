"""Proposing a cause where Horae asks for one: in the house, outside it, or in words."""

import copy

from homeassistant.data_entry_flow import FlowResultType

from custom_components.horae.const import CONF_SYSTEM_EVENTS
from custom_components.horae.wording import describe_calendar

from .conftest import RECOMMENDATION, RIVAL_SET, setup

QUIET = {CONF_SYSTEM_EVENTS: False}

INVESTIGATE = {
    **RECOMMENDATION,
    "id": 22,
    "kind": "investigate",
    "hypothesis_id": 13,
    "title": "Look for other causes of the living room temperature",
    "reason": "No listed cause explains it.",
    "plan": {"steps": "Add hypotheses to the rival set."},
    "executable": 0,
    "effects": [],
}


async def ready(hass, horae, entry):
    horae.rival_sets = [copy.deepcopy(RIVAL_SET)]
    horae.recommendations = {22: copy.deepcopy(INVESTIGATE), 21: copy.deepcopy(RECOMMENDATION)}
    hass.config_entries.async_update_entry(entry, options=QUIET)
    await setup(hass, entry)
    manager = hass.data["repairs"]["flow_manager"]
    result = await manager.async_init("horae", data={"issue_id": f"{entry.entry_id}_recommendation_22"})
    return manager, result


async def choose(manager, result, option):
    return await manager.async_configure(result["flow_id"], {"next_step_id": option})


async def test_propose_is_offered_only_where_horae_asks(hass, horae, entry):
    manager, result = await ready(hass, horae, entry)
    assert result["type"] == FlowResultType.MENU
    assert result["menu_options"] == ["propose", "accept", "reject", "leave"]
    test = await manager.async_init("horae", data={"issue_id": f"{entry.entry_id}_recommendation_21"})
    assert "propose" not in test["menu_options"]


async def test_propose_needs_the_propose_role(hass, horae, entry):
    horae.roles = {"read", "ingest", "approve"}
    manager, result = await ready(hass, horae, entry)
    assert "propose" not in result["menu_options"]
    assert "needs the propose role" in result["description_placeholders"]["note"]


async def test_a_season_outside_the_house(hass, horae, entry):
    horae.health["calendar"] = {"day_length": True, "sun": False}
    manager, result = await ready(hass, horae, entry)
    result = await choose(manager, result, "propose")
    assert result["menu_options"][0] == "propose_calendar"
    result = await choose(manager, result, "propose_calendar")
    fields = {str(k) for k in result["data_schema"].schema}
    assert {"months", "weekdays", "daylight", "daylight_hours"} <= fields and "sun" not in fields

    result = await manager.async_configure(result["flow_id"], {"daylight": "any", "direction": "either"})
    assert result["errors"] == {"base": "nothing_chosen"}

    result = await manager.async_configure(
        result["flow_id"],
        {"months": ["4", "3"], "daylight": "above", "daylight_hours": 13, "direction": "increases"},
    )
    assert result["type"] == FlowResultType.MENU and result["step_id"] == "init"
    assert horae.hypotheses == [
        {
            "rival_set_id": 3,
            "title": "In March or April with more than 13 hours of daylight",
            "condition": {"kind": "calendar", "months": [3, 4], "daylight_above": 13.0},
            "lag_min_seconds": 0,
            "lag_max_seconds": 0,
            "rationale": "Proposed by a person in Home Assistant.",
            "source": "user",
            "direction": "increases",
        }
    ]
    assert "In March or April" in result["description_placeholders"]["note"]


async def test_without_a_location_only_the_calendar_is_offered(hass, horae, entry):
    manager, result = await ready(hass, horae, entry)  # an older Horae: no calendar in health
    result = await choose(manager, await choose(manager, result, "propose"), "propose_calendar")
    fields = {str(k) for k in result["data_schema"].schema}
    assert "daylight" not in fields and "sun" not in fields
    assert "HORAE_LATITUDE" in result["description_placeholders"]["note"]
    result = await manager.async_configure(result["flow_id"], {"weekdays": ["5", "6"], "title": "Weekends"})
    assert horae.hypotheses[0]["condition"] == {"kind": "calendar", "weekdays": [5, 6]}
    assert horae.hypotheses[0]["title"] == "Weekends" and "direction" not in horae.hypotheses[0]


async def test_a_refusal_is_shown_on_the_form(hass, horae, entry):
    horae.health["calendar"] = {"day_length": True, "sun": True}
    manager, result = await ready(hass, horae, entry)
    result = await choose(manager, await choose(manager, result, "propose"), "propose_calendar")
    horae.health["calendar"] = {"day_length": False, "sun": False}  # the server changed its mind
    result = await manager.async_configure(result["flow_id"], {"daylight": "above", "daylight_hours": 14})
    assert result["errors"] == {"base": "refused"}
    assert "HORAE_LATITUDE" in result["description_placeholders"]["error"]
    assert horae.hypotheses == []


async def test_something_in_home_assistant(hass, horae, entry):
    manager, result = await ready(hass, horae, entry)
    result = await choose(manager, await choose(manager, result, "propose"), "propose_state")
    result = await manager.async_configure(
        result["flow_id"],
        {"entity": "binary_sensor.patio_door", "state": " on ", "lag_minutes": 15, "direction": "decreases"},
    )
    assert result["step_id"] == "init"
    offered = horae.hypotheses[0]
    assert offered["condition"] == {"kind": "state", "entity": "binary_sensor.patio_door", "state": "on"}
    assert offered["title"] == "binary_sensor.patio_door is on" and offered["lag_max_seconds"] == 900


async def test_any_series_horae_receives(hass, horae, entry):
    manager, result = await ready(hass, horae, entry)
    result = await choose(manager, await choose(manager, result, "propose"), "propose_series")
    result = await manager.async_configure(
        result["flow_id"], {"series": "reading:sensor.outdoor_temperature", "side": "below", "level": 2.5}
    )
    offered = horae.hypotheses[0]
    assert offered["condition"] == {
        "kind": "exceeds",
        "series": "reading:sensor.outdoor_temperature",
        "below": 2.5,
    }
    assert offered["title"] == "reading:sensor.outdoor_temperature below 2.5"


async def test_an_idea_in_words(hass, horae, entry):
    manager, result = await ready(hass, horae, entry)
    result = await choose(manager, await choose(manager, result, "propose"), "propose_words")
    result = await manager.async_configure(result["flow_id"], {"text": "the birds sing more in spring"})
    assert horae.suggestions == [{"rival_set_id": 3, "text": "the birds sing more in spring"}]
    assert "writing it down as hypotheses" in result["description_placeholders"]["note"]

    horae.health["llm"] = {"backend": None}
    result = await choose(manager, await choose(manager, result, "propose"), "propose_words")
    result = await manager.async_configure(result["flow_id"], {"text": "the neighbours' cat"})
    assert "no language model" in result["description_placeholders"]["note"]


def test_describe_calendar():
    assert describe_calendar({"weekdays": [6, 5]}) == "On Saturday or Sunday"
    assert describe_calendar({"months": [12, 1, 2]}) == "In January, February or December"
    assert describe_calendar({"sun": "down", "hour_from": 22, "hour_to": 24}) == (
        "From 22:00 to 00:00 while the sun is down"
    )
    assert describe_calendar({"daylight_below": 9.5}) == "With less than 9.5 hours of daylight"


async def test_an_older_horae_is_offered_only_what_it_takes(hass, horae, entry):
    del horae.health["calendar"]  # from before causes outside the house
    manager, result = await ready(hass, horae, entry)
    result = await choose(manager, result, "propose")
    assert result["menu_options"] == ["propose_state", "propose_series", "init"]
    assert "too old" in result["description_placeholders"]["note"]
