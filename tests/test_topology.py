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
    entity_registry.async_get_or_create(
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
        "kind": "thermostat",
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
    assert attic["kind"] == "sensor" and attic["attributes"]["ip"] == "192.168.1.40"
    assert horae.entities[f"area.{hallway.id}"]["kind"] == "area"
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
    device_registry.async_update_device(device.id, area_id=study.id)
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


async def test_each_entity_is_declared_with_its_kind_from_the_contract(
    hass, horae, entry, entity_registry, device_registry
):
    """The kind is what makes a lever apply, so it follows the contract, not the id."""
    camera = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("unifiprotect", "c1")}, name="Porch camera"
    )
    entity_registry.async_get_or_create(
        "camera", "unifiprotect", "c1", device_id=camera.id, suggested_object_id="porch"
    )
    entity_registry.async_get_or_create(
        "binary_sensor",
        "unifiprotect",
        "c1-person",
        device_id=camera.id,
        suggested_object_id="porch_person_detected",
    )
    states = {
        "fan.attic": ("on", {}),
        "light.hall": ("off", {}),
        "input_boolean.guest_mode": ("off", {}),
        "switch.heater": ("off", {}),
        "cover.garage": ("closed", {}),
        "climate.main": ("heat", {}),
        "lock.front_door": ("locked", {}),
        "siren.alarm": ("off", {}),
        "camera.porch": ("idle", {}),
        "binary_sensor.porch_person_detected": ("off", {}),
        # A motion sensor named after a door is still a motion sensor.
        "binary_sensor.front_door_motion": ("off", {"device_class": "motion"}),
        "binary_sensor.back_door": ("off", {"device_class": "door"}),
        "binary_sensor.hall_presence": ("on", {"device_class": "presence"}),
        "binary_sensor.panel_tamper": ("off", {"device_class": "tamper"}),
        "binary_sensor.washer_leak": ("off", {"device_class": "moisture"}),
        "binary_sensor.update_available": ("off", {"device_class": "update"}),
        "event.doorbell": ("unknown", {"device_class": "doorbell"}),
        "device_tracker.laptop": ("home", {"source_type": "router", "mac": "aa:bb:cc:00:11:22"}),
        "device_tracker.phone_gps": ("home", {"source_type": "gps"}),
        "sensor.attic_temperature": ("9", {"device_class": "temperature"}),
        "weather.home": ("sunny", {}),
        "media_player.tv": ("off", {}),
    }
    for entity_id, (state, attributes) in states.items():
        hass.states.async_set(entity_id, state, attributes)
    domains = sorted({e.split(".")[0] for e in states})
    hass.config_entries.async_update_entry(entry, options={CONF_SYSTEM_EVENTS: False, CONF_DOMAINS: domains})
    await setup(hass, entry)
    await wait_for(lambda: set(states) <= set(horae.entities))

    kinds = {entity_id: horae.entities[entity_id]["kind"] for entity_id in states}
    assert kinds == {
        "fan.attic": "switch",
        "light.hall": "switch",
        "input_boolean.guest_mode": "switch",
        "switch.heater": "switch",
        "cover.garage": "opening",
        "climate.main": "thermostat",
        "lock.front_door": "lock",
        "siren.alarm": "siren",
        "camera.porch": "camera",
        "binary_sensor.porch_person_detected": "camera",
        "binary_sensor.front_door_motion": "motion",
        "binary_sensor.back_door": "opening",
        "binary_sensor.hall_presence": "motion",
        "binary_sensor.panel_tamper": "tamper",
        "binary_sensor.washer_leak": "leak",
        "binary_sensor.update_available": "sensor",
        "event.doorbell": "doorbell",
        "device_tracker.laptop": "host",
        "device_tracker.phone_gps": "device_tracker",
        "sensor.attic_temperature": "sensor",
        "weather.home": "sensor",
        "media_player.tv": "media_player",
    }
    assert horae.entities["device_tracker.laptop"]["attributes"]["mac"] == "aa:bb:cc:00:11:22"
