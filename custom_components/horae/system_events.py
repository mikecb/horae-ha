"""Home Assistant's own health, forwarded as change events and log entries:
starts and stops, version changes, config entry failures and reloads, and
warnings and errors from the log."""

from __future__ import annotations

from collections.abc import Callable
import logging
import time
from typing import Any

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
    EVENT_STATE_CHANGED,
    __version__ as HA_VERSION,
)
from homeassistant.core import CoreState, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .events import system_event
from .forwarder import Forwarder

_LOGGER = logging.getLogger(__name__)

CORE = "homeassistant"
LOGS_PER_MINUTE = 60
_FAILED = {
    ConfigEntryState.SETUP_ERROR: "error",
    ConfigEntryState.SETUP_RETRY: "warning",
    ConfigEntryState.MIGRATION_ERROR: "error",
    ConfigEntryState.FAILED_UNLOAD: "error",
}


def _integration_of(logger_name: str) -> str | None:
    parts = logger_name.split(".")
    if parts[0] == "custom_components" and len(parts) > 1:
        return parts[1]
    if parts[:2] == ["homeassistant", "components"] and len(parts) > 2:
        return parts[2]
    return None


class _LogHandler(logging.Handler):
    """Hands warnings and errors to the event loop. Runs in whichever thread logged."""

    def __init__(self, hass: HomeAssistant, sink: Callable[[logging.LogRecord], None]) -> None:
        super().__init__(logging.WARNING)
        self._hass = hass
        self._sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        # Never forward our own complaints: when Horae is down they would feed
        # the buffer that is failing to drain.
        if record.name.startswith(f"custom_components.{DOMAIN}"):
            return
        try:
            self._hass.loop.call_soon_threadsafe(self._sink, record)
        except RuntimeError:  # the loop has closed
            pass


