"""Sensors: open anomalies, the leading hypothesis of each open rival set,
and diagnostics for forwarding and back-fill."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import HoraeCoordinator
from .entity import device_info
from .wording import established, relationship, summarize

MAX_LISTED = 20


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    runtime = entry.runtime_data
    coordinator: HoraeCoordinator = runtime.coordinator
    async_add_entities(
        [
            OpenAnomaliesSensor(coordinator, entry),
            ForwarderSensor(
                entry,
                runtime.forwarder,
                "dropped_events",
                lambda f: f.dropped,
                SensorStateClass.TOTAL_INCREASING,
            ),
            ForwarderSensor(
                entry,
                runtime.forwarder,
                "buffered_events",
                lambda f: f.buffered,
                SensorStateClass.MEASUREMENT,
            ),
            BackfillSensor(entry, runtime.backfill),
        ]
    )

    prefix = f"{entry.entry_id}_rival_set_"
    registry = er.async_get(hass)
    tracked: dict[int, RivalSetSensor] = {}

    @callback
    def sync_rival_sets() -> None:
        """One sensor per open rival set; gone when the set closes."""
        data = coordinator.data
        if not data.reachable:
            return
        new = [
            RivalSetSensor(coordinator, entry, set_id) for set_id in data.rival_sets if set_id not in tracked
        ]
        for sensor in new:
            tracked[sensor.set_id] = sensor
        if new:
            async_add_entities(new)
        open_ids = {f"{prefix}{set_id}" for set_id in data.rival_sets}
        for set_id in [i for i in tracked if i not in data.rival_sets]:
            del tracked[set_id]
        for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
            if reg_entry.unique_id.startswith(prefix) and reg_entry.unique_id not in open_ids:
                registry.async_remove(reg_entry.entity_id)

    entry.async_on_unload(coordinator.async_add_listener(sync_rival_sets))
    sync_rival_sets()


class OpenAnomaliesSensor(CoordinatorEntity[HoraeCoordinator], SensorEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "open_anomalies"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = frozenset({"anomalies"})

    def __init__(self, coordinator: HoraeCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_open_anomalies"
        self._attr_device_info = device_info(entry)

    @property
    def available(self) -> bool:
        return self.coordinator.data.reachable

    @property
    def native_value(self) -> int:
        return len(self.coordinator.data.anomalies)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        keys = (
            "id",
            "series",
            "entity",
            "direction",
            "start",
            "end",
            "peak_score",
            "peak_observed",
            "peak_expected",
        )
        return {
            "anomalies": [{k: a.get(k) for k in keys} for a in self.coordinator.data.anomalies[:MAX_LISTED]]
        }


class RivalSetSensor(CoordinatorEntity[HoraeCoordinator], SensorEntity):
    """The most probable explanation of one effect, with its rivals.

    The state is the hypothesis's title. Whether it is established, and
    whether it is merely associated with the effect, is in the attributes
    and in `summary`; see wording.py.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:scale-balance"
    _unrecorded_attributes = frozenset({"rivals", "latest_evidence", "notes", "summary"})

    def __init__(self, coordinator: HoraeCoordinator, entry: ConfigEntry, set_id: int) -> None:
        super().__init__(coordinator)
        self.set_id = set_id
        self._attr_unique_id = f"{entry.entry_id}_rival_set_{set_id}"
        self._attr_device_info = device_info(entry)
        self._attr_name = (self._set or {}).get("title") or f"Rival set {set_id}"

    @property
    def _set(self) -> dict[str, Any] | None:
        return self.coordinator.data.rival_sets.get(self.set_id)

    @property
    def available(self) -> bool:
        return self.coordinator.data.reachable and self._set is not None

    @property
    def _leading(self) -> dict[str, Any] | None:
        hypotheses = [h for h in (self._set or {}).get("hypotheses", []) if h.get("status") != "stale"]
        return hypotheses[0] if hypotheses else None

    @property
    def native_value(self) -> str | None:
        leading = self._leading
        return leading["title"][:255] if leading else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        rival_set, leading = self._set, self._leading
        if rival_set is None:
            return {}
        attributes: dict[str, Any] = {
            "rival_set_id": self.set_id,
            "anomaly_id": rival_set.get("anomaly_id"),
            "evaluated_at": rival_set.get("evaluated_at"),
        }
        if leading:
            attributes |= {
                "probability": leading.get("posterior"),
                "status": leading.get("status"),
                "established": established(leading),
                "relationship": relationship(leading),
                "basis": leading.get("basis"),
                "kind": leading.get("kind"),
                "source": leading.get("source"),
                "rationale": leading.get("rationale"),
                "summary": summarize(leading, rival_set["title"]),
            }
        attributes["rivals"] = [
            {
                "title": h.get("title"),
                "probability": h.get("posterior"),
                "status": h.get("status"),
                "relationship": relationship(h),
                "kind": h.get("kind"),
            }
            for h in rival_set.get("hypotheses", [])
            if h is not leading
        ][:MAX_LISTED]
        attributes["latest_evidence"] = rival_set.get("evidence")
        # Remarks from the proposer that could not be made into a testable
        # hypothesis. Kept apart: nothing here has been tested.
        attributes["notes"] = [
            n.get("text") if isinstance(n, dict) else str(n) for n in rival_set.get("notes", [])
        ]
        return attributes


class _PushSensor(SensorEntity):
    """A diagnostic sensor that its subject tells when to update."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, subject: Any, key: str) -> None:
        self._subject = subject
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = device_info(entry)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._subject.async_add_listener(self._changed))

    @callback
    def _changed(self) -> None:
        self.async_write_ha_state()


class ForwarderSensor(_PushSensor):
    def __init__(self, entry, forwarder, key, value, state_class) -> None:
        super().__init__(entry, forwarder, key)
        self._value = value
        self._attr_state_class = state_class

    @property
    def native_value(self) -> int:
        return self._value(self._subject)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        forwarder = self._subject
        return {
            "sent": forwarder.sent,
            "rejected": forwarder.rejected,
            "last_success": forwarder.last_success,
            "last_error": forwarder.last_error,
        }


class BackfillSensor(_PushSensor):
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 0

    def __init__(self, entry: ConfigEntry, backfill: Any) -> None:
        super().__init__(entry, backfill, "backfill_progress")

    @property
    def native_value(self) -> float | None:
        return self._subject.progress

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return dict(self._subject.job or {})
