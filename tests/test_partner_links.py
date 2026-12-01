import httpx
import pytest

from flypingavia.config import Settings
from flypingavia.services.partner_links import PartnerLinks, ordinary_url

URL = "https://www.aviasales.ru/search?origin_iata=OVB&destination_iata=AER&adults=2&children=1&marker=old"
DIRECT = ordinary_url(URL)


def settings(**overrides):
    values = dict(partner_links_enabled=True, partner_links_token="test-token",
                  partner_project_id=123, partner_marker=456,
                  partner_ad_disclosure="Реклама. Test advertiser")
    values.update(overrides)
    return Settings(**values)


@pytest.mark.asyncio
async def test_disabled_never_calls_api():
    assert await PartnerLinks(settings(partner_links_enabled=False)).resolve(URL, channel="flyping_alert") == (DIRECT, "")


@pytest.mark.asyncio
async def test_success_and_cache(monkeypatch):
    calls = []
    url = "https://aviasales.tpo.lv/test?erid=abc"
    def handler(request):
        import json
        body = json.loads(request.content)
        calls.append(body)
        assert request.headers["X-Access-Token"] == "test-token"
        assert body["links"] == [{"url": DIRECT, "sub_id": "flyping_alert"}]
        return httpx.Response(200, json={"code": "success", "result": {
            "trs": 123, "marker": 456, "links": [{"url": DIRECT, "code": "success",
            "campaign_id": 100, "partner_url": url}]}})
    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(handler), **kw))
    service = PartnerLinks(settings())
    for _ in range(2):
        assert await service.resolve(URL, channel="flyping_alert") == (url, "Реклама. Test advertiser")
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("partner_url", ["https://aviasales.tpo.lv/test", "https://example.com/?erid=abc"])
async def test_invalid_partner_link_falls_back(monkeypatch, partner_url):
    def handler(request):
        return httpx.Response(200, json={"code": "success", "result": {
            "trs": 123, "marker": 456, "links": [{"url": DIRECT, "code": "success",
            "campaign_id": 100, "partner_url": partner_url}]}})
    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(handler), **kw))
    assert await PartnerLinks(settings()).resolve(URL, channel="flyping_alert") == (DIRECT, "")


@pytest.mark.asyncio
async def test_failure_falls_back(monkeypatch):
    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(lambda request: httpx.Response(429)), **kw))
    assert await PartnerLinks(settings()).resolve(URL, channel="flyping_alert") == (DIRECT, "")


def test_disclosure_escaped():
    assert PartnerLinks.append_disclosure("Text", "Реклама. A & B") == "Text\n\nРеклама. A &amp; B"
