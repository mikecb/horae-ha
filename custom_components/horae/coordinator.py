"""Fetches what Horae has concluded, by polling and, when the server offers
one, by listening to its event stream."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .api import HoraeAuthError, HoraeClient, HoraeConnectionError, HoraeError, HoraeRequestError
from .const import (
    CONF_PEOPLE,
    DEFAULT_NOTIFY,
    DOMAIN,
    EVENT_ANOMALY,
    EVENT_RECOMMENDATION,
    NOTIFY_LEVELS,
    POLL_INTERVAL,
    STREAM_RETRY_ABSENT,
    STREAM_RETRY_MAX,
    STREAM_RETRY_MIN,
)
from .wording import describe_anomaly

_LOGGER = logging.getLogger(__name__)


@dataclass
class HoraeData:
    reachable: bool = False
    error: str | None = None
    health: dict[str, Any] = field(default_factory=dict)
    anomalies: list[dict[str, Any]] = field(default_factory=list)
    rival_sets: dict[int, dict[str, Any]] = field(default_factory=dict)
    objectives: dict[int, dict[str, Any]] = field(default_factory=dict)
    # Recommendations waiting on a person: open, accepted, or approved and under way.
    recommendations: dict[int, dict[str, Any]] = field(default_factory=dict)
    # Actions of approved plans that have not finished.
    actions: list[dict[str, Any]] = field(default_factory=list)
    # The token's roles, from GET /v1/whoami. None if the server does not say,
    # in which case every token may do everything.
    roles: frozenset[str] | None = None
    # Whether the token fronts people: then it approves only by naming the
    # person who clicked, and `roles` (what it may do by itself) lacks approve.
    fronts: bool = False
    # For a token that fronts people: what it may do for each person the
    # options name. A name Horae does not know may do nothing.
    people: dict[str, frozenset[str]] = field(default_factory=dict)

    def can(self, role: str) -> bool:
        """Whether the token holds a role by itself, as far as is known."""
        return self.roles is None or role in self.roles

    def may_approve(self, person: str | None) -> bool:
        """Whether a decision can be recorded for this person (the Horae
        person a Home Assistant user is, or None)."""
        if not self.fronts:
            return self.can("approve")
        return person is not None and "approve" in self.people.get(person, frozenset())

    @property
    def anyone_may_approve(self) -> bool:
        """Whether anybody can decide from Home Assistant."""
        if not self.fronts:
            return self.can("approve")
        return any("approve" in roles for roles in self.people.values())

    @property
    def actions_mode(self) -> str:
        return (self.health.get("actions") or {}).get("mode", "off")

    @property
    def actions_halted(self) -> bool:
        return bool((self.health.get("actions") or {}).get("halted"))


IMPORTANCE = {"urgent": 1, "relevant": 2, "informational": 3}


async def _whoami(client: HoraeClient) -> dict[str, Any] | None:
    try:
        return await client.whoami()
    except HoraeRequestError as exc:
        if exc.status in (404, 405):
            return None  # an older Horae, where every token may do everything
        raise


async def _person_roles(client: HoraeClient, person: str) -> frozenset[str]:
    """What the token may do for a person it names. Horae refuses a name it
    does not know, which may then do nothing."""
    try:
        return frozenset((await client.whoami(person)).get("roles", []))
    except HoraeRequestError as exc:
        if exc.status in (400, 403):
            _LOGGER.warning("Horae does not accept %r as a person: %s", person, exc.detail)
            return frozenset()
        raise


async def _optional(request: Awaitable[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """A list from an endpoint that an older Horae may not have."""
    try:
        return await request
    except HoraeRequestError as exc:
        if exc.status in (404, 405):
            return []
        raise


class HoraeCoordinator(DataUpdateCoordinator[HoraeData]):
    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: HoraeClient, notify: str = DEFAULT_NOTIFY
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=POLL_INTERVAL),
            # A stream event should show within about a second; a burst of
            # them still costs only one fetch.
            request_refresh_debouncer=Debouncer(hass, _LOGGER, cooldown=1.0, immediate=True),
        )
        self.client = client
        self.stream_connected = False
        # Called when the stream says an action has fallen due.
        self.on_action_due: Callable[[], None] | None = None
        self._notify_level = NOTIFY_LEVELS.index(notify)
        self._notified: set[int] = set()
        # What has already been announced. None until the first look, so that
        # whatever is open at startup is not announced as new.
        self._known: dict[int, dict[str, Any]] | None = None
        self._known_recommendations: dict[int, dict[str, Any]] | None = None

    async def _async_update_data(self) -> HoraeData:
        # Being unreachable is a state to show, not a failure of the update:
        # the reachability sensor must stay available to report it.
        client = self.client
        try:
            (
                health,
                anomalies,
                rival_sets,
                objectives,
                opened,
                accepted,
                approved,
                dispatched,
                me,
            ) = await asyncio.gather(
                client.health(),
                client.open_anomalies(),
                client.open_rival_sets(),
                _optional(client.objectives()),
                _optional(client.recommendations("open")),
                _optional(client.recommendations("accepted")),
                _optional(client.actions(status="approved")),
                _optional(client.actions(status="dispatched")),
                _whoami(client),
            )
            recommendations = {r["id"]: r for r in opened + accepted}
            actions = approved + dispatched
            # Horae does not list approved recommendations, so find them
            # through the actions of their plans.
            for rec_id in {a["recommendation_id"] for a in actions} - set(recommendations):
                recommendations[rec_id] = await client.recommendation(rec_id)
            fronts = bool((me or {}).get("fronts"))
            names = sorted(set((self.config_entry.options.get(CONF_PEOPLE) or {}).values()))
            people: dict[str, frozenset[str]] = {}
            if fronts:
                roles = await asyncio.gather(*(_person_roles(client, n) for n in names))
                people = dict(zip(names, roles, strict=True))
        except HoraeAuthError as exc:
            raise ConfigEntryAuthFailed(str(exc)) from exc
        except HoraeError as exc:
            previous = self.data or HoraeData()
            return replace(previous, reachable=False, error=str(exc))
        self._announce(anomalies)
        self._announce_recommendations(recommendations)
        self._notify(anomalies)
        return HoraeData(
            reachable=True,
            health=health,
            anomalies=anomalies,
            rival_sets={rs["id"]: rs for rs in rival_sets},
            objectives={o["id"]: o for o in objectives},
            recommendations=recommendations,
            actions=actions,
            roles=None if me is None else frozenset(me.get("roles", [])),
            fronts=fronts,
            people=people,
        )

    def _announce(self, anomalies: list[dict[str, Any]]) -> None:
        """Fire horae_anomaly when an anomaly opens and when it closes."""
        current = {a["id"]: a for a in anomalies}
        if self._known is not None:
            for anomaly_id, anomaly in current.items():
                if anomaly_id not in self._known:
                    self.hass.bus.async_fire(EVENT_ANOMALY, {"action": "opened", **anomaly})
            for anomaly_id, anomaly in self._known.items():
                if anomaly_id not in current:
                    self.hass.bus.async_fire(
                        EVENT_ANOMALY, {"action": "closed", **anomaly, "status": "closed"}
                    )
        self._known = current

    def _announce_recommendations(self, current: dict[int, dict[str, Any]]) -> None:
        """Fire horae_recommendation when one is made, changes status or goes."""
        known = self._known_recommendations
        if known is not None:
            for rec_id, rec in current.items():
                if rec_id not in known:
                    self.hass.bus.async_fire(EVENT_RECOMMENDATION, {"action": "opened", **rec})
                elif known[rec_id]["status"] != rec["status"]:
                    self.hass.bus.async_fire(EVENT_RECOMMENDATION, {"action": rec["status"], **rec})
            for rec_id, rec in known.items():
                if rec_id not in current:
                    self.hass.bus.async_fire(EVENT_RECOMMENDATION, {"action": "closed", **rec})
        self._known_recommendations = current

    def _notify(self, anomalies: list[dict[str, Any]]) -> None:
        """Keep a notification up for each open anomaly important enough to
        deserve one. Importance can rise after an anomaly opens, so every open
        anomaly is looked at each time."""
        wanted: dict[int, dict[str, Any]] = {}
        for anomaly in anomalies:
            level = IMPORTANCE.get(anomaly.get("importance", "informational"), 3)
            if level <= self._notify_level:
                wanted[anomaly["id"]] = anomaly
        for anomaly_id in self._notified - set(wanted):
            persistent_notification.async_dismiss(self.hass, self._notification_id(anomaly_id))
        for anomaly_id, anomaly in wanted.items():
            if anomaly_id not in self._notified:
                persistent_notification.async_create(
                    self.hass,
                    describe_anomaly(anomaly),
                    title=f"Horae: {anomaly.get('importance', 'informational')} anomaly",
                    notification_id=self._notification_id(anomaly_id),
                )
        self._notified = set(wanted)

    def _notification_id(self, anomaly_id: int) -> str:
        return f"horae_{self.config_entry.entry_id}_anomaly_{anomaly_id}"

    def start_stream(self) -> None:
        self.config_entry.async_create_background_task(self.hass, self._listen(), "horae stream")

    async def _listen(self) -> None:
        """Refresh as soon as Horae says something changed. Polling carries
        on underneath, so nothing depends on the stream staying up."""
        delay = STREAM_RETRY_MIN
        while True:
            wait = delay
            try:
                # Every event is a notice that something changed, and the first
                # (hello) means events may have been missed while away: either
                # way, fetch again. Unknown event names are treated the same.
                async for event in self.client.stream():
                    self.stream_connected = True
                    delay = wait = STREAM_RETRY_MIN
                    if event.get("event") == "action.due" and self.on_action_due:
                        self.on_action_due()
                    await self.async_request_refresh()
            except HoraeRequestError:
                wait = STREAM_RETRY_ABSENT  # this server has no stream
            except (HoraeAuthError, HoraeConnectionError):
                delay = min(delay * 2, STREAM_RETRY_MAX)
            self.stream_connected = False
            await asyncio.sleep(wait)
