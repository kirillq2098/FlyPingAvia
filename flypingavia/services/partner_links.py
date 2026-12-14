"""Opt-in Travelpayouts link generation, independent of price data."""
from __future__ import annotations

import logging
from html import escape
from time import monotonic
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from flypingavia.config import Settings

logger = logging.getLogger(__name__)
ENDPOINT = "https://api.travelpayouts.com/links/v1/create"


def ordinary_url(url: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in {"marker", "erid", "trs"}]
    return urlunsplit(parts._replace(query=urlencode(query)))


class PartnerLinks:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._cache: dict[tuple[str, str], tuple[float, str]] = {}
        self._retry_after = 0.0

    async def resolve(self, destination: str, *, channel: str) -> tuple[str, str]:
        """Return a URL and plain-text disclosure; never emit an unmarked affiliate URL."""
        fallback = ordinary_url(destination)
        s = self.settings
        if not s.partner_links_enabled:
            return fallback, ""
        disclosure = s.partner_ad_disclosure.strip()
        if not (s.partner_links_token and s.partner_project_id > 0 and s.partner_marker > 0
                and disclosure.startswith("Реклама")):
            return fallback, ""
        parts = urlsplit(fallback)
        if parts.scheme != "https" or parts.netloc not in {"www.aviasales.ru", "aviasales.ru"}:
            return fallback, ""
        if channel not in {"flyping_alert", "flyping_bot", "flyping_miniapp"}:
            raise ValueError("Unknown affiliate channel")
        key = (fallback, channel)
        now = monotonic()
        entry = self._cache.get(key)
        if entry and entry[0] > now:
            return entry[1], disclosure
        if now < self._retry_after:
            return fallback, ""
        # Avoid a burst of failed calls when the external service is unavailable.
        self._retry_after = now + 0.65
        try:
            async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
                response = await client.post(
                    ENDPOINT,
                    headers={"X-Access-Token": s.partner_links_token},
                    json={"trs": s.partner_project_id, "marker": s.partner_marker,
                          "shorten": True, "links": [{"url": fallback, "sub_id": channel}]},
                )
                response.raise_for_status()
                payload = response.json()
            result = payload["result"]
            if payload.get("code") != "success" or result.get("trs") != s.partner_project_id or result.get("marker") != s.partner_marker:
                raise ValueError("Unexpected partner response")
            item = result["links"][0]
            if item.get("code") != "success" or item.get("url") != fallback or item.get("campaign_id") != 100:
                raise ValueError("Unexpected campaign response")
            partner_url = item["partner_url"]
            parsed = urlsplit(partner_url)
            if parsed.scheme != "https" or parsed.netloc != "aviasales.tpo.lv" or not parse_qs(parsed.query).get("erid"):
                raise ValueError("Missing or invalid advertising identifier")
        except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
            self._retry_after = monotonic() + 30
            logger.warning("Partner link unavailable: %s", type(exc).__name__)
            return fallback, ""
        if len(self._cache) >= 512:
            self._cache.pop(next(iter(self._cache)))
        self._cache[key] = (monotonic() + 900, partner_url)
        return partner_url, disclosure

    @staticmethod
    def append_disclosure(text: str, disclosure: str) -> str:
        return text + "\n\n" + escape(disclosure) if disclosure else text
