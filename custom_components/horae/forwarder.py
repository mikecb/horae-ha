"""Batches events, sends them to Horae and holds them through an outage."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .api import HoraeAuthError, HoraeClient, HoraeConnectionError, HoraeForbiddenError, HoraeRequestError
from .const import BACKOFF_MAX, BACKOFF_MIN, FLUSH_INTERVAL, FLUSH_SIZE, SEND_CHUNK
from .events import same_meaning, state_to_event
from .selection import Selection

_LOGGER = logging.getLogger(__name__)


class Forwarder:
    """A bounded queue in front of POST /v1/events.

    Events leave the queue only once Horae has acknowledged them. Resending
    after a failure is safe because Horae skips events it already stored.
    When the queue is full the oldest events are dropped and counted.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: HoraeClient,
        selection: Selection,
        buffer_size: int,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._client = client
        self._selection = selection
        self._queue: deque[dict[str, Any]] = deque()
        self._buffer_size = buffer_size
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._unsub: Callable[[], None] | None = None
        self._listeners: list[Callable[[], None]] = []
        self.dropped = 0
        self.rejected = 0
        self.sent = 0
        self.last_success: datetime | None = None
        self.last_error: str | None = None

    @property
    def buffered(self) -> int:
        return len(self._queue)

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Be told when the counters change."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @callback
    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    @callback
    def async_start(self) -> None:
        self._unsub = self._hass.bus.async_listen(
            EVENT_STATE_CHANGED, self._on_state_changed, event_filter=self._wanted
        )
        self._task = self._entry.async_create_background_task(self._hass, self._run(), "horae forwarder")

    async def async_stop(self) -> None:
        """Stop listening and make one last attempt to empty the queue."""
        if self._unsub:
            self._unsub()
            self._unsub = None
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        try:
            async with asyncio.timeout(10):
                while self._queue:
                    await self._send_front()
        except (HoraeAuthError, HoraeConnectionError, HoraeForbiddenError, TimeoutError):
            _LOGGER.warning("%d events could not be delivered to Horae before stopping", len(self._queue))

    @callback
    def _wanted(self, data: EventStateChangedData) -> bool:
        return data["new_state"] is not None and self._selection.selected(data["entity_id"])

    @callback
    def _on_state_changed(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if new is None or same_meaning(event.data["old_state"], new):
            return
        self.async_enqueue(state_to_event(new))

    @callback
    def async_enqueue(self, event: dict[str, Any]) -> None:
        self._queue.append(event)
        if len(self._queue) > self._buffer_size:
            self._queue.popleft()
            self.dropped += 1
            if self.dropped == 1 or self.dropped % 1000 == 0:
                _LOGGER.warning("The buffer for Horae is full; %d events dropped so far", self.dropped)
        if len(self._queue) >= FLUSH_SIZE:
            self._wake.set()

    async def _run(self) -> None:
        backoff = BACKOFF_MIN
        while True:
            self._wake.clear()
            try:
                async with asyncio.timeout(FLUSH_INTERVAL):
                    await self._wake.wait()
            except TimeoutError:
                pass
            try:
                while self._queue:
                    await self._send_front()
                    self.last_error = None
                    backoff = BACKOFF_MIN
                    self._notify()
            except HoraeAuthError:
                self.last_error = "bearer token refused"
                self._entry.async_start_reauth(self._hass)
                self._notify()
                await asyncio.sleep(BACKOFF_MAX)
            except HoraeForbiddenError as exc:
                # The token lacks the ingest role. Keep the events: they are
                # fine, and a token with the role may yet be configured.
                if self.last_error is None:
                    _LOGGER.warning("Horae refused events from this token: %s", exc.detail)
                self.last_error = exc.detail
                self._notify()
                await asyncio.sleep(BACKOFF_MAX)
            except HoraeConnectionError as exc:
                if self.last_error is None:
                    _LOGGER.warning("Horae is not accepting events (%s); buffering", exc)
                self.last_error = str(exc)
                self._notify()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)

    async def _send_front(self) -> None:
        """Send the oldest chunk and remove it once acknowledged."""
        chunk = [self._queue[i] for i in range(min(SEND_CHUNK, len(self._queue)))]
        stored = await self._send(chunk)
        # The queue may have overflowed during the request, dropping some of
        # the chunk from the left; remove only what is still there.
        ids = {id(e) for e in chunk}
        gone = sum(1 for e in list(self._queue)[: len(chunk)] if id(e) in ids)
        for _ in range(gone):
            self._queue.popleft()
        self.sent += stored
        self.last_success = dt_util.utcnow()

    async def _send(self, chunk: list[dict[str, Any]]) -> int:
        """Post a chunk. If Horae rejects it as invalid, narrow down to the
        offending events and discard only those."""
        try:
            await self._client.post_events(chunk)
        except HoraeForbiddenError:
            raise  # about the token, not the events
        except HoraeRequestError as exc:
            if len(chunk) == 1:
                self.rejected += 1
                _LOGGER.warning("Horae rejected an event for %s: %s", chunk[0].get("entity"), exc)
                return 0
            half = len(chunk) // 2
            return await self._send(chunk[:half]) + await self._send(chunk[half:])
        return len(chunk)
