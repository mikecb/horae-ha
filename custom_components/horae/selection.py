"""Which entities the user chose to forward."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant, callback, split_entity_id
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .const import (
    CONF_AREAS,
    CONF_DOMAINS,
    CONF_ENTITIES,
    CONF_EXCLUDE_ENTITIES,
    CONF_LABELS,
    DEFAULT_DOMAINS,
    DOMAIN,
)


class Selection:
    """An entity is forwarded if it matches any of entity, area, domain or label,
    and is not excluded. Horae's own entities are never forwarded."""

    def __init__(self, hass: HomeAssistant, options: Mapping[str, Any]) -> None:
        self._hass = hass
        self._entities = set(options.get(CONF_ENTITIES, []))
        self._areas = set(options.get(CONF_AREAS, []))
        self._domains = set(options.get(CONF_DOMAINS, DEFAULT_DOMAINS))
        self._labels = set(options.get(CONF_LABELS, []))
        self._exclude = set(options.get(CONF_EXCLUDE_ENTITIES, []))
        self._cache: dict[str, bool] = {}

    @callback
    def invalidate(self) -> None:
        """Forget cached answers; call when a registry changes."""
        self._cache.clear()

    @callback
    def selected(self, entity_id: str) -> bool:
        if (hit := self._cache.get(entity_id)) is None:
            hit = self._cache[entity_id] = self._match(entity_id)
        return hit

    def _match(self, entity_id: str) -> bool:
        if entity_id in self._exclude:
            return False
        entry = er.async_get(self._hass).async_get(entity_id)
        if entry is not None and entry.platform == DOMAIN:
            return False
        if entity_id in self._entities or split_entity_id(entity_id)[0] in self._domains:
            return True
        if entry is None or not (self._areas or self._labels):
            return False
        device = dr.async_get(self._hass).async_get(entry.device_id) if entry.device_id else None
        area = entry.area_id or (device.area_id if device else None)
        if area in self._areas:
            return True
        labels = entry.labels | (device.labels if device else set())
        return bool(labels & self._labels)

    @callback
    def entity_ids(self) -> list[str]:
        """Every selected entity that currently has a state or a registry entry."""
        ids = set(self._hass.states.async_entity_ids())
        ids.update(
            e.entity_id
            for e in er.async_get(self._hass).entities.values()
            if e.disabled_by is None
        )
        return sorted(i for i in ids if self.selected(i))
