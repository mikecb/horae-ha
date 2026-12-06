"""Carries out the actions Horae asks for, when the user has allowed it.

Horae only asks. This decides whether to do it, does it, and reports. Every
action is checked against the user's own allow-list, which lives here and not
in Horae. An action that is not allowed is claimed and reported as refused, so
that Horae ends the plan at once instead of waiting for it to time out.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, callback, split_entity_id
from homeassistant.helpers.storage import Store

from .api import (
    HoraeAuthError,
    HoraeClient,
    HoraeConnectionError,
    HoraeForbiddenError,
    HoraeRequestError,
)
from .const import ACTION_DOMAINS, ACTION_POLL_INTERVAL, EVENT_ACTION

_LOGGER = logging.getLogger(__name__)

SERVICES = {"on": "turn_on", "off": "turn_off"}

# action id, outcome, previous state, note
Result = tuple[int, str, str | None, str | None]


class ActionRunner:
    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: HoraeClient, allowed: set[str]
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._client = client
        self._allowed = allowed
        self._wake = asyncio.Event()
        # Results Horae has not been told yet, because it could not be reached.
        # Kept on disk: the device has already changed, and a restart must not
        # leave Horae to time the action out and count it as failed.
        self._unreported: list[Result] = []
        self._store: Store[list[list[Any]]] = Store(hass, 1, f"horae.{entry.entry_id}.actions")
        self.carried_out = 0
        self.refused = 0
        self.failed = 0
        self.last_error: str | None = None
        self.last_claim_refused: str | None = None
        # Called after actions have been handled, so what is shown can catch up.
        self.on_handled: Callable[[], Awaitable[None]] | None = None

    async def async_load(self) -> None:
        """Pick up results that could not be reported before a restart."""
        stored = await self._store.async_load() or []
        self._unreported = [tuple(r) for r in stored]  # type: ignore[misc]
        if self._unreported:
            _LOGGER.info("%d action results from before the restart will be reported to Horae", len(stored))

    async def _save(self) -> None:
        await self._store.async_save([list(r) for r in self._unreported])

    @callback
    def async_start(self) -> None:
        self._entry.async_create_background_task(self._hass, self._loop(), "horae actions")

    @callback
    def async_wake(self) -> None:
        """Look for due actions now; called when the stream says one is due."""
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            # Cleared before the pass, not after: a wake-up that arrives while
            # it runs must lead to another pass, not be thrown away.
            self._wake.clear()
            try:
                await self.async_run()
                self.last_error = None
            except HoraeAuthError:
                self.last_error = "bearer token refused"
                self._entry.async_start_reauth(self._hass)
            except (HoraeConnectionError, HoraeRequestError) as exc:
                self.last_error = str(exc)
            try:
                async with asyncio.timeout(ACTION_POLL_INTERVAL):
                    await self._wake.wait()
            except TimeoutError:
                pass

    async def async_run(self) -> None:
        """Report anything outstanding, then carry out every action that is due."""
        while self._unreported:
            await self._report(self._unreported[0])
        due = await self._client.actions(due=True)
        try:
            for action in due:
                await self._handle(action)
        finally:
            if due and self.on_handled:
                await self.on_handled()

    def check(self, action: dict[str, Any]) -> str | None:
        """Why this action will not be carried out, or None if it will."""
        operation = action.get("operation") or {}
        entity_id = operation.get("entity")
        if operation.get("operation") != "set_state":
            return f"operation {operation.get('operation')!r} is not supported"
        if not isinstance(entity_id, str) or entity_id != action.get("entity"):
            return "the operation does not name the action's entity"
        if entity_id not in self._allowed:
            return f"{entity_id} is not on the list of entities Horae may set"
        if split_entity_id(entity_id)[0] not in ACTION_DOMAINS:
            return f"{entity_id} is not a kind of entity Horae may set"
        if operation.get("state") not in SERVICES:
            return f"state {operation.get('state')!r} is not supported"
        return None

    async def _handle(self, action: dict[str, Any]) -> None:
        action_id = action["id"]
        try:
            await self._client.claim(action_id)
        except HoraeForbiddenError:
            raise  # the token lacks the execute role; nothing can be claimed
        except HoraeRequestError as exc:
            # Usually another client took it or it is no longer due. Horae also
            # refuses a claim for something this connector has not registered.
            self.last_claim_refused = f"action {action_id}: {exc.detail}"
            return

        previous: str | None = None
        outcome, note = "refused", self.check(action)
        if note is None:
            entity_id, wanted = action["entity"], action["operation"]["state"]
            state = self._hass.states.get(entity_id)
            previous = state.state if state else None
            if state is None or state.state == STATE_UNAVAILABLE:
                outcome, note = "failed", f"{entity_id} is not available"
            else:
                try:
                    await self._hass.services.async_call(
                        split_entity_id(entity_id)[0],
                        SERVICES[wanted],
                        {"entity_id": entity_id},
                        blocking=True,
                    )
                    outcome = "succeeded"
                except Exception as exc:  # noqa: BLE001 - whatever went wrong is the result
                    outcome, note = "failed", f"{type(exc).__name__}: {exc}"[:500]

        if outcome == "succeeded":
            self.carried_out += 1
        elif outcome == "refused":
            self.refused += 1
            _LOGGER.warning("Refused action %s from Horae: %s", action_id, note)
        else:
            self.failed += 1
            _LOGGER.warning("Action %s from Horae failed: %s", action_id, note)
        self._hass.bus.async_fire(
            EVENT_ACTION,
            {
                "action_id": action_id,
                "recommendation_id": action.get("recommendation_id"),
                "kind": action.get("kind"),
                "entity_id": action.get("entity"),
                "operation": action.get("operation"),
                "outcome": outcome,
                "previous_state": previous,
                "note": note,
            },
        )
        # The device may already have changed, so the result must reach Horae
        # even if this attempt to send it fails.
        result: Result = (action_id, outcome, previous, note)
        self._unreported.append(result)
        await self._save()
        await self._report(result)

    async def _report(self, result: Result) -> None:
        """Tell Horae a result. It stays queued if Horae cannot be reached, and
        is dropped if Horae no longer wants it (the plan was cancelled meanwhile)."""
        try:
            await self._client.report_result(*result)
        except HoraeRequestError as exc:
            _LOGGER.warning("Horae did not accept the result of action %s: %s", result[0], exc)
        self._unreported.remove(result)
        await self._save()
