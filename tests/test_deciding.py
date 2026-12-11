"""Objectives, anomaly triage, recommendations and their repair dialogs."""

import copy

from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.horae.const import (
    CONF_ACTION_ENTITIES,
    CONF_ACTIONS_ENABLED,
    CONF_NOTIFY,
    CONF_SYSTEM_EVENTS,
    DOMAIN,
)

from .conftest import ANOMALY, OBJECTIVES, RECOMMENDATION, RIVAL_SET, action, setup, wait_for

QUIET = {CONF_SYSTEM_EVENTS: False}
ACTING = {**QUIET, CONF_ACTIONS_ENABLED: True, CONF_ACTION_ENTITIES: ["fan.attic"]}


async def refresh(hass, entry):
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()


def rival_set_about_the_fan():
    rival_set = copy.deepcopy(RIVAL_SET)
    rival_set["hypotheses"][0]["condition"] = {"kind": "state", "entity": "fan.attic", "state": "on"}
    return rival_set


def issue_for(hass, entry, rec_id=21):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{entry.entry_id}_recommendation_{rec_id}")


async def open_dialog(hass, entry, rec_id=21):
    manager = hass.data["repairs"]["flow_manager"]
    result = await manager.async_init(DOMAIN, data={"issue_id": f"{entry.entry_id}_recommendation_{rec_id}"})
    return manager, result


async def test_a_sensor_per_objective(hass, horae, entry, entity_registry):
    horae.objectives = copy.deepcopy(OBJECTIVES)
    await setup(hass, entry)

    comfort = hass.states.get("sensor.horae_horae_test_8750_objective_hall_comfort")
    assert comfort.state == "at_risk"
    assert comfort.attributes["kind"] == "slo"
    assert comfort.attributes["error_budget_left"] == "40%"
    assert comfort.attributes["burn_rate_1h"] == 3.0

    energy = hass.states.get("sensor.horae_horae_test_8750_objective_heating_energy")
    assert energy.state == "ok"
    assert energy.attributes["spent_of_cap"] == "412.5 of 900 kWh"
    assert energy.attributes["projected"] == 880.0

    horae.objectives[1]["status"] = {"status": "breached", "spent": 950, "cap": 900}
    del horae.objectives[0]
    await refresh(hass, entry)
    assert hass.states.get("sensor.horae_horae_test_8750_objective_heating_energy").state == "breached"
    assert entity_registry.async_get("sensor.horae_horae_test_8750_objective_hall_comfort") is None


async def test_only_urgent_anomalies_notify_by_default(hass, horae, entry):
    horae.anomalies = [
        {**ANOMALY, "id": 1, "importance": "urgent"},
        {**ANOMALY, "id": 2, "importance": "relevant"},
        {**ANOMALY, "id": 3},  # an older server sends no importance
    ]
    await setup(hass, entry)
    notes = hass.states.async_entity_ids("persistent_notification")
    notifications = hass.data["persistent_notification"]
    assert list(notifications) == [f"horae_{entry.entry_id}_anomaly_1"]
    assert "at risk or breached" in notifications[f"horae_{entry.entry_id}_anomaly_1"]["message"]
    assert not notes
    counts = hass.states.get("sensor.horae_horae_test_8750_open_anomalies").attributes
    assert (counts["urgent"], counts["relevant"], counts["informational"]) == (1, 1, 1)

    # Importance can rise after an anomaly opens; and a closed one is dismissed.
    horae.anomalies = [{**ANOMALY, "id": 2, "importance": "urgent"}]
    await refresh(hass, entry)
    assert list(notifications) == [f"horae_{entry.entry_id}_anomaly_2"]


async def test_notification_level_can_be_widened_or_turned_off(hass, horae, entry):
    horae.anomalies = [{**ANOMALY, "id": 2, "importance": "relevant"}, {**ANOMALY, "id": 3}]
    hass.config_entries.async_update_entry(entry, options={**QUIET, CONF_NOTIFY: "relevant"})
    await setup(hass, entry)
    assert list(hass.data["persistent_notification"]) == [f"horae_{entry.entry_id}_anomaly_2"]

    hass.config_entries.async_update_entry(entry, options={**QUIET, CONF_NOTIFY: "none"})
    await hass.async_block_till_done()
    horae.anomalies = [{**ANOMALY, "id": 9, "importance": "urgent"}]
    await refresh(hass, entry)
    assert f"horae_{entry.entry_id}_anomaly_9" not in hass.data["persistent_notification"]


async def test_recommendation_becomes_a_repair_and_an_event(hass, horae, entry):
    events = async_capture_events(hass, "horae_recommendation")
    await setup(hass, entry)
    assert issue_for(hass, entry) is None

    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    await refresh(hass, entry)
    issue = issue_for(hass, entry)
    assert issue.is_fixable
    assert issue.translation_placeholders == {
        "heading": "Horae recommends: Test whether Attic fan is a cause"
    }
    assert [(e.data["action"], e.data["id"]) for e in events] == [("opened", 21)]
    state = hass.states.get("sensor.horae_horae_test_8750_open_recommendations")
    assert state.state == "1"
    assert state.attributes["recommendations"][0]["effects"] == [
        "Hall comfort (ok): +1.5 hours outside its bounds over 7 days"
    ]

    # Withdrawn by Horae: the repair goes.
    horae.recommendations = {}
    await refresh(hass, entry)
    assert issue_for(hass, entry) is None
    assert events[-1].data["action"] == "closed"