class SystemEvents:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, forwarder: Forwarder) -> None:
        self._hass = hass
        self._entry = entry
        self._forwarder = forwarder
        # Versions seen last time, to notice updates applied across a restart.
        self._store: Store[dict[str, str]] = Store(hass, 1, f"horae.{entry.entry_id}.versions")
        self._versions: dict[str, str] = {}
        self._entry_states: dict[str, ConfigEntryState] = {}
        self._unsubs: list[Callable[[], None]] = []
        self._handler: _LogHandler | None = None
        self._log_window = 0.0
        self._log_count = 0
        self.logs_suppressed = 0

    async def async_start(self) -> None:
        hass = self._hass
        self._versions = await self._store.async_load() or {}
        self._entry_states = {e.entry_id: e.state for e in hass.config_entries.async_entries()}

        if hass.state is CoreState.running:
            self._check_versions()
        else:
            self._unsubs.append(
                hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, self._started)
            )
        self._unsubs.append(hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._stopping))
        self._unsubs.append(
            hass.bus.async_listen(
                EVENT_STATE_CHANGED, self._update_entity_changed, event_filter=_is_update_entity
            )
        )
        self._unsubs.append(
            async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._entry_changed)
        )
        self._handler = _LogHandler(hass, self._logged)
        logging.getLogger().addHandler(self._handler)

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._handler:
            logging.getLogger().removeHandler(self._handler)
            self._handler = None

    def _send(self, message: str, **kwargs: Any) -> None:
        self._forwarder.async_enqueue(system_event(dt_util.utcnow(), message, **kwargs))

    # Start and stop

    @callback
    def _started(self, _event: Event) -> None:
        self._send("Home Assistant started", entity=CORE, change=True,
                   attributes={"version": HA_VERSION})
        self._check_versions()

    @callback
    def _stopping(self, _event: Event) -> None:
        self._send("Home Assistant stopping", entity=CORE, change=True,
                   attributes={"version": HA_VERSION})

    # Versions

    @callback
    def _check_versions(self) -> None:
        """Compare installed versions with those seen before the restart."""
        current = {CORE: HA_VERSION}
        for state in self._hass.states.async_all("update"):
            if isinstance(v := state.attributes.get("installed_version"), str):
                current[state.entity_id] = v
        for key, version in current.items():
            before = self._versions.get(key)
            if before and before != version:
                name = "Home Assistant Core" if key == CORE else self._update_name(key)
                self._version_changed(key, name, before, version)
        if current != self._versions:
            self._versions = {**self._versions, **current}
            self._store.async_delay_save(lambda: self._versions, 5)

    def _update_name(self, entity_id: str) -> str:
        state = self._hass.states.get(entity_id)
        return (state.attributes.get("title") or state.name) if state else entity_id

    def _version_changed(self, entity: str, name: str, before: str, after: str) -> None:
        self._send(
            f"{name} updated from {before} to {after}",
            entity=entity,
            change=True,
            attributes={"from_version": before, "to_version": after},
        )

    @callback
    def _update_entity_changed(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        after = new.attributes.get("installed_version") if new else None
        if not isinstance(after, str):
            return
        before = self._versions.get(new.entity_id)
        if before == after:
            return
        if before:
            self._version_changed(new.entity_id, self._update_name(new.entity_id), before, after)
        self._versions[new.entity_id] = after
        self._store.async_delay_save(lambda: self._versions, 5)

    # Config entries

    @callback
    def _entry_changed(self, change: ConfigEntryChange, entry: ConfigEntry) -> None:
        if change is ConfigEntryChange.REMOVED:
            self._entry_states.pop(entry.entry_id, None)
            return
        before = self._entry_states.get(entry.entry_id)
        state = entry.state
        if state is before or entry.entry_id == self._entry.entry_id:
            return
        self._entry_states[entry.entry_id] = state
        entity = f"integration.{entry.domain}"
        attributes = {"entry_id": entry.entry_id, "title": entry.title, "state": state.value}
        if state in _FAILED:
            if entry.reason:
                attributes["reason"] = entry.reason
            what = {
                ConfigEntryState.SETUP_RETRY: "is not ready and will be retried",
                ConfigEntryState.FAILED_UNLOAD: "failed to unload",
                ConfigEntryState.MIGRATION_ERROR: "failed to migrate",
            }.get(state, "failed to set up")
            reason = f": {entry.reason}" if entry.reason else ""
            self._send(
                f"Integration {entry.domain} ({entry.title}) {what}{reason}",
                entity=entity, severity=_FAILED[state], attributes=attributes,
            )
        elif state is ConfigEntryState.LOADED and before is not None:
            # Loading during startup is not a change; a reload or a recovery is.
            if self._hass.state is CoreState.running:
                self._send(
                    f"Integration {entry.domain} ({entry.title}) loaded",
                    entity=entity, change=True, attributes=attributes,
                )
        elif state is ConfigEntryState.NOT_LOADED and before is ConfigEntryState.LOADED:
            if self._hass.state is CoreState.running:
                self._send(
                    f"Integration {entry.domain} ({entry.title}) unloaded",
                    entity=entity, change=True, attributes=attributes,
                )

    # The log

    @callback
    def _logged(self, record: logging.LogRecord) -> None:
        now = time.monotonic()
        if now - self._log_window >= 60:
            self._log_window, self._log_count = now, 0
        self._log_count += 1
        if self._log_count > LOGS_PER_MINUTE:
            self.logs_suppressed += 1
            return
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a malformed log call must not break us
            message = str(record.msg)
        attributes: dict[str, Any] = {"logger": record.name}
        if record.exc_info and record.exc_info[0] is not None:
            attributes["exception"] = f"{record.exc_info[0].__name__}: {record.exc_info[1]}"[:500]
        integration = _integration_of(record.name)
        self._forwarder.async_enqueue(
            system_event(
                dt_util.utc_from_timestamp(record.created),
                message,
                entity=f"integration.{integration}" if integration else CORE,
                severity=record.levelname.lower(),
                attributes=attributes,
            )
        )


@callback
def _is_update_entity(data: EventStateChangedData) -> bool:
    return data["entity_id"].startswith("update.")
