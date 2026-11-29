"""Horae for Home Assistant.

Sends Home Assistant's data to a Horae server and shows what Horae concludes.
It does no analysis: it forwards and displays, and Horae reasons.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import (
    Event,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from .api import HoraeClient, HoraeError
from .backfill import Backfill
from .const import (
    ATTR_ANOMALY_ID,
    ATTR_DAYS,
    ATTR_ENTRY_ID,
    CONF_BACKFILL_DAYS,
    CONF_BUFFER_SIZE,
    CONF_SYSTEM_EVENTS,
    CONF_TOKEN,
    CONF_URL,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_BUFFER_SIZE,
    DEFAULT_SYSTEM_EVENTS,
    DOMAIN,
    PLATFORMS,
    SERVICE_BACKFILL,
    SERVICE_BACKFILL_DEFAULT_DAYS,
    SERVICE_INVESTIGATE,
)
from .coordinator import HoraeCoordinator
from .forwarder import Forwarder
from .selection import Selection
from .system_events import SystemEvents
from .topology import TopologySync

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass
class HoraeRuntime:
    client: HoraeClient
    selection: Selection
    coordinator: HoraeCoordinator
    forwarder: Forwarder
    topology: TopologySync
    backfill: Backfill
    system_events: SystemEvents | None


type HoraeConfigEntry = ConfigEntry[HoraeRuntime]


def _entry_for(call: ServiceCall) -> HoraeConfigEntry:
    """The config entry a service call is aimed at; the only one, if not said."""
    loaded = [
        e for e in call.hass.config_entries.async_entries(DOMAIN)
        if e.state is ConfigEntryState.LOADED
    ]
    if entry_id := call.data.get(ATTR_ENTRY_ID):
        loaded = [e for e in loaded if e.entry_id == entry_id]
    if len(loaded) != 1:
        raise ServiceValidationError(
            "No Horae server is set up and loaded"
            if not loaded
            else "Several Horae servers are set up; say which with config_entry_id"
        )
    return loaded[0]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async def backfill(call: ServiceCall) -> None:
        entry = _entry_for(call)
        days = call.data.get(ATTR_DAYS) or entry.options.get(CONF_BACKFILL_DAYS) or (
            SERVICE_BACKFILL_DEFAULT_DAYS
        )
        entry.runtime_data.backfill.async_begin(days)

    async def investigate(call: ServiceCall) -> ServiceResponse:
        entry = _entry_for(call)
        try:
            result = await entry.runtime_data.client.investigate(call.data[ATTR_ANOMALY_ID])
        except HoraeError as exc:
            raise HomeAssistantError(f"Horae could not investigate: {exc}") from exc
        await entry.runtime_data.coordinator.async_request_refresh()
        return result if call.return_response else None

    target = {vol.Optional(ATTR_ENTRY_ID): cv.string}
    hass.services.async_register(
        DOMAIN,
        SERVICE_BACKFILL,
        backfill,
        vol.Schema({**target, vol.Optional(ATTR_DAYS): vol.All(vol.Coerce(int), vol.Range(1, 3650))}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_INVESTIGATE,
        investigate,
        vol.Schema({**target, vol.Required(ATTR_ANOMALY_ID): vol.Coerce(int)}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HoraeConfigEntry) -> bool:
    options = entry.options
    client = HoraeClient(
        async_get_clientsession(hass), entry.data[CONF_URL], entry.data.get(CONF_TOKEN)
    )
    selection = Selection(hass, options)
    coordinator = HoraeCoordinator(hass, entry, client)
    forwarder = Forwarder(
        hass, entry, client, selection, options.get(CONF_BUFFER_SIZE, DEFAULT_BUFFER_SIZE)
    )
    topology = TopologySync(hass, entry, client, selection)
    backfill = Backfill(hass, entry, client, selection)
    system_events = (
        SystemEvents(hass, entry, forwarder)
        if options.get(CONF_SYSTEM_EVENTS, DEFAULT_SYSTEM_EVENTS)
        else None
    )

    # Horae being down must not stop Home Assistant's data being buffered for
    # it, so setup carries on whatever the first refresh finds. A refused
    # token still starts re-authentication.
    await coordinator.async_config_entry_first_refresh()
    await backfill.async_load()

    entry.runtime_data = HoraeRuntime(
        client, selection, coordinator, forwarder, topology, backfill, system_events
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    forwarder.async_start()
    if system_events:
        await system_events.async_start()
    coordinator.start_stream()

    async def started(_hass: HomeAssistant) -> None:
        # Registries and states are complete only once startup has finished.
        selection.invalidate()
        topology.async_start()
        backfill.async_resume()
        days = options.get(CONF_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS)
        if days and not backfill.ever_ran and "recorder" in hass.config.components:
            backfill.async_begin(days)

    entry.async_on_unload(async_at_started(hass, started))

    async def stopping(_event: Event) -> None:
        # Deliver what is buffered, including the stop event itself.
        await forwarder.async_stop()
        await backfill.async_stop()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stopping))
    entry.async_on_unload(entry.add_update_listener(_options_changed))
    return True


async def _options_changed(hass: HomeAssistant, entry: HoraeConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: HoraeConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    runtime = entry.runtime_data
    if runtime.system_events:
        runtime.system_events.async_stop()
    runtime.topology.async_stop()
    await runtime.backfill.async_stop()
    await runtime.forwarder.async_stop()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: HoraeConfigEntry) -> None:
    """Delete what was stored for the entry."""
    from homeassistant.helpers.storage import Store

    for name in ("topology", "versions", "backfill"):
        await Store(hass, 1, f"horae.{entry.entry_id}.{name}").async_remove()
