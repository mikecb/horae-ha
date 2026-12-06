"""Carrying out what Horae asks for, and refusing what it may not."""

import copy
from unittest.mock import patch

from pytest_homeassistant_custom_component.common import async_capture_events, async_mock_service

from custom_components.horae.const import CONF_ACTION_ENTITIES, CONF_ACTIONS_ENABLED, CONF_SYSTEM_EVENTS

from .conftest import RECOMMENDATION, VERSION, action, setup, wait_for

ACTING = {CONF_SYSTEM_EVENTS: False, CONF_ACTIONS_ENABLED: True, CONF_ACTION_ENTITIES: ["fan.attic"]}
SWITCH = "switch.horae_horae_test_8750_allow_actions"


async def acting(hass, horae, entry, options=ACTING):
    horae.recommendations = {21: {**copy.deepcopy(RECOMMENDATION), "status": "approved"}}
    hass.config_entries.async_update_entry(entry, options=options)
    hass.states.async_set("fan.attic", "off")
    return async_mock_service(hass, "fan", "turn_on"), async_mock_service(hass, "fan", "turn_off")


async def test_a_due_action_is_claimed_carried_out_and_reported(hass, horae, entry):
    turn_on, turn_off = await acting(hass, horae, entry)
    horae.actions = {31: action(31, "test", "on")}
    events = async_capture_events(hass, "horae_action")
    await setup(hass, entry)
    await wait_for(lambda: horae.results)

    assert [c.data for c in turn_on] == [{"entity_id": "fan.attic"}] and not turn_off
    # previous_state is what the fan was just before, so Horae can put it back.
    assert horae.results == [{"id": 31, "outcome": "succeeded", "previous_state": "off", "note": None}]
    assert events[0].data["outcome"] == "succeeded" and events[0].data["entity_id"] == "fan.attic"
    await wait_for(lambda: hass.states.get(SWITCH).attributes["carried_out"] == 1)

    # Putting it back is an action like any other.
    hass.states.async_set("fan.attic", "on")
    horae.actions[32] = action(32, "restore", "off")
    await wait_for(lambda: len(horae.results) == 2)
    assert [c.data for c in turn_off] == [{"entity_id": "fan.attic"}]
    assert horae.results[1]["previous_state"] == "on"


async def test_only_the_allow_list_is_registered_and_the_rest_is_left_alone(hass, horae, entry):
    """Horae lets a connector claim only what it registered, so an action on
    an entity off the list is left for another connector, not taken and refused."""
    await acting(hass, horae, entry, {**ACTING, CONF_ACTION_ENTITIES: ["fan.attic", "lock.front_door"]})
    horae.actions = {41: action(41, "test", "on", entity="fan.kitchen")}
    await setup(hass, entry)
    await wait_for(lambda: horae.connector is not None)
    assert horae.connector == {
        "system": "home_assistant",
        "version": VERSION,
        "parts": ["events", "topology", "actions"],
        # Only what Home Assistant can switch on and off, whatever is listed.
        "capabilities": [{"operation": "set_state", "entities": ["fan.attic"]}],
    }
    runner = entry.runtime_data.actions
    await wait_for(lambda: runner.last_claim_refused is not None)
    assert "has not registered" in runner.last_claim_refused
    assert horae.actions[41]["status"] == "approved" and not horae.results


async def test_what_is_not_allowed_is_refused_at_once_not_left_to_time_out(hass, horae, entry):
    """Should Horae ever let a claim through, the allow-list here still holds."""
    turn_on, _ = await acting(hass, horae, entry)
    horae.check_claims = False
    lock_turn_on = async_mock_service(hass, "lock", "turn_on")
    horae.actions = {
        # Not on the user's list, whatever Horae's own levers say.
        41: action(41, "test", "on", entity="fan.kitchen"),
        # On no list of domains this integration will ever set.
        42: action(42, "remedy", "on", entity="lock.front_door"),
        # An operation that does not exist.
        43: {**action(43, "remedy", "on"), "operation": {"operation": "delete", "entity": "fan.attic"}},
        # A state other than on or off.
        44: {**action(44, "remedy", "on"),
             "operation": {"operation": "set_state", "entity": "fan.attic", "state": "high"}},
        # The operation names a different entity than the action does.
        45: {**action(45, "remedy", "on"),
             "operation": {"operation": "set_state", "entity": "fan.other", "state": "on"}},
    }  # fmt: skip
    await setup(hass, entry)
    await wait_for(lambda: len(horae.results) == 5)
    assert {r["outcome"] for r in horae.results} == {"refused"}
    assert not turn_on and not lock_turn_on
    notes = {r["id"]: r["note"] for r in horae.results}
    assert notes[41] == "fan.kitchen is not on the list of entities Horae may set"
    assert "lock.front_door is not on the list" in notes[42]
    assert notes[43] == "operation 'delete' is not supported"
    assert notes[44] == "state 'high' is not supported"
    assert all(a["status"] == "refused" for a in horae.actions.values())


