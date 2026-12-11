import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

import app as goldlens
from app import SOURCES, extract_dhan_rate, extract_digital_gold, extract_tanishq_rate, fetch_rate, parse_rate


DIGITAL_HTML = """
<div class="arbitrary-generated-class">
  <div><p>Live Buy Price</p></div>
  <div><strong><span>GOLD &nbsp;</span><span>₹13,067.02/</span><span>g</span></strong>
       <span>+3% GST applicable</span></div>
</div>
"""


def run_fetch(name, handler):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetch_rate(client, name, SOURCES[name])
    return asyncio.run(run())


def test_parse_rate():
    assert parse_rate("₹12,516.50") == 12516.5
    assert parse_rate("missing") is None


def test_tanishq_embedded_24k_rate():
    html = '<td data-goldrate18kt="9421" data-goldrate22kt="11515" data-goldrate24kt="12562">11515</td>'
    assert extract_tanishq_rate(html) == 12562


def test_tanishq_access_denied(monkeypatch):
    async def call_inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(goldlens.asyncio, "to_thread", call_inline)
    monkeypatch.setattr(goldlens.browser_requests, "get", lambda *args, **kwargs: SimpleNamespace(
        status_code=403, text="<title>Access Blocked</title>",
    ))
    result = run_fetch("Tanishq", lambda request: pytest.fail("Unexpected HTTP request"))
    assert result.status == "unavailable"
    assert result.rate is None
    assert result.purity == "24K"
    assert result.error == "Tanishq denied access to its rate page (HTTP 403)."


def test_dhan_next_data_rate():
    payload = {"props": {"pageProps": {"snapshotTimestamp": 1795113000000, "apiData": {"data": [
        {"city": "mumbai", "timestamp": 1795113000000, "close": 12275.7},
        {"city": "delhi", "timestamp": 1795113000000, "close": 12295.3},
    ]}}}}
    html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'
    rate, published = extract_dhan_rate(html)
    assert rate == 12295.3
    assert published == "2026-11-19T18:30:00+00:00"


def test_caratlane_html_rate():
    html = '<script>"goldRateDetails":{"rate_24kt":12707,"rate_22kt":11648}</script>'
    result = run_fetch("CaratLane", lambda request: httpx.Response(200, request=request, text=html))
    assert result.rate == 12707
    assert result.purity == "24K"


def test_candere_html_rate():
    html = '<p id="goldPrice24k" data-rate="12516">₹12,516</p>'
    result = run_fetch("Candere by Kalyan", lambda request: httpx.Response(200, request=request, text=html))
    assert result.rate == 12516
    assert result.scope == "Mumbai"


def test_png_html_rate():
    html = '<li>24K Gold <span class="price" style="color:black">₹12357</span></li>'
    result = run_fetch("PNG Jewellers", lambda request: httpx.Response(200, request=request, text=html))
    assert result.rate == 12357


def test_indriya_rate_api():
    rates = {"purities": [{"purity": "24KT 999", "data": {"getGoldRate": {"gold_rate": {"today": "12503.86", "last_refreshed": "21 Nov 2026 12:00 PM"}}}}]}
    result = run_fetch("Indriya", lambda request: httpx.Response(200, request=request, json={"ratesJson": json.dumps(rates)}))
    assert result.rate == 12503.86
    assert result.purity == "24K / 999"
    assert result.published_at == "21 Nov 2026 12:00 PM"


def test_malabar_rate_api():
    payload = {"data": {"getMetalRate": {"items": [
        {"entry_date": "2026-11-21", "entry_time": "09:44:10", "purity": "22k", "unit": "G", "rate": "11465.00"},
        {"entry_date": "2026-11-21", "entry_time": "09:44:10", "purity": "24k", "unit": "G", "rate": "12507.00"},
    ]}}}
    result = run_fetch("Malabar Gold & Diamonds", lambda request: httpx.Response(200, request=request, json=payload))
    assert result.rate == 12507
    assert result.published_at == "2026-11-21T09:44:10+05:30"


def test_failed_rate_is_unavailable():
    result = run_fetch("PNG Jewellers", lambda request: httpx.Response(503, request=request))
    assert result.rate is None
    assert result.status == "unavailable"
    assert "503" in result.note


