"""Sends the selected entities and how they relate to POST /v1/entities and
/v1/relations, and again whenever the registries change."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback, split_entity_id
from homeassistant.helpers import (
    area_registry as ar,
)
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers.storage import Store

from .api import HoraeClient, HoraeError
from .const import BACKOFF_MAX, SOURCE, TOPOLOGY_CHUNK, TOPOLOGY_DEBOUNCE
from .selection import Selection

_LOGGER = logging.getLogger(__name__)

# Brick terms where one fits; otherwise the Home Assistant domain.
KIND_BY_DOMAIN = {"climate": "Thermostat", "weather": "Weather_Station"}
KIND_BY_DEVICE_CLASS = {
    ("sensor", "temperature"): "Temperature_Sensor",
    ("sensor", "humidity"): "Humidity_Sensor",
    ("sensor", "power"): "Electric_Power_Sensor",
    ("sensor", "energy"): "Energy_Sensor",
    ("sensor", "carbon_dioxide"): "CO2_Sensor",
    ("sensor", "pressure"): "Pressure_Sensor",
    ("sensor", "illuminance"): "Illuminance_Sensor",
    ("binary_sensor", "motion"): "Motion_Sensor",
    ("binary_sensor", "occupancy"): "Occupancy_Sensor",
    ("binary_sensor", "door"): "Contact_Sensor",
    ("binary_sensor", "window"): "Contact_Sensor",
    ("binary_sensor", "garage_door"): "Contact_Sensor",
    ("binary_sensor", "opening"): "Contact_Sensor",
}

Triple = tuple[str, str, str]


def _clean(attributes: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in attributes.items() if v not in (None, "")}


def _network(device: dr.DeviceEntry | None, state_attributes: Any = None) -> dict[str, Any]:
    """MAC and IP address, which let Horae join a device to a network client."""
    found: dict[str, Any] = {}
    if device:
        for kind, value in device.connections:
            if kind == dr.CONNECTION_NETWORK_MAC:
                found["mac"] = value
                break
    if state_attributes:
        if "mac" not in found and isinstance(mac := state_attributes.get("mac"), str):
            found["mac"] = dr.format_mac(mac)
        for key in ("ip", "ip_address"):
            if isinstance(ip := state_attributes.get(key), str):
                found["ip"] = ip
                break
    return found


@callback
def build_topology(
    hass: HomeAssistant, selection: Selection
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Entities and relations for everything selected, plus the devices, areas
    and integrations they refer to."""
    ent_reg, dev_reg, area_reg = er.async_get(hass), dr.async_get(hass), ar.async_get(hass)
    entities: dict[str, dict[str, Any]] = {}
    relations: dict[Triple, dict[str, Any]] = {}

    def relate(subject: str, predicate: str, object_: str) -> None:
        relations[(subject, predicate, object_)] = {
            "subject": subject,
            "predicate": predicate,
            "object": object_,
            "source": SOURCE,
        }

    def add_area(area_id: str) -> str | None:
        if (area := area_reg.async_get_area(area_id)) is None:
            return None
        key = f"area.{area_id}"
        entities[key] = {"id": key, "kind": "Room", "name": area.name, "source": SOURCE, "attributes": {}}
        return area.name

    def add_integration(domain: str) -> None:
        key = f"integration.{domain}"
        entities[key] = {"id": key, "kind": "Integration", "name": domain, "source": SOURCE, "attributes": {}}

    def add_device(device: dr.DeviceEntry) -> str:
        key = f"device.{device.id}"
        if key in entities:
            return key
        area_name = add_area(device.area_id) if device.area_id else None
        entities[key] = {
            "id": key,
            "kind": "Equipment",
            "name": device.name_by_user or device.name,
            "source": SOURCE,
            "attributes": _clean(
                {
                    "area": area_name,
                    "manufacturer": device.manufacturer,
                    "model": device.model,
                    "sw_version": device.sw_version,
                    "hw_version": device.hw_version,
                    **_network(device),
                }
            ),
        }
        if area_name:
            relate(key, "located_in", f"area.{device.area_id}")
        if device.via_device_id and (via := dev_reg.async_get(device.via_device_id)):
            relate(key, "connects_to", add_device(via))
        return key

    for entity_id in selection.entity_ids():
        entry = ent_reg.async_get(entity_id)
        state = hass.states.get(entity_id)
        domain = split_entity_id(entity_id)[0]
        device = dev_reg.async_get(entry.device_id) if entry and entry.device_id else None
        device_class = ((entry.device_class or entry.original_device_class) if entry else None) or (
            state.attributes.get("device_class") if state else None
        )
        area_id = (entry.area_id if entry else None) or (device.area_id if device else None)
        area_name = add_area(area_id) if area_id else None
        name = (state.name if state else None) or (entry.name or entry.original_name if entry else None)
        entities[entity_id] = {
            "id": entity_id,
            "kind": KIND_BY_DEVICE_CLASS.get((domain, device_class)) or KIND_BY_DOMAIN.get(domain, domain),
            "name": name,
            "source": SOURCE,
            "attributes": _clean(
                {
                    "area": area_name,
                    "integration": entry.platform if entry else None,
                    "device": device.name_by_user or device.name if device else None,
                    "device_class": device_class,
                    "unit": state.attributes.get("unit_of_measurement") if state else None,
                    **_network(device, state.attributes if state else None),
                }
            ),
        }
        if area_name:
            relate(entity_id, "located_in", f"area.{area_id}")
        if device:
            relate(entity_id, "part_of", add_device(device))
        if entry:
            add_integration(entry.platform)
            relate(entity_id, "provided_by", f"integration.{entry.platform}")
    return list(entities.values()), list(relations.values())


