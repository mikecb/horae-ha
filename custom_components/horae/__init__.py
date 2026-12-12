"""Horae for Home Assistant.

Sends Home Assistant's data to a Horae server and shows what Horae concludes.
It does no analysis: it forwards and displays, and Horae reasons.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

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
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .actions import ActionRunner
from .aliases import Renames
from .api import HoraeClient, HoraeError
from .backfill import Backfill
from .connector import Registration, connector_spec
from .const import (
    ATTR_ANOMALY_ID,
    ATTR_DAYS,
    ATTR_DECISION,
    ATTR_ENTRY_ID,
    ATTR_HELD,
    ATTR_HYPOTHESIS_ID,
    ATTR_NOTE,
    ATTR_RECOMMENDATION_ID,
    ATTR_SINCE,
    ATTR_UNTIL,
    CONF_ACTION_ENTITIES,
    CONF_ACTIONS_ENABLED,
    CONF_BACKFILL_DAYS,
    CONF_BUFFER_SIZE,
    CONF_NOTIFY,
    CONF_SYSTEM_EVENTS,
    CONF_TOKEN,
    CONF_URL,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_BUFFER_SIZE,
    DEFAULT_NOTIFY,
    DEFAULT_SYSTEM_EVENTS,
    DOMAIN,
    PLATFORMS,
    SERVICE_BACKFILL,
    SERVICE_BACKFILL_DEFAULT_DAYS,
    SERVICE_DECIDE,
    SERVICE_INVESTIGATE,
    SERVICE_REPORT_INTERVENTION,
)
from .coordinator import HoraeCoordinator
from .forwarder import Forwarder
from .people import approver
from .repairs import remove_issues, sync_issues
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
    registration: Registration
    actions: ActionRunner | None = None
    renames: Renames | None = None

    def wake_actions(self) -> None:
        """Look for due actions now, if carrying them out is turned on."""
        if self.actions:
            self.actions.async_wake()


type HoraeConfigEntry = ConfigEntry[HoraeRuntime]


def _entry_for(call: ServiceCall) -> HoraeConfigEntry:
    """The config entry a service call is aimed at; the only one, if not said."""
    loaded = [e for e in call.hass.config_entries.async_entries(DOMAIN) if e.state is ConfigEntryState.LOADED]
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
        days = (
            call.data.get(ATTR_DAYS)
            or entry.options.get(CONF_BACKFILL_DAYS)
            or (SERVICE_BACKFILL_DEFAULT_DAYS)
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

    async def report_intervention(call: ServiceCall) -> ServiceResponse:
        """Report a stretch in which a person deliberately held a condition on
        or off. Never call this for ordinary state changes: only a stretch
        someone chose to run as a test is evidence of cause."""
        entry = _entry_for(call)
        since, until = dt_util.as_utc(call.data[ATTR_SINCE]), dt_util.as_utc(call.data[ATTR_UNTIL])
        if until <= since:
            raise ServiceValidationError("until must be after since")
        body = {
            "hypothesis_id": call.data[ATTR_HYPOTHESIS_ID],
            "held": call.data[ATTR_HELD],
            "since": since.isoformat(),
            "until": until.isoformat(),
            **{k: call.data[k] for k in (ATTR_RECOMMENDATION_ID, ATTR_NOTE) if k in call.data},
        }
        try:
            result = await entry.runtime_data.client.report_intervention(body)
        except HoraeError as exc:
            raise HomeAssistantError(f"Horae did not accept the report: {exc}") from exc
        await entry.runtime_data.coordinator.async_request_refresh()
        return result if call.return_response else None

    async def decide(call: ServiceCall) -> ServiceResponse:
        """Accept or reject a recommendation, or say it is done. Approving one
        for Home Assistant to carry out is done only in its repair dialog."""
        entry = _entry_for(call)
        # Recorded as the person who called it; an automation is no one.
        person = approver(entry, call.context.user_id)
        try:
            result = await entry.runtime_data.client.decide(
                call.data[ATTR_RECOMMENDATION_ID],
                call.data[ATTR_DECISION],
                call.data.get(ATTR_NOTE),
                person=person,
            )
        except HoraeError as exc:
            raise HomeAssistantError(f"Horae did not record the decision: {exc}") from exc
        await entry.runtime_data.coordinator.async_request_refresh()
        return result if call.return_response else None

    target = {vol.Optional(ATTR_ENTRY_ID): cv.string}
    hass.services.async_register(
        DOMAIN,
        SERVICE_REPORT_INTERVENTION,
        report_intervention,
        vol.Schema(
            {
                **target,
                vol.Required(ATTR_HYPOTHESIS_ID): vol.Coerce(int),
                vol.Required(ATTR_HELD): cv.boolean,
                vol.Required(ATTR_SINCE): cv.datetime,
                vol.Required(ATTR_UNTIL): cv.datetime,
                vol.Optional(ATTR_RECOMMENDATION_ID): vol.Coerce(int),
                vol.Optional(ATTR_NOTE): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DECIDE,
        decide,
        vol.Schema(
            {
                **target,
                vol.Required(ATTR_RECOMMENDATION_ID): vol.Coerce(int),
                vol.Required(ATTR_DECISION): vol.In(["accept", "reject", "done"]),
                vol.Optional(ATTR_NOTE): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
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
    client = HoraeClient(async_get_clientsession(hass), entry.data[CONF_URL], entry.data.get(CONF_TOKEN))
    selection = Selection(hass, options)
    coordinator = HoraeCoordinator(hass, entry, client, options.get(CONF_NOTIFY, DEFAULT_NOTIFY))
    forwarder = Forwarder(hass, entry, client, selection, options.get(CONF_BUFFER_SIZE, DEFAULT_BUFFER_SIZE))
    topology = TopologySync(hass, entry, client, selection)
    backfill = Backfill(hass, entry, client, selection)
    renames = Renames(hass, entry, client, selection)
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
    await renames.async_load()

    # Carrying out actions is off unless the user turned it on, and then only
    # for the entities they listed.
    allowed = set(options.get(CONF_ACTION_ENTITIES, []))
    actions = ActionRunner(hass, entry, client, allowed) if options.get(CONF_ACTIONS_ENABLED) else None
    if actions:
        await actions.async_load()
    # Changing the options reloads the entry, so a new allow-list is
    # registered as soon as it is saved.
    integration = await async_get_integration(hass, DOMAIN)
    registration = Registration(
        hass,
        entry,
        client,
        connector_spec(
            str(integration.version) if integration.version else None,
            system_events=system_events is not None,
            actions=actions is not None,
            allowed=allowed,
        ),
        lambda: coordinator.data.roles,
    )
    entry.runtime_data = HoraeRuntime(
        client,
        selection,
        coordinator,
        forwarder,
        topology,
        backfill,
        system_events,
        registration,
        actions,
        renames,
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    registration.async_start()
    forwarder.async_start()
    renames.async_start()
    if system_events:
        await system_events.async_start()
    if actions:
        coordinator.on_action_due = actions.async_wake
        actions.on_handled = coordinator.async_request_refresh
        actions.async_start()
    coordinator.start_stream()

    def recommendations_changed() -> None:
        sync_issues(hass, entry, coordinator.data)

    entry.async_on_unload(coordinator.async_add_listener(recommendations_changed))
    recommendations_changed()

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
    remove_issues(hass, entry)
    if runtime.system_events:
        runtime.system_events.async_stop()
    runtime.topology.async_stop()
    if runtime.renames:
        runtime.renames.async_stop()
    await runtime.backfill.async_stop()
    await runtime.forwarder.async_stop()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: HoraeConfigEntry) -> None:
    """Delete what was stored for the entry."""
    from homeassistant.helpers.storage import Store

    for name in ("topology", "versions", "backfill", "actions", "aliases"):
        await Store(hass, 1, f"horae.{entry.entry_id}.{name}").async_remove()