async def test_a_lock_is_refused_even_if_someone_puts_it_on_the_list(hass, horae, entry):
    await acting(hass, horae, entry, {**ACTING, CONF_ACTION_ENTITIES: ["lock.front_door"]})
    lock_turn_on = async_mock_service(hass, "lock", "turn_on")
    horae.check_claims = False
    horae.actions = {42: action(42, "remedy", "on", entity="lock.front_door")}
    await setup(hass, entry)
    await wait_for(lambda: horae.results)
    assert horae.results[0]["outcome"] == "refused"
    assert horae.results[0]["note"] == "lock.front_door is not a kind of entity Horae may set"
    assert not lock_turn_on


async def test_failure_is_reported_with_a_note(hass, horae, entry):
    await acting(hass, horae, entry)
    hass.states.async_set("fan.attic", "unavailable")
    horae.actions = {31: action(31, "test", "on")}
    await setup(hass, entry)
    await wait_for(lambda: horae.results)
    assert horae.results[0] == {
        "id": 31, "outcome": "failed", "previous_state": "unavailable", "note": "fan.attic is not available",
    }  # fmt: skip


async def test_nothing_is_carried_out_unless_turned_on(hass, horae, entry):
    turn_on, _ = await acting(hass, horae, entry, {CONF_SYSTEM_EVENTS: False})
    horae.actions = {31: action(31, "test", "on")}
    await setup(hass, entry)
    await hass.async_block_till_done()
    assert entry.runtime_data.actions is None
    assert horae.actions[31]["status"] == "approved" and not turn_on
    assert hass.states.get(SWITCH) is None


async def test_a_result_survives_horae_being_unreachable(hass, horae, entry):
    turn_on, _ = await acting(hass, horae, entry)
    horae.actions = {31: action(31, "test", "on")}

    def fan_turned_on_then_horae_went_away(call):
        horae.down = True

    hass.services.async_register("fan", "turn_on", fan_turned_on_then_horae_went_away)
    await setup(hass, entry)
    runner = entry.runtime_data.actions
    await wait_for(lambda: runner.last_error is not None)
    assert not horae.results and runner.carried_out == 1

    horae.down = False
    await wait_for(lambda: horae.results)
    assert horae.results[0]["outcome"] == "succeeded"
    assert runner.carried_out == 1  # reported again, not done again


async def test_the_switch_stops_everything_and_resumes(hass, horae, entry):
    await acting(hass, horae, entry)
    await setup(hass, entry)
    assert hass.states.get(SWITCH).state == "on"

    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert horae.health["actions"]["halted"] is True
    assert hass.states.get(SWITCH).state == "off"

    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert horae.health["actions"]["halted"] is False
    assert hass.states.get(SWITCH).state == "on"

    # With actions off on the server there is nothing to allow or stop.
    horae.health["actions"]["mode"] = "off"
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(SWITCH).state == "unavailable"


async def test_action_due_on_the_stream_runs_the_loop_at_once(hass, horae, entry):
    turn_on, _ = await acting(hass, horae, entry)
    horae.stream = b'event: hello\ndata: {}\n\nevent: action.due\ndata: {"action_id": 31}\n\n'
    await setup(hass, entry)
    runner = entry.runtime_data.actions
    woken = []
    runner.async_wake = lambda: woken.append(True)
    entry.runtime_data.coordinator.on_action_due = runner.async_wake
    entry.runtime_data.coordinator.start_stream()
    await wait_for(lambda: woken)


async def test_a_wake_up_during_a_pass_is_not_lost(hass, horae, entry):
    """An action falling due while another is being carried out is picked up
    at once, not after the next poll (issue #5)."""
    await acting(hass, horae, entry)
    horae.actions = {31: action(31, "test", "on")}

    def turned_on(call):
        # While the first pass is busy, Horae announces another due action.
        if 32 not in horae.actions:
            horae.actions[32] = action(32, "restore", "off")
            entry.runtime_data.actions.async_wake()

    hass.services.async_register("fan", "turn_on", turned_on)
    hass.services.async_register("fan", "turn_off", lambda call: None)
    with patch("custom_components.horae.actions.ACTION_POLL_INTERVAL", 3600):
        await setup(hass, entry)
        await wait_for(lambda: len(horae.results) == 2, timeout=2)
    assert [r["id"] for r in horae.results] == [31, 32]


async def test_a_result_survives_a_restart_while_horae_is_unreachable(hass, horae, entry, hass_storage):
    """The device has changed, so the result must still reach Horae after a
    restart, and the action must not be carried out again (issue #6)."""
    await acting(hass, horae, entry)
    horae.actions = {31: action(31, "test", "on")}
    calls = []

    def fan_turned_on_then_horae_went_away(call):
        calls.append(call)
        horae.down = True

    hass.services.async_register("fan", "turn_on", fan_turned_on_then_horae_went_away)
    await setup(hass, entry)
    runner = entry.runtime_data.actions
    await wait_for(lambda: runner.last_error is not None)
    assert hass_storage[f"horae.{entry.entry_id}.actions"]["data"] == [[31, "succeeded", "off", None]]

    # Home Assistant restarts while Horae is still away.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    horae.down = False
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(lambda: horae.results)
    assert horae.results == [{"id": 31, "outcome": "succeeded", "previous_state": "off", "note": None}]
    assert len(calls) == 1  # reported, not done again
    await wait_for(lambda: hass_storage[f"horae.{entry.entry_id}.actions"]["data"] == [])
