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


@pytest.mark.asyncio
async def test_expanded_channels_are_opt_in(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("disabled expanded channel must not call API")
    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    service = PartnerLinks(settings())
    for channel in ("flyping_bot", "flyping_manual", "flyping_created", "flyping_miniapp", "flyping_search"):
        assert await service.resolve(URL, channel=channel) == (DIRECT, "")


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["flyping_bot", "flyping_manual", "flyping_created", "flyping_miniapp", "flyping_search"])
async def test_expanded_channel_marked_link(monkeypatch, channel):
    import json
    partner = "https://aviasales.tpo.lv/marked?erid=abc"
    def handler(request):
        body = json.loads(request.content)
        assert body["links"] == [{"url": DIRECT, "sub_id": channel}]
        return httpx.Response(200, json={"code": "success", "result": {
            "trs": 123, "marker": 456, "links": [{"url": DIRECT, "code": "success",
            "campaign_id": 100, "partner_url": partner}]}})
    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(handler), **kw))
    service = PartnerLinks(settings(partner_links_expanded_enabled=True))
    assert await service.resolve(URL, channel=channel) == (partner, "Реклама. Test advertiser")


@pytest.mark.asyncio
async def test_batch_dedup_partial_failure_and_cache(monkeypatch):
    import json
    calls = []
    second = DIRECT.replace("AER", "VOG")
    partner = "https://aviasales.tpo.lv/ok?erid=abc"
    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        assert body["links"] == [
            {"url": DIRECT, "sub_id": "flyping_miniapp"},
            {"url": second, "sub_id": "flyping_miniapp"},
        ]
        return httpx.Response(200, json={"code": "success", "result": {
            "trs": 123, "marker": 456, "links": [
                {"url": second, "code": "failed", "partner_url": ""},
                {"url": DIRECT, "code": "success", "campaign_id": 100, "partner_url": partner},
            ]}})
    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(handler), **kw))
    service = PartnerLinks(settings(partner_links_expanded_enabled=True))
    expected = (partner, "Реклама. Test advertiser")
    assert await service.resolve_many([URL, second, URL], channel="flyping_miniapp") == [
        expected, (second, ""), expected,
    ]
    assert await service.resolve(URL, channel="flyping_miniapp") == expected
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_batch_respects_ten_link_limit(monkeypatch):
    import json
    sizes = []
    def handler(request):
        body = json.loads(request.content)
        sizes.append(len(body["links"]))
        return httpx.Response(200, json={"code": "success", "result": {
            "trs": 123, "marker": 456, "links": [
                {"url": item["url"], "code": "success", "campaign_id": 100,
                 "partner_url": "https://aviasales.tpo.lv/test?erid=abc"}
                for item in body["links"]
            ]}})
    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr("flypingavia.services.partner_links.REQUEST_SPACING", 0)
    service = PartnerLinks(settings(partner_links_expanded_enabled=True))
    urls = [DIRECT + "&fixture=" + str(i) for i in range(23)]
    result = await service.resolve_many(urls, channel="flyping_miniapp")
    assert sizes == [10, 10, 3]
    assert all(disclosure for _, disclosure in result)


@pytest.mark.asyncio
async def test_deadline_preserves_direct_fallback(monkeypatch):
    import asyncio
    service = PartnerLinks(settings(partner_links_expanded_enabled=True))
    async def slow(*args):
        await asyncio.sleep(10)
    monkeypatch.setattr(service, "_request", slow)
    assert await service.resolve_many([URL], channel="flyping_search", budget=0.01) == [(DIRECT, "")]
    assert not service._lock.locked()


def test_miniapp_displays_disclosure_with_marked_links():
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "flypingavia/web/static/app.js").read_text(encoding="utf-8")
    assert "item.partner_tickets_url && item.tickets_ad_disclosure" in js
    assert "escapeHtml(item.tickets_ad_disclosure)" in js
    assert "escapeHtml(ticketHref(q))" in js
    assert "escapeHtml(ticketHref(w))" in js
    assert "ticketDisclosureHtml(q)" in js
    assert "ticketDisclosureHtml(w)" in js
