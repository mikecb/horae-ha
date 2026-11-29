import logging

from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP

from custom_components.horae.const import CONF_SYSTEM_EVENTS

from .conftest import setup, wait_for


def messages(horae):
    return [e["message"] for e in horae.events if "message" in e]


async def test_log_warnings_and_errors_are_forwarded(hass, horae, entry):
    await setup(hass, entry)
    logging.getLogger("homeassistant.components.ecobee").warning("Token %s expired", "abc")
    logging.getLogger("custom_components.thing.api").error("Boom")
    logging.getLogger("homeassistant.core").info("not interesting")
    # Our own complaints must not feed the buffer they complain about.
    logging.getLogger("custom_components.horae.forwarder").warning("Horae is down")
    try:
        raise ValueError("bad value")
    except ValueError:
        logging.getLogger("homeassistant.core").exception("Unexpected")
    await wait_for(lambda: len(messages(horae)) == 3)

    by_message = {e["message"]: e for e in horae.events}
    warning = by_message["Token abc expired"]
    assert warning["severity"] == "warning" and warning["entity"] == "integration.ecobee"
    assert "kind" not in warning and "value" not in warning  # Horae infers kind log
    assert by_message["Boom"]["entity"] == "integration.thing"
    assert by_message["Unexpected"]["attributes"]["exception"] == "ValueError: bad value"
    assert by_message["Unexpected"]["entity"] == "homeassistant"


async def test_log_flood_is_capped(hass, horae, entry):
    await setup(hass, entry)
    for i in range(200):
        logging.getLogger("homeassistant.components.noisy").error("Failure %d", i)
    await wait_for(lambda: entry.runtime_data.system_events.logs_suppressed == 140)
    await wait_for(lambda: len(messages(horae)) == 60)


async def test_config_entry_failures_and_reloads(hass, horae, entry):
    await setup(hass, entry)
    other = MockConfigEntry(domain="ecobee", title="Home")
    other.add_to_hass(hass)

    other._async_set_state(hass, ConfigEntryState.SETUP_RETRY, "cloud unreachable")
    other._async_set_state(hass, ConfigEntryState.LOADED, None)
    other._async_set_state(hass, ConfigEntryState.SETUP_ERROR, "bad credentials")
    await wait_for(lambda: len(messages(horae)) == 3)

    retry, loaded, failed = (e for e in horae.events if "message" in e)
    assert retry["message"] == (
        "Integration ecobee (Home) is not ready and will be retried: cloud unreachable"
    )
    assert retry["severity"] == "warning" and retry["entity"] == "integration.ecobee"
    assert loaded["kind"] == "change" and loaded["message"] == "Integration ecobee (Home) loaded"
    assert failed["severity"] == "error" and "bad credentials" in failed["message"]


async def test_version_changes(hass, horae, entry, hass_storage):
    hass_storage[f"horae.{entry.entry_id}.versions"] = {
        "version": 1, "key": f"horae.{entry.entry_id}.versions",
        "data": {"homeassistant": "2020.1.0", "update.zigbee_addon": "1.0"},
    }
    hass.states.async_set("update.zigbee_addon", "off",
                          {"installed_version": "1.1", "title": "Zigbee add-on"})
    await setup(hass, entry)
    await wait_for(lambda: len(messages(horae)) == 2)
    assert any(m.startswith("Home Assistant Core updated from 2020.1.0 to ") for m in messages(horae))
    assert "Zigbee add-on updated from 1.0 to 1.1" in messages(horae)

    # An update applied while running.
    hass.states.async_set("update.zigbee_addon", "off",
                          {"installed_version": "1.2", "title": "Zigbee add-on"})
    await wait_for(lambda: "Zigbee add-on updated from 1.1 to 1.2" in messages(horae))
    change = next(e for e in horae.events if e.get("message", "").endswith("to 1.2"))
    assert change["kind"] == "change" and change["entity"] == "update.zigbee_addon"
    assert change["attributes"] == {"from_version": "1.1", "to_version": "1.2"}


async def test_stop_is_reported_before_shutdown(hass, horae, entry):
    await setup(hass, entry)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert messages(horae) == ["Home Assistant stopping"]
    assert horae.events[0]["kind"] == "change"


async def test_system_events_can_be_turned_off(hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options={CONF_SYSTEM_EVENTS: False})
    await setup(hass, entry)
    logging.getLogger("homeassistant.components.ecobee").error("Boom")
    hass.states.async_set("sensor.power", "1")
    await wait_for(lambda: horae.events)
    assert not messages(horae)
