from homeassistant.helpers import entity_registry as er

from custom_components.horae.const import CONF_SYSTEM_EVENTS

from .conftest import setup, wait_for


async def rename(hass, old: str, new: str) -> None:
    er.async_get(hass).async_update_entity(old, new_entity_id=new)
    await hass.async_block_till_done()


async def test_a_renamed_entity_keeps_its_history(hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options={CONF_SYSTEM_EVENTS: False})
    registry = er.async_get(hass)
    sensor = registry.async_get_or_create("sensor", "test", "boiler", suggested_object_id="boiler")
    light = registry.async_get_or_create("light", "test", "hall", suggested_object_id="hall")
    await setup(hass, entry)

    await rename(hass, sensor.entity_id, "sensor.heater")
    await wait_for(lambda: horae.aliases == {"sensor.boiler": "sensor.heater"})
    # A light is not forwarded by default, so Horae has no history of it to move.
    await rename(hass, light.entity_id, "light.landing")
    await hass.async_block_till_done()
    assert "light.hall" not in horae.aliases
    assert entry.runtime_data.renames.sent == 1


async def test_renames_wait_out_an_outage_in_order(hass, horae, entry, hass_storage):
    hass.config_entries.async_update_entry(entry, options={CONF_SYSTEM_EVENTS: False})
    sensor = er.async_get(hass).async_get_or_create("sensor", "test", "boiler", suggested_object_id="boiler")
    await setup(hass, entry)
    horae.down = True
    await rename(hass, sensor.entity_id, "sensor.heater")
    await rename(hass, "sensor.heater", "sensor.radiator")
    renames = entry.runtime_data.renames
    await wait_for(lambda: renames.last_error is not None)
    assert [r["new"] for r in renames.pending] == ["sensor.heater", "sensor.radiator"]

    horae.down = False
    await wait_for(lambda: not renames.pending)
    assert horae.aliases == {"sensor.boiler": "sensor.radiator", "sensor.heater": "sensor.radiator"}


async def test_renames_are_kept_across_a_restart(hass, horae, entry, hass_storage):
    hass_storage[f"horae.{entry.entry_id}.aliases"] = {
        "version": 1,
        "key": f"horae.{entry.entry_id}.aliases",
        "data": {"pending": [{"old": "sensor.a", "new": "sensor.b"}]},
    }
    hass.config_entries.async_update_entry(entry, options={CONF_SYSTEM_EVENTS: False})
    await setup(hass, entry)
    await wait_for(lambda: horae.aliases == {"sensor.a": "sensor.b"})


async def test_a_refused_rename_is_dropped_and_an_older_horae_waited_for(hass, horae, entry):
    hass.config_entries.async_update_entry(entry, options={CONF_SYSTEM_EVENTS: False})
    sensor = er.async_get(hass).async_get_or_create("sensor", "test", "boiler", suggested_object_id="boiler")
    await setup(hass, entry)
    renames = entry.runtime_data.renames
    horae.aliases = {"sensor.boiler": "sensor.elsewhere"}  # already renamed in Horae
    await rename(hass, sensor.entity_id, "sensor.heater")
    await wait_for(lambda: not renames.pending)
    assert "cannot be renamed" in renames.last_error

    horae.old = True
    await rename(hass, "sensor.heater", "sensor.radiator")
    await wait_for(lambda: renames.last_error == "this Horae cannot take renames yet")
    assert renames.pending
    horae.old = False
    await wait_for(lambda: not renames.pending)
    assert horae.aliases["sensor.heater"] == "sensor.radiator"