async def test_a_repair_goes_when_its_anomaly_closes(hass, horae, entry):
    horae.anomalies = [copy.deepcopy(ANOMALY)]
    horae.rival_sets = [copy.deepcopy(RIVAL_SET)]
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    await setup(hass, entry)
    assert issue_for(hass, entry) is not None

    # Horae keeps the recommendation open, but there is nothing to ask now.
    horae.anomalies = []
    await refresh(hass, entry)
    assert issue_for(hass, entry) is None
    state = hass.states.get("sensor.horae_horae_test_8750_open_recommendations")
    assert state.state == "1"

    # One a person has accepted stays, so they can report and finish it.
    horae.recommendations[21]["status"] = "accepted"
    await refresh(hass, entry)
    assert issue_for(hass, entry).translation_placeholders["heading"].startswith("Accepted")

    # A recommendation not about an anomaly is shown as before.
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    horae.rival_sets = [{**copy.deepcopy(RIVAL_SET), "anomaly_id": None}]
    await refresh(hass, entry)
    assert issue_for(hass, entry) is not None


async def test_dialog_shows_the_whole_recommendation(hass, horae, entry):
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    hass.config_entries.async_update_entry(entry, options=QUIET)
    await setup(hass, entry)
    _, result = await open_dialog(hass, entry)
    assert result["type"] is FlowResultType.MENU
    # Not approvable: carrying out actions has not been turned on.
    assert result["menu_options"] == ["accept", "reject", "leave"]
    details = result["description_placeholders"]["details"]
    for expected in (
        "stands at 62% from watching alone",
        "**What to do:** Switch it on or off.",
        "Effort: 1 of 5 (trivial)",
        "Risk: low",
        "Chance the test settles it: 80%",
        "they cannot be added together",
        "- Hall comfort (ok): +1.5 hours outside its bounds over 7 days",
    ):
        assert expected in details
    assert "turn on carrying out actions" in result["description_placeholders"]["note"]


async def test_accept_report_stretches_and_mark_done(hass, horae, entry):
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    await setup(hass, entry)
    manager, result = await open_dialog(hass, entry)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "accept"})
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "accepted")
    await hass.async_block_till_done()
    assert horae.recommendations[21]["status"] == "accepted"
    assert issue_for(hass, entry).translation_placeholders["heading"].startswith("Accepted, to be done")

    manager, result = await open_dialog(hass, entry)
    assert result["menu_options"] == ["report", "done", "leave"]
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "report"})
    assert result["type"] is FlowResultType.FORM

    backwards = {"held": True, "since": "2026-11-28 15:00:00", "until": "2026-11-28 14:00:00"}
    result = await manager.async_configure(result["flow_id"], backwards)
    assert result["errors"] == {"base": "until_before_since"}
    result = await manager.async_configure(
        result["flow_id"], {"held": False, "since": "2026-11-28 14:00:00", "until": "2026-11-28 15:00:00"}
    )
    assert result["type"] is FlowResultType.MENU  # back to the menu, to report another
    assert "so far in this dialog: 1" in result["description_placeholders"]["note"]
    assert horae.interventions == [
        {
            "hypothesis_id": 11,
            "recommendation_id": 21,
            "held": False,
            "since": "2026-11-28T22:00:00+00:00",
            "until": "2026-11-28T23:00:00+00:00",
        }
    ]  # fmt: skip  (the dialog takes local time; the test instance is in US/Pacific)

    result = await manager.async_configure(result["flow_id"], {"next_step_id": "done"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert horae.recommendations[21]["status"] == "done"
    assert issue_for(hass, entry) is None


async def test_reject(hass, horae, entry):
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    await setup(hass, entry)
    manager, result = await open_dialog(hass, entry)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "reject"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert horae.recommendations[21]["status"] == "rejected"
    assert issue_for(hass, entry) is None


async def test_approval_is_offered_only_for_an_allowed_entity(hass, horae, entry):
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    horae.anomalies = [copy.deepcopy(ANOMALY)]
    horae.rival_sets = [rival_set_about_the_fan()]
    hass.config_entries.async_update_entry(
        entry, options={**QUIET, CONF_ACTIONS_ENABLED: True, CONF_ACTION_ENTITIES: ["switch.other"]}
    )
    await setup(hass, entry)
    _, result = await open_dialog(hass, entry)
    assert "approve" not in result["menu_options"]
    assert "`fan.attic` is not on the list" in result["description_placeholders"]["note"]


async def test_approve_shows_the_plan_first_and_calls_nothing_until_confirmed(hass, horae, entry):
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    horae.anomalies = [copy.deepcopy(ANOMALY)]
    horae.rival_sets = [rival_set_about_the_fan()]
    horae.plan = [action(31, "test", "on"), action(32, "restore", "off")]
    hass.states.async_set("fan.attic", "off")
    hass.config_entries.async_update_entry(entry, options=ACTING)
    await setup(hass, entry)

    manager, result = await open_dialog(hass, entry)
    assert result["menu_options"][0] == "approve"
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "approve"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "approve"
    assert "Hold it on for 3 windows" in result["description_placeholders"]["details"]
    assert "`fan.attic`" in result["description_placeholders"]["note"]
    assert horae.recommendations[21]["status"] == "open" and not horae.actions  # nothing sent yet

    result = await manager.async_configure(result["flow_id"], {})
    assert result["step_id"] == "approved"
    listed = result["description_placeholders"]["actions"]
    # Times are local: the plan's 11:00 UTC is 03:00 in the test instance's US/Pacific.
    assert "- Sun 29 Nov 03:00: turn `fan.attic` on [approved]" in listed
    assert "turn `fan.attic` off (putting it back)" in listed
    result = await manager.async_configure(result["flow_id"], {})
    assert result["reason"] == "approved"


async def test_a_plan_under_way_can_be_stopped_from_its_repair(hass, horae, entry):
    horae.recommendations = {21: {**copy.deepcopy(RECOMMENDATION), "status": "approved"}}
    horae.actions = {31: {**action(31, "test", "on"), "not_before": "2099-01-01T00:00:00+00:00"}}
    hass.config_entries.async_update_entry(entry, options=QUIET)  # not acting, so nothing is claimed
    await setup(hass, entry)
    # Horae does not list approved recommendations; it is found through its actions.
    assert (
        issue_for(hass, entry)
        .translation_placeholders["heading"]
        .startswith("Home Assistant is carrying out")
    )
    manager, result = await open_dialog(hass, entry)
    assert result["menu_options"] == ["cancel", "leave"]
    assert "turn `fan.attic` on" in result["description_placeholders"]["note"]
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "cancel"})
    result = await manager.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert horae.recommendations[21]["status"] == "cancelled"
    assert horae.actions[31]["status"] == "cancelled"


