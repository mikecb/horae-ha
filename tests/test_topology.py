from homeassistant.helpers import device_registry as dr

from custom_components.horae.const import CONF_DOMAINS, CONF_SYSTEM_EVENTS

from .conftest import setup, wait_for


async def test_entities_and_relations_are_sent_and_kept_current(
    hass, horae, entry, entity_registry, device_registry, area_registry
):
    hallway = area_registry.async_create("Hallway")
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("ecobee", "t1")},
        connections={(dr.CONNECTION_NETWORK_MAC, "AA:BB:CC:DD:EE:FF")},
        name="Main thermostat",
        manufacturer="ecobee",
    )
    device_registry.async_update_device(device.id, area_id=hallway.id)
    climate = entity_registry.async_get_or_create(
        "climate",
        "ecobee",
        "t1",
        device_id=device.id,
        suggested_object_id="main",
        original_name="Main thermostat",
    )
    hass.states.async_set("climate.main", "heat", {"friendly_name": "Main thermostat"})
    hass.states.async_set(
        "sensor.attic_temperature", "9", {"device_class": "temperature", "ip": "192.168.1.40"}
    )
    hass.states.async_set("light.hall", "on")
    hass.config_entries.async_update_entry(
        entry, options={CONF_SYSTEM_EVENTS: False, CONF_DOMAINS: ["climate", "sensor"]}
    )
    await setup(hass, entry)
    await wait_for(lambda: "climate.main" in horae.entities)
    await wait_for(lambda: horae.relations)

    assert horae.entities["climate.main"] == {
        "id": "climate.main",
        "kind": "Thermostat",
        "name": "Main thermostat",
        "source": "home_assistant",
        "attributes": {
            "area": "Hallway",
            "integration": "ecobee",
            "device": "Main thermostat",
            "mac": "aa:bb:cc:dd:ee:ff",
        },
    }
    attic = horae.entities["sensor.attic_temperature"]
    assert attic["kind"] == "Temperature_Sensor" and attic["attributes"]["ip"] == "192.168.1.40"
    assert horae.entities[f"area.{hallway.id}"]["kind"] == "Room"
    assert horae.entities[f"device.{device.id}"]["attributes"]["mac"] == "aa:bb:cc:dd:ee:ff"
    assert "light.hall" not in horae.entities
    assert not any(e.startswith(("sensor.horae", "binary_sensor.horae")) for e in horae.entities)
    assert {
        ("climate.main", "located_in", f"area.{hallway.id}"),
        ("climate.main", "part_of", f"device.{device.id}"),
        ("climate.main", "provided_by", "integration.ecobee"),
        (f"device.{device.id}", "located_in", f"area.{hallway.id}"),
    } <= horae.relations

    # Moving the thermostat replaces the relation that no longer holds.
    study = area_registry.async_create("Study")
    entity_registry.async_update_entity(climate.entity_id, area_id=study.id)
    await wait_for(lambda: ("climate.main", "located_in", f"area.{study.id}") in horae.relations)
    await wait_for(lambda: ("climate.main", "located_in", f"area.{hallway.id}") not in horae.relations)
    assert horae.entities["climate.main"]["attributes"]["area"] == "Study"


async def test_topology_is_sent_once_horae_comes_back(hass, horae, entry):
    hass.states.async_set("climate.main", "heat")
    horae.down = True
    await setup(hass, entry)
    await wait_for(lambda: entry.runtime_data.topology.last_error is not None)
    horae.down = False
    await wait_for(lambda: "climate.main" in horae.entities)
