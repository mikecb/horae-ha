"""Fixtures: a mocked Horae API and a config entry pointing at it."""

from __future__ import annotations

import asyncio
import copy
import json
import re
from collections.abc import Callable
from pathlib import Path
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
VERSION = json.loads(
    (Path(__file__).parent.parent / "custom_components" / "horae" / "manifest.json").read_text()
)["version"]
TOKEN = "s3cret"

HEALTH = {
    "status": "ok",
    "version": "0.1.0",
    "events": {"count": 10, "last_received": None, "seconds_since_last": 4.2},
    "detection": {"enabled": True, "forecast_server": {"configured": False}},
    "llm": {"backend": "ollama"},
    "actions": {"mode": "approve", "halted": False, "in_progress": 0},
    "objectives": {"ok": 1, "at_risk": 1, "breached": 0, "unknown": 0},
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


RECOMMENDATION = {
    "id": 21, "rival_set_id": 3, "hypothesis_id": 11, "kind": "test",
    "title": "Test whether Attic fan is a cause",
    "reason": "“Attic fan on” stands at 62% from watching alone.",
    "plan": {"steps": "Switch it on or off. Hold it on for 3 windows.", "windows_held": 3,
             "windows_not_held": 3, "window_seconds": 3600},
    "lever": "hvac/switchable", "effort": 1, "risk": "low", "expected_information_bits": 0.71,
    "chance_decisive": 0.8, "score": 0.35, "executable": True, "status": "open",
    "effects": [{"objective_id": 5, "name": "Hall comfort", "kind": "slo", "status": "ok",
                 "unit": "seconds outside its bounds", "horizon_seconds": 604800, "change": 5400.0,
                 "normalized": -0.18}],
    "created": "2026-11-29T10:33:00Z", "updated": "2026-11-29T10:33:00Z",
}  # fmt: skip

OBJECTIVES = [
    {"id": 5, "name": "Hall comfort", "kind": "slo", "importance": "comfort",
     "series": "reading:sensor.hall_temperature", "unit": None, "created": "2026-11-01T00:00:00Z",
     "status": {"status": "at_risk", "remaining_share": 0.4, "remaining_seconds": 12096,
                "burn_rate_1h": 3.0, "burn_rate_6h": 2.1}},
    {"id": 6, "name": "Heating energy", "kind": "budget", "importance": "efficiency",
     "series": "reading:sensor.hvac_power", "unit": "kWh", "created": "2026-11-01T00:00:00Z",
     "status": {"status": "ok", "spent": 412.5, "cap": 900, "remaining": 487.5,
                "remaining_share": 0.54, "projected": 880.0}},
]  # fmt: skip


def action(id_: int, kind: str, state: str, status: str = "approved", entity: str = "fan.attic"):
    return {
        "id": id_, "recommendation_id": 21, "rival_set_id": 3, "hypothesis_id": 11,
        "lever": "hvac/switchable", "kind": kind, "entity": entity,
        "operation": {"operation": "set_state", "entity": entity, "state": state},
        "not_before": "2026-11-29T11:00:00+00:00", "status": status, "created": "2026-11-29T10:40:00Z",
    }  # fmt: skip


ROLES = ("read", "ingest", "propose", "execute", "approve")


def needed_role(method: str, parts: list[str]) -> tuple[str, ...]:
    """As the real server: reading needs read, and every write its own role."""
    if method == "GET":
        return ("read",)
    match parts:
        case ["connectors"]:
            return ("ingest", "execute")
        case ["events" | "backfill" | "entities" | "relations" | "summaries" | "aliases"]:
            return ("ingest",)
        case (
            ["anomalies", _, "investigate"]
            | ["interventions"]
            | ["rival-sets", _, "hypotheses" | "suggestions"]
        ):
            return ("propose",)
        case ["actions", _, "claim" | "result"]:
            return ("execute",)
    return ("approve",)


SCHEDULE = {
    "id": 31, "rival_set_id": 0, "hypothesis_id": None, "kind": "schedule",
    "title": "Schedule switch.heater for the next 12 hours",
    "reason": "Keeps Hall comfort inside its bounds for 2 more hours.",
    "plan": {
        "world_model_id": 1, "model": "linear", "start": "2026-11-29T12:00:00+00:00", "step_seconds": 900,
        "levers": [{"entity": "switch.heater", "on": "on", "off": "off", "lever": "physical/switchable"}],
        "before": ["off"], "schedule": [[0], [1], [1], [0]],
        "steps": [{"at": "2026-11-29T12:15:00+00:00", "entity": "switch.heater", "state": "on"},
                  {"at": "2026-11-29T12:45:00+00:00", "entity": "switch.heater", "state": "off"}],
        "predicted": {"reading:sensor.hall_temperature": {"mean": [19.0, 19.5, 20.0, 20.5],
                                                          "low": [18.5, 19.0, 19.5, 20.0],
                                                          "high": [19.5, 20.0, 20.5, 21.0]}},
        "if_left": {"reading:sensor.hall_temperature": [19.0, 18.8, 18.6, 18.4]},
    },
    "lever": "physical/switchable", "effort": 1, "risk": None, "expected_information_bits": None,
    "chance_decisive": None, "score": 10.5, "executable": True, "status": "open",
    "effects": [{"objective_id": 5, "name": "Hall comfort", "kind": "slo", "status": "at_risk",
                 "unit": "seconds outside its bounds", "horizon_seconds": 43200, "change": -7200.0}],
    "created": "2026-11-29T11:59:00Z", "updated": "2026-11-29T11:59:00Z",
}  # fmt: skip


class FakeHorae:
    """Stands in for the server, state and all. Tests change its attributes to
    change its answers, and read them to see what the integration did."""

    def __init__(self, mocker: AiohttpClientMocker) -> None:
        self.mocker = mocker
        self.down = False
        self.status: int | None = None  # force this status on writes
        self.token = TOKEN
        self.old = False  # an older server, without the newer endpoints
        self.roles: set[str] = set(ROLES)
        # A token that fronts people approves only by naming one of `people`
        # (name: roles) in X-Horae-Person, as the real server's Access.acting.
        self.fronts = False
        self.people: dict[str, set[str]] = {}
        self.decided_by: list[tuple[str, str | None]] = []  # (path, person) of each approving call
        self.connector: dict[str, Any] | None = None  # what the integration registered
        self.registrations = 0
        # As the real server, claims are refused for what was not registered.
        # Turned off to test the integration's own allow-list on its own.
        self.check_claims = True
        self.approvals: list[dict[str, Any] | None] = []
        self.health = copy.deepcopy(HEALTH)
        self.anomalies: list[dict[str, Any]] = []
        self.rival_sets: list[dict[str, Any]] = []
        self.objectives: list[dict[str, Any]] = []
        self.recommendations: dict[int, dict[str, Any]] = {}
        self.actions: dict[int, dict[str, Any]] = {}
        self.plan: list[dict[str, Any]] = []  # the actions approving creates
        self.interventions: list[dict[str, Any]] = []
        self.results: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.backfills: list[dict[str, Any]] = []
        self.summaries: list[dict[str, Any]] = []
        self.aliases: dict[str, str] = {}  # old id: the id it goes by now
        self.entities: dict[str, dict[str, Any]] = {}
        self.relations: set[tuple[str, str, str]] = set()
        self.investigated: list[int] = []
        self.series = [
            {"id": "reading:sensor.outdoor_temperature", "events": 100},
            {"id": "template:4", "events": 9},
        ]
        self.hypotheses: list[dict[str, Any]] = []  # offered to rival sets
        self.suggestions: list[dict[str, Any]] = []
        self.stream: bytes | None = None  # what /v1/stream sends before closing
        self.reject: Callable[[dict[str, Any]], bool] = lambda event: False
        for method in ("get", "post", "delete"):
            mocker.request(method, re.compile(f"^{URL}/v1/"), side_effect=self._route)

    def _respond(self, method, url, status: int, body: Any = None):
        return AiohttpClientMockResponse(method, url, status=status, json=body)

    async def _route(self, method, url, data):
        # The mocker does not pass headers on; the call it just recorded has them.
        headers = self.mocker.mock_calls[-1][3]
        method, path, q = method.upper(), url.path.removeprefix("/v1"), url.query
        if self.down:
            raise TimeoutError
        if (headers or {}).get("Authorization") != f"Bearer {self.token}":
            return self._respond(method, url, 401, {"detail": "missing or invalid bearer token"})
        if self.status and method != "GET":
            return self._respond(method, url, self.status, {"detail": "forced"})
        if path == "/stream":
            if self.stream is None:
                return self._respond(method, url, 404)
            return AiohttpClientMockResponse(method, url, status=200, response=self.stream)
        body = json.loads(data) if data else None
        named = (headers or {}).get("X-Horae-Person")
        roles = set(self.roles)
        if named is not None:
            if not self.fronts:
                return self._respond(
                    method, url, 403, {"detail": "only a client that fronts people may name one"}
                )
            if named not in self.people:
                return self._respond(method, url, 403, {"detail": f"no person {named!r} is declared"})
            roles &= self.people[named]
        elif self.fronts:
            roles.discard("approve")
        self._acting = (roles, named)
        needed = set(needed_role(method, path.strip("/").split("/")))
        if not self.old and not needed & roles:
            return self._respond(method, url, 403, {"detail": "this token lacks the role"})
        if needed == {"approve"} and method != "GET":
            self.decided_by.append((path, named))
        try:
            result = self._handle(method, path, q, body)
        except KeyError:
            return self._respond(method, url, 404, {"detail": "not found"})
        except Conflict as exc:
            return self._respond(method, url, 409, {"detail": str(exc)})
        except Refused as exc:
            return self._respond(method, url, 422, {"detail": str(exc)})
        except StopIteration:
            return self._respond(method, url, 404, {"detail": "no such rival set"})
        if isinstance(result, int):
            return self._respond(method, url, result, {"detail": "invalid"} if result >= 400 else None)
        return self._respond(method, url, 200, result)

    def _handle(self, method: str, path: str, q, body) -> Any:
        parts = path.strip("/").split("/")
        match (method, *parts):
            case ("GET", "health"):
                return self.health
            case ("GET", "anomalies"):
                return self.anomalies
            case ("GET", "rival-sets"):
                return self.rival_sets
            case ("POST", "events"):
                return self._ingest(body["events"], self.events)
            case ("POST", "backfill"):
                events = [{**e, "resolution": body["resolution"]} for e in body["events"]]
                return self._ingest(events, self.backfills)
            case ("POST", "entities"):
                self.entities.update({e["id"]: e for e in body["entities"]})
                return {"count": len(body["entities"])}
            case ("POST", "relations"):
                self.relations.update((r["subject"], r["predicate"], r["object"]) for r in body["relations"])
                return {"count": len(body["relations"])}
            case ("DELETE", "relations"):
                self.relations.discard((q["subject"], q["predicate"], q["object"]))
                return 204
            case ("POST", "anomalies", anomaly_id, "investigate"):
                if int(anomaly_id) != 7:
                    raise KeyError(anomaly_id)
                self.investigated.append(7)
                return {"rival_set_id": 3, "llm": "pending"}
        if self.old:
            raise KeyError(path)
        match (method, *parts):
            case ("GET", "whoami"):
                roles, named = self._acting
                return {
                    "name": f"{named} via ha" if named else "ha",
                    "site": "default",
                    "roles": sorted(roles),
                    "person": named,
                    "fronts": self.fronts,
                }
            case ("POST", "connectors"):
                if body["capabilities"] and "execute" not in self.roles:
                    return 403
                self.connector = body
                self.registrations += 1
                return {"name": "ha", **body, "online": True}
            case ("GET", "objectives"):
                return self.objectives
            case ("POST", "summaries"):
                if body.get("resolution") != "hour" or any(
                    set(s) - SUMMARY_FIELDS for s in body["summaries"]
                ):
                    return 422
                self.summaries.extend(body["summaries"])
                return {"stored": len(body["summaries"]), "skipped": 0}
            case ("POST", "aliases"):
                # As the real server: renames are followed, and a cycle is refused.
                old, new = body["old"], body["new"]
                final = self.aliases.get(new, new)
                if final == old or old in self.aliases:
                    raise Conflict(f"{old!r} cannot be renamed to {new!r}")
                self.aliases = {k: (final if v == old else v) for k, v in self.aliases.items()} | {old: final}
                return {"old": old, "new": final, "events": 0, "summaries": 0}
            case ("GET", "series"):
                return self.series
            case ("POST", "rival-sets", set_id, "hypotheses"):
                found = next(rs for rs in self.rival_sets if rs["id"] == int(set_id))
                condition = body["condition"]
                # As the real server: day length needs the site's location.
                if "daylight_above" in condition and not (self.health.get("calendar") or {}).get(
                    "day_length"
                ):
                    raise Refused("day length and the sun need the site's latitude: set HORAE_LATITUDE")
                self.hypotheses.append({"rival_set_id": int(set_id), **body})
                return found
            case ("POST", "rival-sets", set_id, "suggestions"):
                next(rs for rs in self.rival_sets if rs["id"] == int(set_id))
                self.suggestions.append({"rival_set_id": int(set_id), **body})
                llm = "pending" if (self.health.get("llm") or {}).get("backend") else "not_configured"
                return {
                    "rival_set_id": int(set_id),
                    "note": {"source": "user", "text": body["text"]},
                    "llm": llm,
                }
            case ("GET", "recommendations"):
                # As the real server: approved recommendations cannot be listed.
                if q.get("status", "open") not in ("open", "accepted", "rejected", "done", "withdrawn"):
                    return 422
                return [r for r in self.recommendations.values() if r["status"] == q.get("status", "open")]
            case ("GET", "recommendations", rec_id):
                return self.recommendations[int(rec_id)]
            case ("POST", "recommendations", rec_id, ("accept" | "reject" | "done") as verb):
                rec = self.recommendations[int(rec_id)]
                rec["status"] = {"accept": "accepted", "reject": "rejected", "done": "done"}[verb]
                return rec
            case ("POST", "recommendations", rec_id, "approve"):
                rec = self.recommendations[int(rec_id)]
                self.approvals.append(body)
                if self.health["actions"]["halted"]:
                    raise Conflict("actions are halted")
                if rec["kind"] == "schedule" and (body or {}).get("start") != rec["plan"]["start"]:
                    raise Conflict(f"say which plan is approved by sending its start, {rec['plan']['start']}")
                rec["status"] = "approved"
                self.actions.update({a["id"]: copy.deepcopy(a) for a in self.plan})
                return {"recommendation": rec, "actions": list(self.actions.values())}
            case ("POST", "recommendations", rec_id, "cancel"):
                rec = self.recommendations[int(rec_id)]
                rec["status"] = "cancelled"
                for a in self.actions.values():
                    if a["status"] == "approved":
                        a["status"] = "cancelled"
                return {"recommendation": rec, "actions": list(self.actions.values())}
            case ("POST", "interventions"):
                self.interventions.append(body)
                return {"id": len(self.interventions), "rival_set_id": 3, **body}
            case ("GET", "actions"):
                found = list(self.actions.values())
                if q.get("due") == "true":
                    return [a for a in found if a["status"] == "approved"]
                return [a for a in found if q.get("status") in (None, a["status"])]
            case ("POST", "actions", "halt"):
                self.health["actions"]["halted"] = True
                return {"halted": True, "plans_stopped": 0}
            case ("POST", "actions", "resume"):
                self.health["actions"]["halted"] = False
                return {"halted": False}
            case ("POST", "actions", action_id, "claim"):
                found = self.actions[int(action_id)]
                if self.check_claims and not self._registered(found["entity"]):
                    raise Conflict(f"ha has not registered that it can do this to {found['entity']}")
                if found["status"] != "approved":
                    raise Conflict(f"an action that is {found['status']} cannot be claimed")
                found["status"] = "dispatched"
                return found
            case ("POST", "actions", action_id, "result"):
                found = self.actions[int(action_id)]
                found["status"] = body["outcome"]
                self.results.append({"id": found["id"], **body})
                return found
        raise KeyError(path)

    def _registered(self, entity: str) -> bool:
        caps = (self.connector or {}).get("capabilities", [])
        return any(c["operation"] == "set_state" and entity in c["entities"] for c in caps)

    def _ingest(self, events, into) -> Any:
        if any(self.reject(e) for e in events):
            return 422
        new = [e for e in events if e not in into]
        into.extend(new)
        return {"accepted": len(events), "stored": len(new), "duplicates": len(events) - len(new)}

    def events_for(self, entity: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e.get("entity") == entity]


SUMMARY_FIELDS = {"series", "start", "mean", "min", "max", "count"}


class Conflict(Exception):
    pass


class Refused(Exception):
    pass


@pytest.fixture(autouse=True)
def fast():
    """Shrink the waits so tests need no real time."""
    with (
        patch("custom_components.horae.forwarder.FLUSH_INTERVAL", 0.01),
        patch("custom_components.horae.forwarder.BACKOFF_MIN", 0.01),
        patch("custom_components.horae.forwarder.BACKOFF_MAX", 0.02),
        patch("custom_components.horae.backfill.BACKOFF_MIN", 0.01),
        patch("custom_components.horae.aliases.BACKOFF_MIN", 0.01),
        patch("custom_components.horae.aliases.ALIAS_RETRY_ABSENT", 0.05),
        patch("custom_components.horae.topology.TOPOLOGY_DEBOUNCE", 0.01),
        patch("custom_components.horae.actions.ACTION_POLL_INTERVAL", 0.02),
        patch("custom_components.horae.coordinator.STREAM_RETRY_MIN", 30),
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
