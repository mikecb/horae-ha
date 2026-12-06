"""Sensors: open anomalies, the leading hypothesis of each open rival set,
and diagnostics for forwarding and back-fill."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import HoraeCoordinator
from .entity import device_info
from .wording import describe_effects, established, number, relationship, summarize

MAX_LISTED = 20


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    runtime = entry.runtime_data
    coordinator: HoraeCoordinator = runtime.coordinator
    async_add_entities(
        [
            OpenAnomaliesSensor(coordinator, entry),
            OpenRecommendationsSensor(coordinator, entry),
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

    registry = er.async_get(hass)

    def follow(kind: str, current: Callable[[], dict[int, Any]], make: Callable[[int], SensorEntity]) -> None:
        """Keep one sensor per record Horae currently has of a kind, and remove
        a sensor when its record goes."""
        prefix = f"{entry.entry_id}_{kind}_"
        tracked: set[int] = set()

        @callback
        def sync() -> None:
            if not coordinator.data.reachable:
                return
            records = current()
            new = [make(record_id) for record_id in records if record_id not in tracked]
            tracked.update(records)
            tracked.intersection_update(records)
            if new:
                async_add_entities(new)
            wanted = {f"{prefix}{record_id}" for record_id in records}
            for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if reg_entry.unique_id.startswith(prefix) and reg_entry.unique_id not in wanted:
                    registry.async_remove(reg_entry.entity_id)

        entry.async_on_unload(coordinator.async_add_listener(sync))
        sync()

    follow(
        "rival_set",
        lambda: coordinator.data.rival_sets,
        lambda set_id: RivalSetSensor(coordinator, entry, set_id),
    )
    follow(
        "objective",
        lambda: coordinator.data.objectives,
        lambda objective_id: ObjectiveSensor(coordinator, entry, objective_id),
    )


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
            "importance",
            "series",
            "entity",
            "direction",
            "start",
            "end",
            "peak_score",
            "peak_observed",
            "peak_expected",
        )
        anomalies = self.coordinator.data.anomalies
        return {
            # Horae's triage: urgent touches an objective in trouble, relevant
            # one that is fine, informational none.
            **{
                level: sum(1 for a in anomalies if a.get("importance", "informational") == level)
                for level in ("urgent", "relevant", "informational")
            },
            "anomalies": [
                {k: a.get(k, "informational" if k == "importance" else None) for k in keys}
                for a in anomalies[:MAX_LISTED]
            ],
        }


class OpenRecommendationsSensor(CoordinatorEntity[HoraeCoordinator], SensorEntity):
    """How many recommendations are waiting for a decision. The decisions
    themselves are made under Settings, Repairs."""

    _attr_has_entity_name = True
    _attr_translation_key = "open_recommendations"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = frozenset({"recommendations"})

    def __init__(self, coordinator: HoraeCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_open_recommendations"
        self._attr_device_info = device_info(entry)

    @property
    def available(self) -> bool:
        return self.coordinator.data.reachable

    @property
    def _open(self) -> list[dict[str, Any]]:
        return [r for r in self.coordinator.data.recommendations.values() if r["status"] == "open"]

    @property
    def native_value(self) -> int:
        return len(self._open)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        recommendations = self.coordinator.data.recommendations.values()
        return {"recommendations": [_listed(r) for r in list(recommendations)[:MAX_LISTED]]}


def _listed(rec: dict[str, Any]) -> dict[str, Any]:
    listed = {
        "id": rec["id"],
        "kind": rec.get("kind"),
        "status": rec["status"],
        "title": rec.get("title"),
        "executable": rec.get("executable", False),
        "effects": describe_effects(rec.get("effects")),
    }
    if decider := rec.get("decider"):
        # The model's view; it orders nothing unless ranking is true.
        listed["decider"] = {
            k: decider.get(k) for k in ("model", "probability", "wait", "its_choice", "ranking")
        }
    if rec.get("kind") == "schedule":
        # Enough to chart the plan: what is predicted with it, against
        # leaving things alone, one value per step from its start.
        plan = rec.get("plan") or {}
        listed["schedule"] = {
            k: plan.get(k) for k in ("start", "step_seconds", "steps", "predicted", "if_left")
        }
    return listed


class ObjectiveSensor(CoordinatorEntity[HoraeCoordinator], SensorEntity):
    """How one objective stands: ok, at_risk, breached or unknown."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["ok", "at_risk", "breached", "unknown"]
    _attr_translation_key = "objective"

    def __init__(self, coordinator: HoraeCoordinator, entry: ConfigEntry, objective_id: int) -> None:
        super().__init__(coordinator)
        self.objective_id = objective_id
        self._attr_unique_id = f"{entry.entry_id}_objective_{objective_id}"
        self._attr_device_info = device_info(entry)
        name = (self._objective or {}).get("name") or str(objective_id)
        self._attr_translation_placeholders = {"name": name}

    @property
    def _objective(self) -> dict[str, Any] | None:
        return self.coordinator.data.objectives.get(self.objective_id)

    @property
    def available(self) -> bool:
        return self.coordinator.data.reachable and self._objective is not None

    @property
    def native_value(self) -> str | None:
        status = ((self._objective or {}).get("status") or {}).get("status", "unknown")
        return status if status in self._attr_options else "unknown"

    @property
    def icon(self) -> str:
        return {
            "ok": "mdi:check-circle-outline",
            "at_risk": "mdi:alert-outline",
            "breached": "mdi:alert-octagon",
        }.get(self.native_value or "", "mdi:help-circle-outline")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        objective = self._objective
        if objective is None:
            return {}
        status = {k: v for k, v in (objective.get("status") or {}).items() if k != "status"}
        attributes: dict[str, Any] = {
            "objective_id": self.objective_id,
            "kind": objective.get("kind"),
            "importance": objective.get("importance"),
            "series": objective.get("series"),
            "unit": objective.get("unit"),
            **status,
        }
        # The headline number for each kind, in the objective's own units.
        if objective.get("kind") == "slo" and (share := status.get("remaining_share")) is not None:
            attributes["error_budget_left"] = f"{max(share, 0):.0%}"
        if objective.get("kind") == "budget" and isinstance(status.get("spent"), int | float):
            unit = f" {objective['unit']}" if objective.get("unit") else ""
            cap = status.get("cap")
            of_cap = f" of {number(cap, 4)}" if isinstance(cap, int | float) else ""
            attributes["spent_of_cap"] = f"{number(status['spent'], 4)}{of_cap}{unit}"
        return attributes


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
