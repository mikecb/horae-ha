"""Loads recorder history into Horae through POST /v1/backfill.

Older history comes from long-term statistics, the rest from full-resolution
states. A measurement's hourly mean, minimum and maximum go to POST
/v1/summaries, which Horae keeps for years in its hourly and daily tiers; a
meter's hourly reading goes as an event. Progress is saved after every window,
so a back-fill resumes where it stopped after a restart. Resuming may resend a
window; Horae skips repeated events and replaces repeated summaries.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import HoraeAuthError, HoraeClient, HoraeConnectionError, HoraeRequestError
from .const import (
    BACKFILL_CHUNK,
    BACKFILL_STATISTICS_WINDOW_DAYS,
    BACKFILL_WINDOW_HOURS,
    BACKOFF_MAX,
    BACKOFF_MIN,
    SOURCE,
)
from .events import iso, state_to_event
from .selection import Selection

_LOGGER = logging.getLogger(__name__)


class Backfill:
    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: HoraeClient, selection: Selection
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._client = client
        self._selection = selection
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"horae.{entry.entry_id}.backfill")
        self._task: asyncio.Task[None] | None = None
        self._listeners: list[Callable[[], None]] = []
        # {"start", "end", "split", "cursor", "status", "sent", "stored", "summaries", "error"}
        self.job: dict[str, Any] | None = None
        # Whether Horae takes summaries. An older server gets them as events.
        self._summaries = True

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def progress(self) -> float | None:
        """Percent of the requested period that has been sent."""
        if not self.job:
            return None
        start, end, cursor = (
            dt_util.parse_datetime(self.job.get(k) or "") for k in ("start", "end", "cursor")
        )
        if start is None or end is None or cursor is None:
            return None
        if end <= start:
            return 100.0  # nothing to send
        return round(min(max(100 * (cursor - start) / (end - start), 0.0), 100.0), 1)

    async def async_load(self) -> None:
        self.job = await self._store.async_load()

    @property
    def ever_ran(self) -> bool:
        return self.job is not None

    @callback
    def async_resume(self) -> None:
        """Carry on with a back-fill that a restart interrupted."""
        if self.job and self.job["status"] == "running" and not self.running:
            self._spawn()

    @callback
    def async_begin(self, days: int) -> None:
        """Start a new back-fill covering the last `days` days."""
        if self.running:
            raise HomeAssistantError("A back-fill is already running")
        if "recorder" not in self._hass.config.components:
            raise HomeAssistantError("The recorder is not set up, so there is no history to send")
        from homeassistant.components.recorder import get_instance

        end = dt_util.utcnow()
        start = end - timedelta(days=days)
        # States older than the recorder keeps have been purged; statistics remain.
        split = max(start, end - timedelta(days=get_instance(self._hass).keep_days))
        self.job = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "split": split.isoformat(),
            "cursor": start.isoformat(),
            "status": "running",
            "sent": 0,
            "stored": 0,
            "summaries": 0,
            "error": None,
        }
        self._spawn()

    def _spawn(self) -> None:
        self._task = self._entry.async_create_background_task(self._hass, self._run(), "horae backfill")

    async def async_stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self.job:
            await self._store.async_save(self.job)

    def _checkpoint(self) -> None:
        self._store.async_delay_save(lambda: self.job, 10)
        for listener in list(self._listeners):
            listener()

    async def _run(self) -> None:
        job = self.job
        assert job is not None
        from homeassistant.components.recorder import get_instance

        recorder = get_instance(self._hass)
        start, end, split, cursor = (
            dt_util.parse_datetime(job[k]) for k in ("start", "end", "split", "cursor")
        )
        entity_ids = self._selection.entity_ids()
        _LOGGER.info(
            "Back-filling %d entities to Horae from %s (resuming at %s)",
            len(entity_ids),
            start,
            cursor,
        )
        try:
            while cursor < end and entity_ids:
                if cursor < split:
                    upto = min(cursor + timedelta(days=BACKFILL_STATISTICS_WINDOW_DAYS), split)
                    resolution = "statistics"
                    summaries, events = await recorder.async_add_executor_job(
                        _read_statistics, self._hass, cursor, upto, entity_ids
                    )
                    for i in range(0, len(summaries), BACKFILL_CHUNK):
                        chunk = summaries[i : i + BACKFILL_CHUNK]
                        if not (self._summaries and await self._post_summaries(chunk)):
                            events.extend(_as_events(chunk))
                    events.sort(key=lambda e: e["time"])
                else:
                    upto = min(cursor + timedelta(hours=BACKFILL_WINDOW_HOURS), end)
                    resolution = "state"
                    events = await recorder.async_add_executor_job(
                        _read_states, self._hass, cursor, upto, entity_ids
                    )
                for i in range(0, len(events), BACKFILL_CHUNK):
                    result = await self._post(events[i : i + BACKFILL_CHUNK], resolution)
                    job["sent"] += result.get("accepted", 0)
                    job["stored"] += result.get("stored", 0)
                cursor = upto
                job["cursor"] = cursor.isoformat()
                self._checkpoint()
                await asyncio.sleep(0)  # let other work in between windows
            job["cursor"] = job["end"]
            job["status"] = "done"
            _LOGGER.info("Back-fill to Horae finished: %d events sent", job["sent"])
        except HoraeAuthError:
            job["error"] = "bearer token refused"
            self._entry.async_start_reauth(self._hass)
        except HoraeRequestError as exc:
            job["status"], job["error"] = "failed", str(exc)
            _LOGGER.error("Back-fill to Horae failed: %s", exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - recorded, and shown on the sensor
            job["status"], job["error"] = "failed", f"{type(exc).__name__}: {exc}"
            _LOGGER.exception("Back-fill to Horae failed")
        self._checkpoint()

    async def _post_summaries(self, summaries: list[dict[str, Any]]) -> bool:
        """Send one chunk of summaries, waiting out an outage. False if the
        server is too old to take them, so they go as events instead."""
        backoff = BACKOFF_MIN
        while True:
            try:
                result = await self._client.post_summaries(
                    [{k: v for k, v in s.items() if k != "unit"} for s in summaries]
                )
            except HoraeConnectionError as exc:
                self.job["error"] = str(exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
            except HoraeRequestError as exc:
                if exc.status not in (404, 405):
                    raise
                _LOGGER.info("Horae takes no summaries yet; sending statistics as events")
                self._summaries = False
                return False
            else:
                self.job["error"] = None
                self.job["summaries"] = self.job.get("summaries", 0) + result.get("stored", 0)
                return True

    async def _post(self, events: list[dict[str, Any]], resolution: str) -> dict[str, Any]:
        """Send one chunk, waiting out an outage for as long as it lasts."""
        backoff = BACKOFF_MIN
        while True:
            try:
                result = await self._client.post_backfill(events, resolution)
            except HoraeConnectionError as exc:
                self.job["error"] = str(exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
            else:
                self.job["error"] = None
                return result


def _read_states(
    hass: HomeAssistant, start: datetime, end: datetime, entity_ids: list[str]
) -> list[dict[str, Any]]:
    """Full-resolution states in [start, end), oldest first. Runs in the recorder's executor."""
    from homeassistant.components.recorder import history

    found = history.get_significant_states(
        hass,
        start,
        end,
        entity_ids,
        include_start_time_state=False,
        significant_changes_only=False,
    )
    events = [
        state_to_event(state)
        for states in found.values()
        for state in states
        if isinstance(state, State) and start <= state.last_updated < end
    ]
    events.sort(key=lambda e: e["time"])
    return events


