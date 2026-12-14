"""Marked Travelpayouts links, bounded batching and direct fallback."""
from __future__ import annotations

import asyncio
import logging
from html import escape
from time import monotonic
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from flypingavia.config import Settings

logger = logging.getLogger(__name__)
ENDPOINT = "https://api.travelpayouts.com/links/v1/create"
CHANNELS = frozenset({
    "flyping_alert", "flyping_bot", "flyping_manual", "flyping_created",
    "flyping_miniapp", "flyping_search",
})
MAX_BATCH = 10
CACHE_TTL = 900
REQUEST_SPACING = 0.65
ERROR_COOLDOWN = 30.0


def ordinary_url(url: str) -> str:
    """Preserve search parameters while removing affiliate metadata."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in {"marker", "erid", "trs", "sub_id", "campaign_id"}]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _valid_destination(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc in {
        "www.aviasales.ru", "aviasales.ru",
    }


def _valid_partner_url(url: str) -> bool:
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and parts.netloc == "aviasales.tpo.lv"
        and bool(parse_qs(parts.query).get("erid"))
    )


class PartnerLinks:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._cache: dict[tuple[str, str], tuple[float, str]] = {}
        self._next_request_at = 0.0
        self._retry_after = 0.0
        self._lock = asyncio.Lock()

    def _disclosure(self, channel: str) -> str:
        if channel not in CHANNELS:
            raise ValueError("Unknown affiliate channel")
        s = self.settings
        if not s.partner_links_enabled:
            return ""
        if channel != "flyping_alert" and not s.partner_links_expanded_enabled:
            return ""
        disclosure = s.partner_ad_disclosure.strip()
        if not (
            s.partner_links_token and s.partner_project_id > 0
            and s.partner_marker > 0 and disclosure.startswith("Реклама")
        ):
            return ""
        return disclosure

    async def resolve(
        self, destination: str, *, channel: str
    ) -> tuple[str, str]:
        return (await self.resolve_many([destination], channel=channel))[0]

    async def resolve_many(
        self, destinations: list[str], *, channel: str, budget: float = 4.0
    ) -> list[tuple[str, str]]:
        """Resolve at most ten URLs per request; retain successful partial results.

        The deadline includes lock acquisition, pacing and HTTP I/O.
        """
        direct = [ordinary_url(url) for url in destinations]
        disclosure = self._disclosure(channel)
        if not disclosure or not direct:
            return [(url, "") for url in direct]

        ready: dict[str, str] = {}
        unique = list(dict.fromkeys(url for url in direct if _valid_destination(url)))

        def pending() -> list[str]:
            now = monotonic()
            missing = []
            for url in unique:
                if url in ready:
                    continue
                entry = self._cache.get((url, channel))
                if entry and entry[0] > now:
                    ready[url] = entry[1]
                else:
                    missing.append(url)
            return missing

        async def fill() -> None:
            async with self._lock:
                missing = pending()
                for offset in range(0, len(missing), MAX_BATCH):
                    if monotonic() < self._retry_after:
                        return
                    delay = self._next_request_at - monotonic()
                    if delay > 0:
                        await asyncio.sleep(delay)
                    batch = missing[offset:offset + MAX_BATCH]
                    self._next_request_at = monotonic() + REQUEST_SPACING
                    try:
                        resolved = await self._request(batch, channel)
                    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
                        self._retry_after = monotonic() + ERROR_COOLDOWN
                        logger.warning("Partner link unavailable: %s", type(exc).__name__)
                        return
                    for url, partner in resolved.items():
                        if len(self._cache) >= 512:
                            self._cache.pop(next(iter(self._cache)))
                        self._cache[(url, channel)] = (monotonic() + CACHE_TTL, partner)
                        ready[url] = partner

        if pending() and monotonic() >= self._retry_after:
            try:
                await asyncio.wait_for(fill(), timeout=budget)
            except TimeoutError:
                logger.debug("Partner link resolution budget exhausted")
        return [(ready[url], disclosure) if url in ready else (url, "") for url in direct]

    async def _request(self, batch: list[str], channel: str) -> dict[str, str]:
        s = self.settings
        async with httpx.AsyncClient(timeout=3.0, follow_redirects=False) as client:
            response = await client.post(
                ENDPOINT,
                headers={"X-Access-Token": s.partner_links_token},
                json={
                    "trs": s.partner_project_id, "marker": s.partner_marker,
                    "shorten": True,
                    "links": [{"url": url, "sub_id": channel} for url in batch],
                },
            )
            response.raise_for_status()
            payload = response.json()
        result = payload["result"]
        if (
            payload.get("code") != "success"
            or result.get("trs") != s.partner_project_id
            or result.get("marker") != s.partner_marker
        ):
            raise ValueError("Unexpected partner response")
        items = result["links"]
        if not isinstance(items, list):
            raise ValueError("Unexpected links response")
        expected = set(batch)
        seen: set[str] = set()
        duplicates: set[str] = set()
        resolved: dict[str, str] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            url = item.get("url")
            if not isinstance(url, str) or url not in expected:
                continue
            if url in seen:
                duplicates.add(url)
                continue
            seen.add(url)
            partner = item.get("partner_url")
            if (
                item.get("code") == "success"
                and item.get("campaign_id") == 100
                and isinstance(partner, str)
                and _valid_partner_url(partner)
            ):
                resolved[url] = partner
        for url in duplicates:
            resolved.pop(url, None)
        if len(resolved) != len(batch):
            logger.warning("Partner link response: %s/%s marked links", len(resolved), len(batch))
        if not resolved:
            self._retry_after = monotonic() + ERROR_COOLDOWN
        return resolved

    @staticmethod
    def append_disclosure(text: str, disclosure: str) -> str:
        return text + "\n\n" + escape(disclosure) if disclosure else text
