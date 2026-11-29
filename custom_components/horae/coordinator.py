"""Fetches what Horae has concluded, by polling and, when the server offers
one, by listening to its event stream."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .api import HoraeAuthError, HoraeClient, HoraeConnectionError, HoraeError, HoraeRequestError
from .const import (
    DOMAIN,
    EVENT_ANOMALY,
    POLL_INTERVAL,
    STREAM_RETRY_ABSENT,
    STREAM_RETRY_MAX,
    STREAM_RETRY_MIN,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class HoraeData:
    reachable: bool = False
    error: str | None = None
    health: dict[str, Any] = field(default_factory=dict)
    anomalies: list[dict[str, Any]] = field(default_factory=list)
    rival_sets: dict[int, dict[str, Any]] = field(default_factory=dict)


class HoraeCoordinator(DataUpdateCoordinator[HoraeData]):
    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: HoraeClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=POLL_INTERVAL),
        )
        self.client = client
        self.stream_connected = False
        # Open anomalies already announced. None until the first look, so the
        # ones open at startup are not announced as new.
        self._known: dict[int, dict[str, Any]] | None = None

    async def _async_update_data(self) -> HoraeData:
        # Being unreachable is a state to show, not a failure of the update:
        # the reachability sensor must stay available to report it.
        try:
            health, anomalies, rival_sets = await asyncio.gather(
                self.client.health(),
                self.client.open_anomalies(),
                self.client.open_rival_sets(),
            )
        except HoraeAuthError as exc:
            raise ConfigEntryAuthFailed(str(exc)) from exc
        except HoraeError as exc:
            previous = self.data or HoraeData()
            return HoraeData(
                reachable=False,
                error=str(exc),
                health=previous.health,
                anomalies=previous.anomalies,
                rival_sets=previous.rival_sets,
            )
        self._announce(anomalies)
        return HoraeData(
            reachable=True,
            health=health,
            anomalies=anomalies,
            rival_sets={rs["id"]: rs for rs in rival_sets},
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

    def start_stream(self) -> None:
        self.config_entry.async_create_background_task(
            self.hass, self._listen(), "horae stream"
        )

    async def _listen(self) -> None:
        """Refresh as soon as Horae says something happened. Polling carries
        on underneath, so nothing depends on the stream staying up."""
        delay = STREAM_RETRY_MIN
        while True:
            wait = delay
            try:
                async for _event in self.client.stream():
                    self.stream_connected = True
                    delay = wait = STREAM_RETRY_MIN
                    await self.async_request_refresh()
            except HoraeRequestError:
                wait = STREAM_RETRY_ABSENT  # this server has no stream yet
            except (HoraeAuthError, HoraeConnectionError):
                delay = min(delay * 2, STREAM_RETRY_MAX)
            self.stream_connected = False
            await asyncio.sleep(wait)