async def test_services_for_deciding_and_reporting(hass, horae, entry):
    horae.recommendations = {21: copy.deepcopy(RECOMMENDATION)}
    await setup(hass, entry)
    await hass.services.async_call(
        DOMAIN, "decide_recommendation", {"recommendation_id": 21, "decision": "accept"}, blocking=True
    )
    assert horae.recommendations[21]["status"] == "accepted"
    await hass.services.async_call(
        DOMAIN,
        "report_intervention",
        {"hypothesis_id": 11, "held": True, "recommendation_id": 21,
         "since": "2026-11-28T14:00:00+00:00", "until": "2026-11-28T15:00:00+00:00"},
        blocking=True,
    )  # fmt: skip
    assert horae.interventions[0]["held"] is True
    assert horae.interventions[0]["since"] == "2026-11-28T14:00:00+00:00"
    # There is deliberately no way to approve a plan from an automation.
    assert not hass.services.has_service(DOMAIN, "approve")
    assert not hass.services.has_service(DOMAIN, "approve_recommendation")


async def test_an_older_server_without_the_new_endpoints_still_works(hass, horae, entry):
    horae.old = True
    horae.anomalies = [ANOMALY]
    await setup(hass, entry)
    assert hass.states.get("binary_sensor.horae_horae_test_8750_reachable").state == "on"
    assert hass.states.get("sensor.horae_horae_test_8750_open_anomalies").state == "1"
    assert hass.states.get("sensor.horae_horae_test_8750_open_recommendations").state == "0"


async def test_stream_events_refresh_at_once(hass, horae, entry):
    """hello means events may have been missed, and an event with a name this
    version does not know is still a notice that something changed."""
    await setup(hass, entry)
    assert hass.states.get("sensor.horae_horae_test_8750_open_anomalies").state == "0"
    horae.anomalies = [ANOMALY]
    horae.stream = (
        b'id: 0\nevent: hello\ndata: {"version": "0.1.0"}\n\n'
        b": keep-alive\n\n"
        b'event: some.future_event\ndata: {"x": 1}\n\n'
    )
    entry.runtime_data.coordinator.start_stream()
    await wait_for(lambda: hass.states.get("sensor.horae_horae_test_8750_open_anomalies").state == "1")


async def test_the_decision_models_view_is_shown_with_the_recommendation(hass, horae, entry):
    decider = {"model": "clef", "probability": 0.62, "wait": 0.1, "its_choice": True, "ranking": False}
    horae.recommendations = {21: {**copy.deepcopy(RECOMMENDATION), "decider": decider}}
    hass.config_entries.async_update_entry(entry, options=QUIET)
    await setup(hass, entry)

    _, result = await open_dialog(hass, entry)
    details = result["description_placeholders"]["details"]
    assert "a 62% chance this is the one to take next" in details
    assert "not Horae's choice" in details
    listed = hass.states.get("sensor.horae_horae_test_8750_open_recommendations").attributes
    assert listed["recommendations"][0]["decider"] == decider