def test_digital_html_quote():
    assert extract_digital_gold(DIGITAL_HTML) == {
        "rate": 13067.02, "gst_percent": 3, "gst_amount": 392.01,
        "total_price": 13459.03, "total_is_estimate": True,
    }
    assert extract_digital_gold(DIGITAL_HTML.replace("+3% GST applicable", "")) == {"rate": 13067.02}


@pytest.mark.parametrize("price", ["₹0/", "₹13,067.02/kg", "₹13,067.02/10"])
def test_digital_html_rejects_placeholders_and_other_units(price):
    with pytest.raises(ValueError):
        extract_digital_gold(DIGITAL_HTML.replace("₹13,067.02/", price))


def test_digital_buy_quote_uses_provider_total():
    def handler(request):
        assert request.method == "POST"
        assert json.loads(request.content) == {"currencyPair": "XAU/INR", "type": "BUY"}
        return httpx.Response(200, json={
            "currencyPair": "XAU/INR", "type": "BUY", "quantity": "1.0000",
            "preTaxAmount": "13070.50", "taxAmount": "392.12", "totalAmount": "13462.62",
            "taxType": "CGST/SGST", "tax1Perc": "1.50", "tax2Perc": "1.50",
        })

    quote = run_fetch("MMTC-PAMP", handler)
    assert quote.last_success_at == quote.fetched_at
    assert quote.price_type == "digital_purchase"
    assert quote.purity == "24K / 999.9"
    assert quote.gst_percent == 3
    assert quote.total_price == 13462.62
    assert not quote.total_is_estimate


def test_digital_buy_quote_uses_html_fallback_and_reports_failure():
    def handler(request):
        return (httpx.Response(503) if request.method == "POST"
                else httpx.Response(200, text=DIGITAL_HTML))

    quote = run_fetch("MMTC-PAMP", handler)
    assert quote.total_price == 13459.03
    assert quote.total_is_estimate

    failed = run_fetch("MMTC-PAMP", lambda request: httpx.Response(503))
    assert failed.status == "unavailable"
    assert "Quote API: HTTP 503" in failed.error
    assert "Page fallback: HTTP 503" in failed.error


def test_city_filter_and_failed_provider_history(monkeypatch):
    from collections import deque

    original_fetch = goldlens.fetch_rate
    success = True

    async def fake_fetch(client, name, cfg):
        def handler(request):
            if request.method == "POST":
                return httpx.Response(503)
            if name == "MMTC-PAMP":
                return httpx.Response(200, text=DIGITAL_HTML)
            if name == "Candere by Kalyan" and success:
                return httpx.Response(200, text='<p id="goldPrice24k" data-rate="12516">')
            return httpx.Response(503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
            return await original_fetch(mock_client, name, cfg)

    monkeypatch.setattr(goldlens, "SOURCES", {name: SOURCES[name] for name in (
        "Candere by Kalyan", "Dhan", "MMTC-PAMP",
    )})
    monkeypatch.setattr(goldlens, "fetch_rate", fake_fetch)
    monkeypatch.setattr(goldlens, "cache", {})
    monkeypatch.setattr(goldlens, "last_success", {})
    monkeypatch.setattr(goldlens, "history", deque(maxlen=100))

    async def check():
        nonlocal success
        transport = httpx.ASGITransport(app=goldlens.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first = (await client.get("/api/rates?city=mumbai")).json()
            timestamp = first["rates"][0]["last_success_at"]
            assert timestamp
            assert first["rates"][0]["total_price"] is None
            assert len(first["reference_rates"]) == len(first["digital_quotes"]) == 1
            assert first["physical_quotes"] == []
            success = False
            assert (await client.get("/api/rates")).json()["rates"][0]["last_success_at"] == timestamp
            fresh = (await client.get("/api/rates?refresh=true")).json()
            candere = next(row for row in fresh["failed_sources"] if row["city"] == "Mumbai")
            assert candere["rate"] is None
            assert candere["last_success_at"] == timestamp
            assert len((await client.get("/api/history")).json()["snapshots"]) == 2

    asyncio.run(check())
