"""The stop control for actions.

Turning it off tells Horae to stop everything: plans in progress are
abandoned, devices they changed are put back, and nothing new can be approved
until it is turned on again.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import HoraeError
from .const import CONF_ACTIONS_ENABLED
from .coordinator import HoraeCoordinator
from .entity import device_info
from .people import approver


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    if entry.options.get(CONF_ACTIONS_ENABLED):
        async_add_entities([AllowActionsSwitch(entry.runtime_data.coordinator, entry)])


class AllowActionsSwitch(CoordinatorEntity[HoraeCoordinator], SwitchEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "allow_actions"

    def __init__(self, coordinator: HoraeCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_allow_actions"
        self._attr_device_info = device_info(entry)

    @property
    def available(self) -> bool:
        # With HORAE_ACTIONS=off on the server there is nothing to allow or stop.
        # Halting and resuming need the approve role: for a token that fronts
        # people, someone who may approve.
        data = self.coordinator.data
        return data.reachable and data.actions_mode != "off" and data.anyone_may_approve

    @property
    def is_on(self) -> bool:
        return not self.coordinator.data.actions_halted

    @property
    def icon(self) -> str:
        return "mdi:play-circle-outline" if self.is_on else "mdi:stop-circle"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        runner = self._entry.runtime_data.actions
        return {
            "in_progress": len(self.coordinator.data.actions),
            "carried_out": runner.carried_out,
            "refused": runner.refused,
            "failed": runner.failed,
            "last_error": runner.last_error,
        }

    async def _set(self, halt: bool) -> None:
        client = self.coordinator.client
        person = approver(self._entry, self._context.user_id if self._context else None)
        try:
            await (client.halt(person=person) if halt else client.resume(person=person))
        except HoraeError as exc:
            raise HomeAssistantError(f"Horae could not be told: {exc}") from exc
        # Halting makes Horae ask for changed devices to be put back; do that now.
        self._entry.runtime_data.wake_actions()
        await self.coordinator.async_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(halt=True)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(halt=False)
