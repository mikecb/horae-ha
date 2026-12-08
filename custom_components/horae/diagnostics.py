"""Diagnostics download."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_TOKEN


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    runtime = entry.runtime_data
    data = runtime.coordinator.data
    forwarder = runtime.forwarder
    return {
        "entry": async_redact_data(dict(entry.data), {CONF_TOKEN}),
        "options": dict(entry.options),
        "selected_entities": len(runtime.selection.entity_ids()),
        "horae": {
            "reachable": data.reachable,
            "error": data.error,
            "health": data.health,
            "open_anomalies": len(data.anomalies),
            "open_rival_sets": len(data.rival_sets),
            "stream_connected": runtime.coordinator.stream_connected,
            "roles": sorted(data.roles) if data.roles is not None else None,
        },
        "registration": {
            "spec": runtime.registration.spec,
            "registered": runtime.registration.registered,
            "last_registered": runtime.registration.last_registered,
            "last_error": runtime.registration.last_error,
            "limited": runtime.registration.limited,
        },
        "forwarder": {
            "buffered": forwarder.buffered,
            "sent": forwarder.sent,
            "dropped": forwarder.dropped,
            "rejected": forwarder.rejected,
            "last_success": forwarder.last_success,
            "last_error": forwarder.last_error,
        },
        "topology": {
            "entities": runtime.topology.entities,
            "relations": runtime.topology.relations,
            "last_error": runtime.topology.last_error,
        },
        "system_events": {
            "enabled": runtime.system_events is not None,
            "logs_suppressed": runtime.system_events.logs_suppressed if runtime.system_events else 0,
        },
        "backfill": runtime.backfill.job,
        "renames": {
            "pending": runtime.renames.pending if runtime.renames else [],
            "sent": runtime.renames.sent if runtime.renames else 0,
            "last_error": runtime.renames.last_error if runtime.renames else None,
        },
        "objectives": len(data.objectives),
        "recommendations": {rec_id: rec["status"] for rec_id, rec in data.recommendations.items()},
        "actions": {
            "enabled": runtime.actions is not None,
            "server_mode": data.actions_mode,
            "halted": data.actions_halted,
            "in_progress": len(data.actions),
            "carried_out": runtime.actions.carried_out if runtime.actions else 0,
            "refused": runtime.actions.refused if runtime.actions else 0,
            "failed": runtime.actions.failed if runtime.actions else 0,
            "last_error": runtime.actions.last_error if runtime.actions else None,
            "last_claim_refused": runtime.actions.last_claim_refused if runtime.actions else None,
        },
    }
