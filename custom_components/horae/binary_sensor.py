"""Whether Horae is reachable."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import HoraeCoordinator
from .entity import device_info


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([ReachableSensor(entry.runtime_data.coordinator, entry)])


class ReachableSensor(CoordinatorEntity[HoraeCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "reachable"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: HoraeCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_reachable"
        self._attr_device_info = device_info(entry)

    @property
    def available(self) -> bool:
        return True  # being unreachable is what this sensor reports

    @property
    def is_on(self) -> bool:
        return self.coordinator.data.reachable

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        health = data.health
        detection = health.get("detection") or {}
        attributes: dict[str, Any] = {
            "version": health.get("version"),
            "llm": health.get("llm"),
            "forecast_server": detection.get("forecast_server"),
            "detection": {k: v for k, v in detection.items() if k != "forecast_server"},
            "seconds_since_last_event": (health.get("events") or {}).get("seconds_since_last"),
            "objectives": health.get("objectives"),
            "actions": health.get("actions"),
            "stream_connected": self.coordinator.stream_connected,
            "site": health.get("site"),
            "roles": sorted(data.roles) if data.roles is not None else None,
            "connectors": health.get("connectors"),
        }
        if data.error:
            attributes["error"] = data.error
        return attributes