def _read_statistics(
    hass: HomeAssistant, start: datetime, end: datetime, entity_ids: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Hourly long-term statistics in [start, end): summaries of measurements,
    and events for meters, each oldest first."""
    from homeassistant.components.recorder import statistics

    rows_by_id = statistics.statistics_during_period(
        hass, start, end, set(entity_ids), "hour", None, {"mean", "min", "max", "state"}
    )
    if not rows_by_id:
        return [], []
    units = {
        statistic_id: meta.get("unit_of_measurement")
        for statistic_id, (_, meta) in statistics.get_metadata(hass, statistic_ids=set(rows_by_id)).items()
    }
    summaries: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    for statistic_id, rows in rows_by_id.items():
        for row in rows:
            # Measurements have an hourly mean, minimum and maximum: a summary.
            if (mean := row.get("mean")) is not None:
                summary: dict[str, Any] = {
                    "series": f"reading:{statistic_id}",
                    "start": iso(dt_util.utc_from_timestamp(row["start"])),
                    "mean": mean,
                }
                low, high = row.get("min"), row.get("max")
                if low is not None and high is not None and low <= mean <= high:
                    summary["min"], summary["max"] = low, high
                if unit := units.get(statistic_id):
                    summary["unit"] = unit  # dropped before sending; kept for the fallback
                summaries.append(summary)
                continue
            # Meters have the reading at the hour's end, sent as an event.
            which = "state"
            if (value := row.get(which)) is None:
                continue
            event: dict[str, Any] = {
                "time": iso(dt_util.utc_from_timestamp(row["start"])),
                "source": SOURCE,
                "entity": statistic_id,
                "value": value,
                "attributes": {"statistic": which, "period": "hour"},
            }
            if unit := units.get(statistic_id):
                event["unit"] = unit
            events.append(event)
    summaries.sort(key=lambda s: s["start"])
    events.sort(key=lambda e: e["time"])
    return summaries, events


def _as_events(summaries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Summaries as the events an older Horae takes: the hourly mean as a reading."""
    events = []
    for s in summaries:
        event: dict[str, Any] = {
            "time": s["start"],
            "source": SOURCE,
            "entity": s["series"].removeprefix("reading:"),
            "value": s["mean"],
            "attributes": {"statistic": "mean", "period": "hour"},
        }
        if "unit" in s:
            event["unit"] = s["unit"]
        events.append(event)
    return events
