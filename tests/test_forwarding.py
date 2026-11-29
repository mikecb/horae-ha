from datetime import UTC

from custom_components.horae.const import (
    CONF_BUFFER_SIZE,
    CONF_DOMAINS,
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    CONF_SYSTEM_EVENTS,
)

from .conftest import setup, wait_for

NO_SYSTEM = {CONF_SYSTEM_EVENTS: False}


async def test_state_changes_reach_horae(hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options=NO_SYSTEM)
    await setup(hass, entry)

    hass.states.async_set(
        "sensor.living_room_temperature",
        "21.4",
        {"unit_of_measurement": "°C", "device_class": "temperature", "friendly_name": "x"},
    )
    hass.states.async_set(
        "climate.main",
        "heat",
        {
            "hvac_action": "heating",
            "temperature": 21.0,
            "current_temperature": 20.4,
            "fan_mode": "auto",
            "current_humidity": 40,
            "supported_features": 1,
        },
    )
    hass.states.async_set("light.hall", "on")  # light is not a selected domain
    await wait_for(lambda: len(horae.events) == 2)

    reading = horae.events_for("sensor.living_room_temperature")[0]
    state = hass.states.get("sensor.living_room_temperature")
    assert reading == {
        "time": state.last_updated.astimezone(UTC).isoformat(),
        "source": "home_assistant",
        "entity": "sensor.living_room_temperature",
        "value": 21.4,
        "unit": "°C",
        "attributes": {"device_class": "temperature"},
    }
    climate = horae.events_for("climate.main")[0]
    assert climate["state"] == "heat" and "value" not in climate
    assert climate["attributes"] == {
        "current_temperature": 20.4,
        "temperature": 21.0,
        "hvac_action": "heating",
        "fan_mode": "auto",
        "current_humidity": 40,
    }
    assert not horae.events_for("light.hall")


async def test_gaps_and_setpoints_are_events_but_noise_is_not(hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options=NO_SYSTEM)
    await setup(hass, entry)
    entity = "sensor.living_room_temperature"

    hass.states.async_set(entity, "21.4", {"device_class": "temperature"})
    # Nothing Horae is sent has changed, so this is not forwarded.
    hass.states.async_set(entity, "21.4", {"device_class": "temperature", "friendly_name": "x"})
    hass.states.async_set(entity, "unavailable")
    hass.states.async_set(entity, "unknown")
    hass.states.async_set("climate.main", "heat", {"temperature": 21.0})
    hass.states.async_set("climate.main", "heat", {"temperature": 19.0})  # attribute only
    await wait_for(lambda: len(horae.events) == 5)

    sent = horae.events_for(entity)
    assert [e.get("value", e.get("state")) for e in sent] == [21.4, "unavailable", "unknown"]
    assert [e["attributes"]["temperature"] for e in horae.events_for("climate.main")] == [21.0, 19.0]


async def test_selection_by_entity_area_label_and_exclusion(
    hass, horae, entry, entity_registry, device_registry, area_registry, label_registry
):
    area = area_registry.async_create("Hallway")
    label = label_registry.async_create("Horae")
    device = device_registry.async_get_or_create(config_entry_id=entry.entry_id, identifiers={("test", "d1")})
    device_registry.async_update_device(device.id, area_id=area.id)
    by_area = entity_registry.async_get_or_create("switch", "test", "a", device_id=device.id)
    by_label = entity_registry.async_get_or_create("switch", "test", "b")
    entity_registry.async_update_entity(by_label.entity_id, labels={label.label_id})
    hass.config_entries.async_update_entry(
        entry,
        options={
            **NO_SYSTEM,
            CONF_DOMAINS: ["sensor"],
            "areas": [area.id],
            "labels": [label.label_id],
            CONF_ENTITIES: ["light.chosen"],
            CONF_EXCLUDE_ENTITIES: ["sensor.noisy"],
        },
    )
    await setup(hass, entry)

    for entity_id in (
        by_area.entity_id,
        by_label.entity_id,
        "light.chosen",
        "sensor.noisy",
        "switch.other",
        "sensor.kept",
    ):
        hass.states.async_set(entity_id, "on")
    await wait_for(lambda: len(horae.events) == 4)
    assert {e["entity"] for e in horae.events} == {
        by_area.entity_id,
        by_label.entity_id,
        "light.chosen",
        "sensor.kept",
    }
    # Horae's own entities are never sent back to it.
    assert not any(e["entity"].startswith("sensor.horae") for e in horae.events)


async def test_outage_is_buffered_and_delivered_in_order(hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options=NO_SYSTEM)
    await setup(hass, entry)
    forwarder = entry.runtime_data.forwarder

    horae.down = True
    for i in range(50):
        hass.states.async_set("sensor.power", str(i))
    await wait_for(lambda: forwarder.last_error is not None)
    assert forwarder.buffered == 50 and not horae.events
    assert hass.states.get("sensor.horae_horae_test_8750_buffered_events").state == "50"

    horae.down = False
    await wait_for(lambda: forwarder.buffered == 0)
    assert [e["value"] for e in horae.events] == [float(i) for i in range(50)]
    assert forwarder.dropped == 0 and forwarder.last_error is None


async def test_server_errors_are_retried_not_dropped(hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options=NO_SYSTEM)
    await setup(hass, entry)
    forwarder = entry.runtime_data.forwarder
    horae.status = 503
    hass.states.async_set("sensor.power", "1")
    await wait_for(lambda: forwarder.last_error is not None)
    assert forwarder.buffered == 1
    horae.status = None
    await wait_for(lambda: len(horae.events) == 1)


async def test_full_buffer_drops_oldest_and_reports_it(hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options={**NO_SYSTEM, CONF_BUFFER_SIZE: 10})
    await setup(hass, entry)
    forwarder = entry.runtime_data.forwarder

    horae.down = True
    for i in range(25):
        hass.states.async_set("sensor.power", str(i))
    await wait_for(lambda: forwarder.last_error is not None)
    assert (forwarder.buffered, forwarder.dropped) == (10, 15)

    horae.down = False
    await wait_for(lambda: forwarder.buffered == 0)
    assert [e["value"] for e in horae.events] == [float(i) for i in range(15, 25)]
    await hass.async_block_till_done()
    assert hass.states.get("sensor.horae_horae_test_8750_dropped_events").state == "15"


async def test_one_invalid_event_does_not_cost_the_batch(hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options=NO_SYSTEM)
    await setup(hass, entry)
    forwarder = entry.runtime_data.forwarder
    horae.reject = lambda event: event.get("value") == 13.0

    horae.down = True
    for i in range(20):
        hass.states.async_set("sensor.power", str(i))
    await wait_for(lambda: forwarder.last_error is not None)
    horae.down = False
    await wait_for(lambda: forwarder.buffered == 0)
    assert len(horae.events) == 19 and forwarder.rejected == 1


async def test_buffer_is_flushed_on_unload(hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options=NO_SYSTEM)
    await setup(hass, entry)
    hass.states.async_set("sensor.power", "1")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert len(horae.events) == 1
    hass.states.async_set("sensor.power", "2")  # no longer listening
    await hass.async_block_till_done()
    assert len(horae.events) == 1
