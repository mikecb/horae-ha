import copy

import pytest
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.horae.const import CONF_SYSTEM_EVENTS, DOMAIN
from custom_components.horae.wording import summarize

from .conftest import ANOMALY, RIVAL_SET, hypothesis, setup

REACHABLE = "binary_sensor.horae_horae_test_8750_reachable"
ANOMALIES = "sensor.horae_horae_test_8750_open_anomalies"
RIVALS = "sensor.horae_horae_test_8750_living_room_colder_than_forecast"


async def refresh(hass, entry):
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()


async def test_reachability_and_backend_status(hass, horae, entry):
    await setup(hass, entry)
    state = hass.states.get(REACHABLE)
    assert state.state == "on"
    assert state.attributes["version"] == "0.1.0"
    assert state.attributes["llm"] == {"backend": "ollama"}
    assert state.attributes["forecast_server"] == {"configured": False}

    horae.down = True
    await refresh(hass, entry)
    state = hass.states.get(REACHABLE)
    assert state.state == "off" and "error" in state.attributes
    assert hass.states.get(ANOMALIES).state == "unavailable"

    horae.down = False
    await refresh(hass, entry)
    assert hass.states.get(REACHABLE).state == "on"


async def test_sets_up_and_buffers_while_horae_is_down(hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options={CONF_SYSTEM_EVENTS: False})
    horae.down = True
    await setup(hass, entry)
    assert hass.states.get(REACHABLE).state == "off"
    hass.states.async_set("sensor.power", "1")
    await hass.async_block_till_done()
    assert entry.runtime_data.forwarder.buffered == 1


async def test_anomalies_sensor_and_events(hass, horae, entry):
    horae.anomalies = [ANOMALY]
    events = async_capture_events(hass, "horae_anomaly")
    await setup(hass, entry)
    state = hass.states.get(ANOMALIES)
    assert state.state == "1"
    assert state.attributes["anomalies"][0]["series"] == ANOMALY["series"]
    assert not events  # already open at startup: not news

    second = {**ANOMALY, "id": 8}
    horae.anomalies = [ANOMALY, second]
    await refresh(hass, entry)
    assert [(e.data["action"], e.data["id"]) for e in events] == [("opened", 8)]

    horae.anomalies = [second]
    await refresh(hass, entry)
    assert (events[-1].data["action"], events[-1].data["id"]) == ("closed", 7)
    assert hass.states.get(ANOMALIES).state == "1"


async def test_leading_hypothesis_sensor(hass, horae, entry):
    horae.rival_sets = [RIVAL_SET]
    await setup(hass, entry)
    state = hass.states.get(RIVALS)
    assert state.state == "Patio door open"
    a = state.attributes
    assert a["probability"] == 0.62 and a["status"] == "testing"
    # Observational and not yet supported: associated with, and not established.
    assert a["relationship"] == "associated with" and a["established"] is False
    assert a["summary"] == (
        'Not established: "Patio door open" may be associated with '
        '"Living room colder than forecast" (probability 62%).'
    )
    assert "cause" not in a["summary"].lower()
    assert [r["title"] for r in a["rivals"]] == ["Coincidence", "A cause nobody has proposed"]
    assert a["latest_evidence"]["mode"] == "observational"
    assert a["notes"] == ["The patio door sensor has been flaky."]


async def test_hypothesis_sensor_follows_the_set_and_goes_when_it_closes(hass, horae, entry, entity_registry):
    horae.rival_sets = [RIVAL_SET]
    await setup(hass, entry)

    changed = copy.deepcopy(RIVAL_SET)
    changed["hypotheses"] = [
        hypothesis(12, "Coincidence", 0.7, kind="null"),
        hypothesis(11, "Patio door open", 0.3),
    ]
    horae.rival_sets = [changed]
    await refresh(hass, entry)
    state = hass.states.get(RIVALS)
    assert state.state == "Coincidence" and state.attributes["relationship"] is None

    horae.rival_sets = []
    await refresh(hass, entry)
    assert hass.states.get(RIVALS) is None
    assert entity_registry.async_get(RIVALS) is None


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"status": "supported"}, 'Supported: "X" is associated with "E" (probability 90%).'),
        ({"status": "supported", "basis": "interventional"}, 'Supported: "X" causes "E" (probability 90%).'),
        ({"basis": "interventional"}, 'Not established: "X" may cause "E" (probability 90%).'),
        (
            {"status": "registered", "basis": None, "posterior": None},
            'Not yet tested: "X" is proposed as an explanation of "E".',
        ),
        ({"kind": "null", "status": "supported"}, 'Supported: "E" may be coincidence (probability 90%).'),
    ],
)
def test_wording_claims_no_more_than_the_evidence(fields, expected):
    assert summarize({**hypothesis(1, "X", 0.9), **fields}, "E") == expected


async def test_investigate_service(hass, horae, entry):
    await setup(hass, entry)
    response = await hass.services.async_call(
        DOMAIN, "investigate", {"anomaly_id": 7}, blocking=True, return_response=True
    )
    assert response == {"rival_set_id": 3, "llm": "pending"}
    assert horae.investigated == [7]
    with pytest.raises(HomeAssistantError):  # Horae answers 404 for an unknown anomaly
        await hass.services.async_call(DOMAIN, "investigate", {"anomaly_id": 99}, blocking=True)


async def test_diagnostics_redact_the_token(hass, horae, entry):
    from custom_components.horae.diagnostics import async_get_config_entry_diagnostics

    await setup(hass, entry)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["entry"]["token"] == "**REDACTED**"
    assert "s3cret" not in str(diagnostics)
    assert diagnostics["horae"]["reachable"] is True
    assert diagnostics["forwarder"]["dropped"] == 0
