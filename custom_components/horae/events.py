"""Turning Home Assistant states into Horae events."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Any

from homeassistant.core import State, split_entity_id

from .const import SOURCE

# Attributes that carry meaning, per domain. The state itself is always sent.
COMMON_ATTRIBUTES = ("device_class", "state_class")
DOMAIN_ATTRIBUTES: dict[str, tuple[str, ...]] = {
    "climate": (
        "current_temperature",
        "temperature",
        "target_temp_high",
        "target_temp_low",
        "hvac_action",
        "fan_mode",
        "preset_mode",
        "current_humidity",
        "humidity",
    ),
    "humidifier": ("current_humidity", "humidity", "mode", "action"),
    "water_heater": ("current_temperature", "temperature", "operation_mode"),
    "fan": ("percentage", "preset_mode"),
    "cover": ("current_position",),
    "light": ("brightness",),
    "weather": ("temperature", "humidity", "pressure", "wind_speed", "wind_bearing"),
    "update": ("installed_version", "latest_version"),
    "device_tracker": ("source_type",),
    "media_player": ("source",),
}


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat()


def meaningful_attributes(domain: str, attributes: Any) -> dict[str, Any]:
    wanted = COMMON_ATTRIBUTES + DOMAIN_ATTRIBUTES.get(domain, ())
    return {k: attributes[k] for k in wanted if attributes.get(k) is not None}


def state_to_event(state: State) -> dict[str, Any]:
    """One event for a state. Numeric states are readings; everything else,
    including unavailable and unknown, is a discrete state."""
    event: dict[str, Any] = {
        "time": iso(state.last_updated),
        "source": SOURCE,
        "entity": state.entity_id,
    }
    # Not state.domain: states read back from the recorder do not have it.
    domain = split_entity_id(state.entity_id)[0]
    value: float | None = None
    # Only sensors and helpers report numbers; "1" from a select is a label.
    if domain in ("sensor", "number", "input_number", "counter"):
        try:
            value = float(state.state)
        except ValueError:
            value = None
        if value is not None and not math.isfinite(value):
            value = None
    if value is not None:
        event["value"] = value
        if unit := state.attributes.get("unit_of_measurement"):
            event["unit"] = unit
    else:
        event["state"] = state.state
    if attributes := meaningful_attributes(domain, state.attributes):
        event["attributes"] = attributes
    return event


def same_meaning(old: State | None, new: State) -> bool:
    """True when a state change altered nothing Horae would be sent."""
    return (
        old is not None
        and old.state == new.state
        and meaningful_attributes(old.domain, old.attributes)
        == meaningful_attributes(new.domain, new.attributes)
    )


def system_event(
    time: datetime,
    message: str,
    *,
    entity: str | None = None,
    change: bool = False,
    severity: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A log entry (kind inferred as log) or a deliberate change."""
    event: dict[str, Any] = {"time": iso(time), "source": SOURCE, "message": message[:2000]}
    if entity:
        event["entity"] = entity
    if change:
        event["kind"] = "change"
    if severity:
        event["severity"] = severity
    if attributes:
        event["attributes"] = attributes
    return event
