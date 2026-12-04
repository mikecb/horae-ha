"""Tells Horae what this integration is and what it can carry out.

Horae marks a recommendation as something a client could carry out, and lets
an action be claimed, only for a connector that has registered the operation
for that entity. Registering again is the heartbeat: a connector not heard
from for fifteen minutes is treated as gone, so this repeats every five.

The capabilities sent are exactly the entities on the user's allow-list. The
allow-list is still checked on every action; registering only tells Horae
what is worth asking for.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback, split_entity_id
from homeassistant.util import dt as dt_util

from .api import (
    HoraeAuthError,
    HoraeClient,
    HoraeConnectionError,
    HoraeForbiddenError,
    HoraeRequestError,
)
from .const import (
    ACTION_DOMAINS,
    REGISTER_INTERVAL,
    REGISTER_RETRY,
    REGISTER_RETRY_ABSENT,
    SOURCE,
)

_LOGGER = logging.getLogger(__name__)


def connector_spec(
    version: str | None, *, system_events: bool, actions: bool, allowed: set[str]
) -> dict[str, Any]:
    """What to register: the parts this integration plays, and set_state for
    exactly the allowed entities Home Assistant can switch on and off."""
    parts = ["events", "topology"]
    if system_events:
        parts.append("changes")  # updates, restarts and reloads
    spec: dict[str, Any] = {"system": SOURCE, "version": version, "parts": parts, "capabilities": []}
    if actions:
        parts.append("actions")
        entities = sorted(e for e in allowed if split_entity_id(e)[0] in ACTION_DOMAINS)
        if entities:
            spec["capabilities"] = [{"operation": "set_state", "entities": entities}]
    return spec


class Registration:
    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: HoraeClient,
        spec: dict[str, Any],
        roles: Callable[[], frozenset[str] | None],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._client = client
        self.spec = spec
        self._roles = roles
        self.registered: dict[str, Any] | None = None  # what Horae last acknowledged
        self.last_registered: str | None = None
        self.last_error: str | None = None
        # Set when the token cannot register what the user allowed, so it can be shown.
        self.limited: str | None = None

    @callback
    def async_start(self) -> None:
        self._entry.async_create_background_task(self._hass, self._loop(), "horae registration")

    def _wanted(self) -> dict[str, Any]:
        """The spec, cut down to what the token's roles allow it to say."""
        roles = self._roles()
        if roles is not None and "execute" not in roles and "actions" in self.spec["parts"]:
            self.limited = "this token lacks the execute role, so Home Assistant cannot carry out actions"
            return {
                **self.spec,
                "parts": [p for p in self.spec["parts"] if p != "actions"],
                "capabilities": [],
            }
        self.limited = None
        return self.spec

    async def async_register(self) -> None:
        spec = self._wanted()
        try:
            self.registered = await self._client.register(spec)
        except HoraeForbiddenError as exc:
            if not spec["capabilities"]:
                raise
            # Horae did not say the roles beforehand; register what it will take.
            self.limited = exc.detail
            spec = {**spec, "parts": [p for p in spec["parts"] if p != "actions"], "capabilities": []}
            self.registered = await self._client.register(spec)
        self.last_registered = dt_util.utcnow().isoformat()
        self.last_error = None

    async def _loop(self) -> None:
        while True:
            wait = REGISTER_INTERVAL
            try:
                await self.async_register()
            except HoraeAuthError:
                self.last_error = "bearer token refused"  # the coordinator starts re-authentication
                wait = REGISTER_RETRY
            except HoraeForbiddenError as exc:
                self.last_error = exc.detail
            except HoraeRequestError as exc:
                if exc.status in (404, 405):
                    self.last_error = "this Horae server does not take registrations"
                    wait = REGISTER_RETRY_ABSENT
                else:
                    self.last_error = str(exc)
                    _LOGGER.warning("Horae refused this integration's registration: %s", exc)
            except HoraeConnectionError as exc:
                self.last_error = str(exc)
                wait = REGISTER_RETRY
            await asyncio.sleep(wait)