class TopologySync:
    """Keeps Horae's copy of the topology current."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: HoraeClient, selection: Selection
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._client = client
        self._selection = selection
        # Relations sent before, so one that no longer holds can be withdrawn.
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"horae.{entry.entry_id}.topology")
        self._dirty = asyncio.Event()
        self._unsubs: list[Callable[[], None]] = []
        self.entities = 0
        self.relations = 0
        self.last_error: str | None = None

    @callback
    def async_start(self) -> None:
        for event_type in (
            er.EVENT_ENTITY_REGISTRY_UPDATED,
            dr.EVENT_DEVICE_REGISTRY_UPDATED,
            ar.EVENT_AREA_REGISTRY_UPDATED,
        ):
            self._unsubs.append(self._hass.bus.async_listen(event_type, self._changed))
        self._dirty.set()
        self._entry.async_create_background_task(self._hass, self._run(), "horae topology")

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    @callback
    def _changed(self, _event: Any) -> None:
        self._selection.invalidate()
        self._dirty.set()

    async def _run(self) -> None:
        delay = 0.0
        while True:
            await self._dirty.wait()
            # Registry changes come in bursts; wait for them to settle.
            await asyncio.sleep(delay or TOPOLOGY_DEBOUNCE)
            self._dirty.clear()
            try:
                await self.async_sync()
                self.last_error = None
                delay = 0.0
            except HoraeError as exc:
                self.last_error = str(exc)
                _LOGGER.debug("Topology not sent to Horae: %s", exc)
                self._dirty.set()
                delay = min(max(delay, TOPOLOGY_DEBOUNCE) * 2, BACKOFF_MAX)

    async def async_sync(self) -> None:
        entities, relations = build_topology(self._hass, self._selection)
        for i in range(0, len(entities), TOPOLOGY_CHUNK):
            await self._client.post_entities(entities[i : i + TOPOLOGY_CHUNK])
        for i in range(0, len(relations), TOPOLOGY_CHUNK):
            await self._client.post_relations(relations[i : i + TOPOLOGY_CHUNK])

        current = {(r["subject"], r["predicate"], r["object"]) for r in relations}
        stored = await self._store.async_load() or {}
        previous = {tuple(t) for t in stored.get("relations", [])}
        for subject, predicate, object_ in previous - current:
            await self._client.delete_relation(subject, predicate, object_)
        if previous != current:
            await self._store.async_save({"relations": sorted(current)})
        self.entities, self.relations = len(entities), len(relations)
