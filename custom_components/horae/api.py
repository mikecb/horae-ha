"""Client for Horae's HTTP API. The integration meets Horae only here."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import aiohttp

from homeassistant.helpers.json import json_dumps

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
    ) -> Any:
        try:
            async with self._session.request(
                method,
                f"{self.url}/v1{path}",
                data=json_dumps(body) if body is not None else None,
                params=params,
                headers=self._headers,
                timeout=timeout,
            ) as resp:
                if resp.status in (401, 403):
                    raise HoraeAuthError("bearer token refused")
                if resp.status >= 500 or resp.status in (408, 429):
                    raise HoraeConnectionError(f"HTTP {resp.status}")
                if resp.status >= 400:
                    raise HoraeRequestError(resp.status, (await resp.text())[:500])
                if resp.status == 204:
                    return None
                return await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise HoraeConnectionError(f"{type(exc).__name__}: {exc}") from exc

    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "/health")

    async def post_events(self, events: list[dict[str, Any]]) -> dict[str, Any]:
        return await self._request(
            "POST", "/events", body={"events": events}, timeout=INGEST_TIMEOUT
        )

    async def post_backfill(
        self, events: list[dict[str, Any]], resolution: str
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/backfill",
            body={"events": events, "resolution": resolution},
            timeout=INGEST_TIMEOUT,
        )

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

    async def stream(self) -> AsyncIterator[dict[str, str]]:
        """Yield server-sent events from /v1/stream as {"event": ..., "data": ...}.

        Raises HoraeRequestError(404) while the server has no stream."""
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30)
        try:
            async with self._session.get(
                f"{self.url}/v1/stream",
                headers={**self._headers, "Accept": "text/event-stream"},
                timeout=timeout,
            ) as resp:
                if resp.status in (401, 403):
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
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise HoraeConnectionError(f"{type(exc).__name__}: {exc}") from exc
