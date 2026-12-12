"""Client for Horae's HTTP API. The integration meets Horae only here."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import aiohttp
from homeassistant.helpers.json import json_dumps

from .const import PERSON_HEADER

TIMEOUT = aiohttp.ClientTimeout(total=30)
INGEST_TIMEOUT = aiohttp.ClientTimeout(total=120)


class HoraeError(Exception):
    """Base error."""


class HoraeConnectionError(HoraeError):
    """Horae could not be reached, or answered with a server error."""


class HoraeAuthError(HoraeError):
    """The bearer token was refused."""


class HoraeRequestError(HoraeError):
    """Horae refused the request itself; sending it again will not help."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.detail = message


class HoraeForbiddenError(HoraeRequestError):
    """The token is valid but lacks the role this request needs."""


def _refusal(status: int, text: str) -> HoraeRequestError:
    """The error for a 4xx answer, with Horae's own explanation when it gave one."""
    try:
        detail = json.loads(text).get("detail")
    except (ValueError, AttributeError):
        detail = None
    message = detail if isinstance(detail, str) else text[:500]
    return (HoraeForbiddenError if status == 403 else HoraeRequestError)(status, message)


def normalize_url(url: str) -> str:
    """Strip whitespace, a trailing slash and a trailing /v1."""
    url = url.strip().rstrip("/")
    return url.removesuffix("/v1")


