"""Tells Horae when an entity is renamed, so its history follows it.

Home Assistant fires ``entity_registry_updated`` with ``old_entity_id`` when an
entity id changes. Each rename is kept until Horae has it, in order, across
restarts and outages: if ``a`` becomes ``b`` and then ``c``, Horae must hear
of both, first to last.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from .api import HoraeAuthError, HoraeClient, HoraeConnectionError, HoraeRequestError
from .const import ALIAS_RETRY_ABSENT, BACKOFF_MAX, BACKOFF_MIN
from .selection import Selection

_LOGGER = logging.getLogger(__name__)


class Renames:
    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: HoraeClient, selection: Selection
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._client = client
        self._selection = selection
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"horae.{entry.entry_id}.aliases")
        self._wake = asyncio.Event()
        self._unsub: Callable[[], None] | None = None
        self.pending: list[dict[str, str]] = []
        self.sent = 0
        self.last_error: str | None = None

    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        self.pending = list(stored.get("pending", []))

    @callback
    def async_start(self) -> None:
        self._unsub = self._hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_updated)
        if self.pending:
            self._wake.set()
        self._entry.async_create_background_task(self._hass, self._run(), "horae renames")

    @callback
    def async_stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    @callback
    def _registry_updated(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        data = event.data
        old = data.get("old_entity_id")
        if data["action"] != "update" or not old:
            return
        new = data["entity_id"]
        # Only an entity whose history Horae has, or will have, matters to it.
        self._selection.invalidate()
        if not (self._selection.selected(old) or self._selection.selected(new)):
            return
        self.pending.append({"old": old, "new": new})
        self._save()
        self._wake.set()

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"pending": self.pending}, 1)

    async def _run(self) -> None:
        backoff = BACKOFF_MIN
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self.pending:
                rename = self.pending[0]
                try:
                    await self._client.add_alias(rename["old"], rename["new"])
                except HoraeConnectionError as exc:
                    self.last_error = str(exc)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, BACKOFF_MAX)
                    continue
                except HoraeAuthError:
                    self.last_error = "bearer token refused"
                    await asyncio.sleep(BACKOFF_MAX)
                    continue
                except HoraeRequestError as exc:
                    if exc.status in (404, 405):
                        # A server from before renames could be sent: keep them for when it can.
                        self.last_error = "this Horae cannot take renames yet"
                        await asyncio.sleep(ALIAS_RETRY_ABSENT)
                        continue
                    # Refused for good, such as a rename back to a former id.
                    self.last_error = f"{rename['old']} → {rename['new']}: {exc.detail}"
                    _LOGGER.warning(
                        "Horae refused the rename of %s to %s: %s", rename["old"], rename["new"], exc
                    )
                else:
                    self.sent += 1
                    self.last_error = None
                backoff = BACKOFF_MIN
                self.pending.pop(0)
                self._save()
