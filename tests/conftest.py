"""Fixtures: a mocked Horae API and a config entry pointing at it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.horae.const import CONF_TOKEN, CONF_URL, DOMAIN

URL = "http://horae.test:8750"
TOKEN = "s3cret"

HEALTH = {
    "status": "ok",
    "version": "0.1.0",
    "events": {"count": 10, "last_received": None, "seconds_since_last": 4.2},
    "detection": {"enabled": True, "forecast_server": {"configured": False}},
    "llm": {"backend": "ollama"},
    "syslog": {"enabled": True},
}

ANOMALY = {
    "id": 7,
    "series": "reading:sensor.living_room_temperature",
    "entity": "sensor.living_room_temperature",
    "template_id": None,
    "start": "2026-11-29T10:00:00Z",
    "end": "2026-11-29T10:30:00Z",
    "status": "open",
    "direction": "low",
    "peak_score": 6.1,
    "peak_time": "2026-11-29T10:20:00Z",
    "peak_observed": 16.0,
    "peak_expected": 21.0,
    "model": "baseline",
    "origin": "live",
}


def hypothesis(id_: int, title: str, posterior: float | None, **extra: Any) -> dict[str, Any]:
    return {
        "id": id_,
        "rival_set_id": 3,
        "kind": "cause",
        "title": title,
        "prior": 1.0,
        "source": "statistical",
        "status": "testing",
        "posterior": posterior,
        "basis": "observational",
        "rationale": None,
        "registered_at": "2026-11-29T10:31:00Z",
        "updated": "2026-11-29T10:32:00Z",
        **extra,
    }


RIVAL_SET = {
    "id": 3,
    "title": "Living room colder than forecast",
    "effect": {},
    "anomaly_id": 7,
    "since": "2026-11-01T00:00:00Z",
    "until": None,
    "window_seconds": 3600,
    "stratify": "time_of_day",
    "exclude": [],
    "status": "open",
    "created": "2026-11-29T10:31:00Z",
    "evaluated_at": "2026-11-29T10:32:00Z",
    "notes": [{"source": "llm", "text": "The patio door sensor has been flaky."}],
    "hypotheses": [
        hypothesis(11, "Patio door open", 0.62),
        hypothesis(12, "Coincidence", 0.3, kind="null"),
        hypothesis(13, "A cause nobody has proposed", 0.08, kind="catch_all"),
    ],
    "evidence": {"id": 1, "test": "history", "mode": "observational"},
}


class FakeHorae:
    """Stands in for the server. Tests change its attributes to change its answers."""

    def __init__(self, mocker: AiohttpClientMocker) -> None:
        self.mocker = mocker
        self.down = False
        self.status: int | None = None  # force this status on writes
        self.token = TOKEN
        self.anomalies: list[dict[str, Any]] = []
        self.rival_sets: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.backfills: list[dict[str, Any]] = []
        self.entities: dict[str, dict[str, Any]] = {}
        self.relations: set[tuple[str, str, str]] = set()
        self.investigated: list[int] = []
        self.reject: Callable[[dict[str, Any]], bool] = lambda event: False

        for method, path, handler in (
            ("get", "/v1/health", lambda body: HEALTH),
            ("get", "/v1/anomalies", lambda body: self.anomalies),
            ("get", "/v1/rival-sets", lambda body: self.rival_sets),
            ("post", "/v1/events", self._events),
            ("post", "/v1/backfill", self._backfill),
            ("post", "/v1/entities", self._entities),
            ("post", "/v1/relations", self._relations),
        ):
            mocker.request(method, f"{URL}{path}", side_effect=self._wrap(handler))
        mocker.delete(f"{URL}/v1/relations", side_effect=self._delete_relation)
        mocker.post(f"{URL}/v1/anomalies/7/investigate", side_effect=self._investigate)
        mocker.post(f"{URL}/v1/anomalies/99/investigate", status=404)
        mocker.get(f"{URL}/v1/stream", status=404)

    def _respond(self, method, url, status: int, body: Any = None):
        return AiohttpClientMockResponse(method, url, status=status, json=body)

    def _gate(self, method, url) -> AiohttpClientMockResponse | None:
        # The mocker does not pass headers on; the call it just recorded has them.
        headers = self.mocker.mock_calls[-1][3]
        if self.down:
            raise TimeoutError
        if (headers or {}).get("Authorization") != f"Bearer {self.token}":
            return self._respond(method, url, 401, {"detail": "missing or invalid bearer token"})
        return None

    def _wrap(self, handler):
        async def respond(method, url, data):
            if (refused := self._gate(method, url)) is not None:
                return refused
            if self.status and method.upper() != "GET":
                return self._respond(method, url, self.status, {"detail": "forced"})
            body = json.loads(data) if data else None
            result = handler(body)
            if isinstance(result, AiohttpClientMockResponse):
                return result
            if isinstance(result, int):
                return self._respond(method, url, result, {"detail": "invalid"})
            return self._respond(method, url, 200, result)

        return respond

    def _ingest(self, events, into) -> Any:
        if any(self.reject(e) for e in events):
            return 422
        new = [e for e in events if e not in into]
        into.extend(new)
        return {"accepted": len(events), "stored": len(new), "duplicates": len(events) - len(new)}

    def _events(self, body):
        return self._ingest(body["events"], self.events)

    def _backfill(self, body):
        events = [{**e, "resolution": body["resolution"]} for e in body["events"]]
        return self._ingest(events, self.backfills)

    def _entities(self, body):
        self.entities.update({e["id"]: e for e in body["entities"]})
        return {"count": len(body["entities"])}

    def _relations(self, body):
        self.relations.update((r["subject"], r["predicate"], r["object"]) for r in body["relations"])
        return {"count": len(body["relations"])}

    async def _delete_relation(self, method, url, data):
        if (refused := self._gate(method, url)) is not None:
            return refused
        q = url.query
        self.relations.discard((q["subject"], q["predicate"], q["object"]))
        return self._respond(method, url, 204)

    async def _investigate(self, method, url, data):
        self.investigated.append(7)
        return self._respond(method, url, 200, {"rival_set_id": 3, "llm": "pending"})

    def events_for(self, entity: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e.get("entity") == entity]


@pytest.fixture(autouse=True)
def fast():
    """Shrink the waits so tests need no real time."""
    with (
        patch("custom_components.horae.forwarder.FLUSH_INTERVAL", 0.01),
        patch("custom_components.horae.forwarder.BACKOFF_MIN", 0.01),
        patch("custom_components.horae.forwarder.BACKOFF_MAX", 0.02),
        patch("custom_components.horae.backfill.BACKOFF_MIN", 0.01),
        patch("custom_components.horae.topology.TOPOLOGY_DEBOUNCE", 0.01),
    ):
        yield


@pytest.fixture
def horae(aioclient_mock: AiohttpClientMocker, enable_custom_integrations) -> FakeHorae:
    return FakeHorae(aioclient_mock)


@pytest.fixture
def entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Horae (horae.test:8750)",
        unique_id=URL,
        data={CONF_URL: URL, CONF_TOKEN: TOKEN},
    )
    entry.add_to_hass(hass)
    return entry


async def setup(hass, entry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def wait_for(condition: Callable[[], Any], timeout: float = 5.0) -> None:
    """Wait for a background task to get somewhere."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)