class HoraeClient:
    """Asynchronous client using Home Assistant's shared session."""

    def __init__(self, session: aiohttp.ClientSession, url: str, token: str | None) -> None:
        self._session = session
        self.url = normalize_url(url)
        self._headers = {"Content-Type": "application/json"}
        if token:
            self._headers["Authorization"] = f"Bearer {token}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        params: dict[str, Any] | None = None,
        timeout: aiohttp.ClientTimeout = TIMEOUT,
        person: str | None = None,
    ) -> Any:
        headers = {**self._headers, PERSON_HEADER: person} if person else self._headers
        try:
            async with self._session.request(
                method,
                f"{self.url}/v1{path}",
                data=json_dumps(body) if body is not None else None,
                params=params,
                headers=headers,
                timeout=timeout,
            ) as resp:
                if resp.status == 401:
                    raise HoraeAuthError("bearer token refused")
                if resp.status >= 500 or resp.status in (408, 429):
                    raise HoraeConnectionError(f"HTTP {resp.status}")
                if resp.status >= 400:
                    raise _refusal(resp.status, await resp.text())
                if resp.status == 204:
                    return None
                return await resp.json()
        except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
            raise HoraeConnectionError(f"{type(exc).__name__}: {exc}") from exc

    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "/health")

    async def whoami(self, person: str | None = None) -> dict[str, Any]:
        """The token's name, site and roles, whether it fronts people, and, for
        a person it names, what it may do for them."""
        return await self._request("GET", "/whoami", person=person)

    async def register(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Say what this connector is and what it can carry out. Also the heartbeat."""
        return await self._request("POST", "/connectors", body=spec)

    async def post_events(self, events: list[dict[str, Any]]) -> dict[str, Any]:
        return await self._request("POST", "/events", body={"events": events}, timeout=INGEST_TIMEOUT)

    async def post_backfill(self, events: list[dict[str, Any]], resolution: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/backfill",
            body={"events": events, "resolution": resolution},
            timeout=INGEST_TIMEOUT,
        )

    async def post_summaries(self, summaries: list[dict[str, Any]]) -> dict[str, Any]:
        """Hourly summaries of readings, for the hours Horae has no events for.

        Raises HoraeRequestError(404) if the server is too old to take them."""
        return await self._request(
            "POST",
            "/summaries",
            body={"resolution": "hour", "summaries": summaries},
            timeout=INGEST_TIMEOUT,
        )

    async def add_alias(self, old: str, new: str) -> dict[str, Any]:
        """Say an entity was renamed, so its history in Horae follows it.

        Raises HoraeRequestError(404) if the server is too old to take it."""
        return await self._request("POST", "/aliases", body={"old": old, "new": new})

    async def post_entities(self, entities: list[dict[str, Any]]) -> dict[str, Any]:
        return await self._request("POST", "/entities", body={"entities": entities})

    async def post_relations(self, relations: list[dict[str, Any]]) -> dict[str, Any]:
        return await self._request("POST", "/relations", body={"relations": relations})

    async def delete_relation(self, subject: str, predicate: str, object_: str) -> None:
        try:
            await self._request(
                "DELETE",
                "/relations",
                params={"subject": subject, "predicate": predicate, "object": object_},
            )
        except HoraeRequestError as exc:
            if exc.status != 404:  # already gone
                raise

    async def open_anomalies(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/anomalies", params={"status": "open", "limit": 1000})

    async def open_rival_sets(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/rival-sets", params={"status": "open"})

    async def investigate(self, anomaly_id: int) -> dict[str, Any]:
        return await self._request("POST", f"/anomalies/{anomaly_id}/investigate")

    async def series(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/series")

    async def add_hypothesis(self, set_id: int, hypothesis: dict[str, Any]) -> dict[str, Any]:
        """Offer a hypothesis to a rival set. Horae tests it at once."""
        return await self._request("POST", f"/rival-sets/{set_id}/hypotheses", body=hypothesis)

    async def suggest(self, set_id: int, text: str) -> dict[str, Any]:
        """Offer an idea in words, for Horae to write down as hypotheses."""
        return await self._request("POST", f"/rival-sets/{set_id}/suggestions", body={"text": text})

    # Objectives and recommendations

    async def objectives(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/objectives")

    async def recommendations(self, status: str) -> list[dict[str, Any]]:
        return await self._request("GET", "/recommendations", params={"status": status})

    async def recommendation(self, rec_id: int) -> dict[str, Any]:
        return await self._request("GET", f"/recommendations/{rec_id}")

    # Every call that needs Horae's approve role takes `person`: the Horae
    # person who decided, named when the token fronts people.

    async def decide(
        self, rec_id: int, verb: str, note: str | None = None, *, person: str | None = None
    ) -> dict[str, Any]:
        """Record a decision: accept, reject or done."""
        return await self._request(
            "POST",
            f"/recommendations/{rec_id}/{verb}",
            body={"note": note} if note else None,
            person=person,
        )

    async def report_intervention(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/interventions", body=body)

    # Actions

    async def approve(
        self, rec_id: int, start: str | None = None, *, person: str | None = None
    ) -> dict[str, Any]:
        """Approve a plan. Returns the recommendation and every action it will ask for.

        A schedule is planned again at every step, so approving one names the
        plan that was shown by its start."""
        body = {"start": start} if start else None
        return await self._request("POST", f"/recommendations/{rec_id}/approve", body=body, person=person)

    async def cancel(self, rec_id: int, *, person: str | None = None) -> dict[str, Any]:
        return await self._request("POST", f"/recommendations/{rec_id}/cancel", person=person)

    async def actions(self, *, status: str | None = None, due: bool = False) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"due": "true"} if due else {}
        if status:
            params["status"] = status
        return await self._request("GET", "/actions", params=params)

    async def claim(self, action_id: int) -> dict[str, Any]:
        return await self._request("POST", f"/actions/{action_id}/claim")

    async def report_result(
        self, action_id: int, outcome: str, previous_state: str | None, note: str | None
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/actions/{action_id}/result",
            body={"outcome": outcome, "previous_state": previous_state, "note": note},
        )

    async def halt(self, *, person: str | None = None) -> dict[str, Any]:
        return await self._request("POST", "/actions/halt", person=person)

    async def resume(self, *, person: str | None = None) -> dict[str, Any]:
        return await self._request("POST", "/actions/resume", person=person)

    async def stream(self) -> AsyncIterator[dict[str, str]]:
        """Yield server-sent events from /v1/stream as {"event": ..., "data": ...}.

        Raises HoraeRequestError(404) if the server is too old to have a stream."""
        # Horae sends a keep-alive every 15 seconds, so a minute of silence
        # means the connection is dead.
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=60)
        try:
            async with self._session.get(
                f"{self.url}/v1/stream",
                headers={**self._headers, "Accept": "text/event-stream"},
                timeout=timeout,
            ) as resp:
                if resp.status == 401:
                    raise HoraeAuthError("bearer token refused")
                if resp.status >= 500:
                    raise HoraeConnectionError(f"HTTP {resp.status}")
                if resp.status >= 400:
                    raise HoraeRequestError(resp.status, "no stream")
                event: dict[str, str] = {}
                async for raw in resp.content:
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if not line:
                        if event:
                            yield event
                        event = {}
                    elif not line.startswith(":"):
                        field, _, value = line.partition(":")
                        value = value.removeprefix(" ")
                        if field == "data" and "data" in event:
                            value = f"{event['data']}\n{value}"
                        event[field] = value
        except (TimeoutError, aiohttp.ClientError) as exc:
            raise HoraeConnectionError(f"{type(exc).__name__}: {exc}") from exc
