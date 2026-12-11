import asyncio
import json
import os
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException, ROUND_HALF_UP
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup
from curl_cffi import requests as browser_requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

app = FastAPI(title="GoldLens — gold rates and purchase quotes", version="4.0.1")

# Purity describes the selected quote. Only include fineness when the
# provider states it for that rate or product.
SOURCES: dict[str, dict[str, Any]] = {
    "Tanishq": {
        "adapter": "tanishq",
        "url": "https://www.tanishq.co.in/gold-rate.html?lang=en_IN",
        "scope": "India",
        "purity": "24K",
    },
    "Dhan": {
        "adapter": "dhan",
        "url": "https://dhan.co/gold-rates/",
        "scope": "Delhi",
        "city": "Delhi",
        "purity": "24K",
    },
    "Malabar Gold & Diamonds": {
        "adapter": "malabar",
        "url": "https://www.malabargoldanddiamonds.com/in/pan-india/en/live-gold-rate.html",
        "api_url": "https://www.malabargoldanddiamonds.com/graphql-magento",
        "scope": "Pan India",
        "purity": "24K",
    },
    "CaratLane": {
        "adapter": "html",
        "url": "https://www.caratlane.com/gold-rate",
        "pattern": r'"goldRateDetails"\s*:\s*\{[^}]*"rate_24kt"\s*:\s*([\d,.]+)',
        "scope": "India default; may vary by city",
        "purity": "24K",
    },
    "Candere by Kalyan": {
        "adapter": "html",
        "url": "https://www.candere.com/gold-rate-today/mumbai",
        "pattern": r'id="goldPrice24k"\s+data-rate="([\d,.]+)"',
        "scope": "Mumbai",
        "city": "Mumbai",
        "purity": "24K",
    },
    "Indriya": {
        "adapter": "indriya",
        "url": "https://www.indriya.com/gold-rate-today",
        "api_url": "https://www.indriya.com/content/noveljewels/in/en/gold-rate-today/jcr:content/root/container/container/container_copy_copy__1497933197/chartcomponent.goldChart.json",
        "scope": "Published store rate",
        "purity": "24K / 999",
    },
    "PNG Jewellers": {
        "adapter": "html",
        "url": "https://www.pngjewellers.com/",
        "pattern": r'24K Gold\s*<span[^>]*class="price"[^>]*>\s*₹\s*([\d,.]+)',
        "scope": "Online metal rate",
        "purity": "24K",
    },
    "MMTC-PAMP": {
        "adapter": "mmtc",
        "url": "https://www.mmtcpamp.com/",
        "api_url": "https://www.mmtcpamp.com/api/getQuote",
        "scope": "India online",
        "price_type": "digital_purchase",
        # MMTC-PAMP specifies 999.9 for digital gold in its first-timer's guide.
        "purity": "24K / 999.9",
    },
}


class GoldRate(BaseModel):
    jeweller: str
    rate: float | None = None
    purity: str | None = None
    unit: str = "per gram"
    scope: str
    status: str
    source_url: str
    fetched_at: str
    published_at: str | None = None
    city: str | None = None
    price_type: str = "reference"
    error: str | None = None
    last_success_at: str | None = None
    gst_percent: float | None = None
    gst_amount: float | None = None
    total_price: float | None = None
    total_is_estimate: bool = False
    note: str = "Published gold rate only; jewellery price, making charges, GST, and other fees are excluded."


cache: dict[str, Any] = {}
cache_at = 0.0
cache_lock = asyncio.Lock()
last_success: dict[str, str] = {}
history: deque[dict[str, Any]] = deque(maxlen=100)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def cents(amount: Decimal) -> float:
    return float(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def extract_digital_gold(html: str) -> dict[str, Any]:
    """Find the visible gold buy quote and read its adjacent tax label."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select("script, template, style, [hidden], [aria-hidden=true]"):
        tag.decompose()
    for label in soup.find_all(string=re.compile(r"^\s*Live Buy Price\s*$", re.I)):
        for block in list(label.parents)[:4]:
            match = re.search(
                r"\bGOLD\s*₹\s*(\d[\d,]*(?:\.\d+)?)\s*/\s*g\b",
                block.get_text(" ", strip=True), re.I,
            )
            if not match:
                continue
            rate = Decimal(match[1].replace(",", ""))
            if not 1000 <= rate <= 100000:
                break
            fields = {"rate": cents(rate)}
            # Stop at the smallest matching block. Read tax only beside
            # the price, before another widget or unit selector begins.
            tax_match = re.match(
                r"\s*\+\s*(\d+(?:\.\d+)?)\s*%\s*GST\s+applicable\b",
                block.get_text(" ", strip=True)[match.end():], re.I,
            )
            if tax_match and 0 < (percent := Decimal(tax_match[1])) <= 100:
                tax = rate * percent / 100
                fields.update(gst_percent=float(percent), gst_amount=cents(tax),
                              total_price=cents(rate + tax), total_is_estimate=True)
            return fields
    raise ValueError("Digital gold buy price missing or still a placeholder")


def parse_mmtc_quote(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("type") != "BUY" or data.get("currencyPair") != "XAU/INR":
        raise ValueError("Unexpected digital gold quote")
    try:
        quantity = Decimal(str(data["quantity"]))
        rate = Decimal(str(data["preTaxAmount"])) / quantity
        tax = Decimal(str(data["taxAmount"])) / quantity
        total = Decimal(str(data["totalAmount"])) / quantity
        if not (quantity > 0 and 1000 <= rate <= 100000 and 0 <= tax <= rate
                and abs(rate + tax - total) <= Decimal("0.01")):
            raise ValueError("Invalid digital gold quote amounts")
        fields = {"rate": cents(rate), "published_at": data.get("createdAt")}
        if data.get("taxType") in {"CGST/SGST", "IGST"} and tax > 0:
            percent = sum(Decimal(str(data.get(key) or "0")) for key in ("tax1Perc", "tax2Perc"))
            fields.update(gst_amount=cents(tax), total_price=cents(total))
            if 0 < percent <= 100:
                fields["gst_percent"] = float(percent)
        return fields
    except (DecimalException, KeyError) as exc:
        raise ValueError("Invalid digital gold quote amounts") from exc


def request_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return "request timed out"
    if isinstance(exc, httpx.RequestError):
        return "source could not be reached"
    return "price was missing or the response format changed"


async def fetch_mmtc(client: httpx.AsyncClient, cfg: dict[str, Any]) -> dict[str, Any]:
    try:
        response = await client.post(
            cfg["api_url"], json={"currencyPair": "XAU/INR", "type": "BUY"},
            headers={"Referer": cfg["url"], "Accept": "application/json"}, timeout=15,
        )
        response.raise_for_status()
        return parse_mmtc_quote(response.json())
    except (httpx.HTTPError, ValueError) as api_error:
        try:
            response = await client.get(cfg["url"], timeout=15, follow_redirects=True)
            response.raise_for_status()
            return extract_digital_gold(response.text)
        except (httpx.HTTPError, ValueError, DecimalException) as html_error:
            raise ValueError(
                f"Quote API: {request_error(api_error)}. Page fallback: {request_error(html_error)}."
            ) from html_error


def parse_rate(value: Any) -> float | None:
    match = re.search(r"[\d,]+(?:\.\d+)?", str(value or ""))
    if not match:
        return None
    rate = float(match.group(0).replace(",", ""))
    return rate if 1_000 <= rate <= 100_000 else None


def extract_tanishq_rate(html: str) -> float | None:
    """The first rate row is today's 1 g value; all rows carry each purity."""
    match = re.search(r'data-goldrate24kt="([\d,.]+)"', html, re.I)
    return parse_rate(match.group(1) if match else None)


def extract_dhan_rate(html: str) -> tuple[float | None, str | None]:
    match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.I | re.S)
    if not match:
        return None, None
    payload = json.loads(match.group(1))
    page = payload.get("props", {}).get("pageProps", {})
    timestamp = page.get("snapshotTimestamp")
    rows = page.get("apiData", {}).get("data", [])
    row = next((item for item in rows if item.get("city") == "delhi" and item.get("timestamp") == timestamp), None)
    rate = parse_rate((row or {}).get("close"))
    published = datetime.fromtimestamp(timestamp / 1000, timezone.utc).isoformat() if timestamp else None
    return rate, published


async def fetch_rate(client: httpx.AsyncClient, jeweller: str, cfg: dict[str, Any]) -> GoldRate:
    base = {
        "jeweller": jeweller,
        "scope": cfg["scope"],
        "source_url": cfg["url"],
        "city": cfg.get("city"),
        "purity": cfg.get("purity"),
        "price_type": cfg.get("price_type", "reference"),
    }

    def available(**fields: Any) -> GoldRate:
        timestamp = now()
        return GoldRate(**base, **fields, status="available", fetched_at=timestamp, last_success_at=timestamp)

    def unavailable(message: str) -> GoldRate:
        return GoldRate(**base, status="unavailable", fetched_at=now(), error=message, note=message)

    try:
        if cfg["adapter"] == "mmtc":
            return available(**await fetch_mmtc(client, cfg), note="Digital gold buy quote per gram.")

        if cfg["adapter"] == "tanishq":
            response = await asyncio.to_thread(browser_requests.get, cfg["url"], impersonate="chrome", timeout=20)
            if response.status_code == 403:
                return unavailable("Tanishq denied access to its rate page (HTTP 403).")
            if response.status_code >= 400:
                return unavailable(f"Rate page returned HTTP {response.status_code}.")
            rate = extract_tanishq_rate(response.text)
            if not rate:
                raise ValueError("24K rate missing")
            return available(rate=rate)

        if cfg["adapter"] == "dhan":
            response = await client.get(cfg["url"], timeout=15, follow_redirects=True)
            response.raise_for_status()
            rate, published = extract_dhan_rate(response.text)
            if not rate:
                raise ValueError("24K rate missing")
            return available(rate=rate, published_at=published)

        if cfg["adapter"] == "malabar":
            query = "query getMetalRate($filter: MetalRateFilterInput) { getMetalRate(filter: $filter) { items { entry_date entry_time purity unit rate country state } } }"
            variables = {"filter": {"metal_type": "gold", "country": "India"}}
            response = await client.get(cfg["api_url"], params={"query": query, "variables": json.dumps(variables, separators=(",", ":"))}, headers={"Referer": cfg["url"]}, timeout=15)
            response.raise_for_status()
            items = response.json().get("data", {}).get("getMetalRate", {}).get("items", [])
            item = next((row for row in items if str(row.get("purity", "")).lower() == "24k" and str(row.get("unit", "")).upper() == "G"), None)
            rate = parse_rate((item or {}).get("rate"))
            if not rate:
                raise ValueError("24K rate missing")
            published = f"{item['entry_date']}T{item['entry_time']}+05:30" if item.get("entry_date") and item.get("entry_time") else None
            return available(rate=rate, published_at=published)

        if cfg["adapter"] == "indriya":
            today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
            params = {"storeId": "NS0001", "fromDate": (today - timedelta(days=1)).isoformat(), "toDate": today.isoformat()}
            response = await client.get(cfg["api_url"], params=params, headers={"Referer": cfg["url"]}, timeout=15)
            response.raise_for_status()
            payload = json.loads(response.json().get("ratesJson", "{}"))
            purity = next((row for row in payload.get("purities", []) if row.get("purity") == "24KT 999"), None)
            details = (purity or {}).get("data", {}).get("getGoldRate", {}).get("gold_rate", {})
            rate = parse_rate(details.get("today"))
            if not rate:
                raise ValueError("24K rate missing")
            published = details.get("last_refreshed") or details.get("lastRefreshed")
            return available(rate=rate, published_at=published)

        response = await client.get(cfg["url"], timeout=15, follow_redirects=True)
        response.raise_for_status()
        match = re.search(cfg["pattern"], response.text, re.I | re.S)
        rate = parse_rate(match.group(1) if match else None)
        if not rate:
            raise ValueError("24K rate missing")
        return available(rate=rate)
    except httpx.HTTPStatusError as exc:
        return unavailable(f"Rate page returned HTTP {exc.response.status_code}.")
    except httpx.TimeoutException:
        return unavailable("Rate page timed out.")
    except httpx.RequestError:
        return unavailable("Rate page could not be reached.")
    except browser_requests.RequestsError:
        return unavailable("Rate page request failed.")
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, DecimalException) as exc:
        if cfg["adapter"] == "mmtc" and str(exc).startswith("Quote API:"):
            return unavailable(str(exc))
        return unavailable("The 24K price was missing or changed format.")


@app.get("/api/rates")
@app.get("/api/offers")
async def rates(refresh: bool = False, city: str | None = None):
    global cache, cache_at
    requested_at = time.monotonic()
    async with cache_lock:
        if not cache or (refresh and cache_at < requested_at) or time.monotonic() - cache_at >= 300:
            cache = await refresh_rates()
            cache_at = time.monotonic()
        return filter_rates(cache, city)


async def refresh_rates():
    headers = {
        "User-Agent": os.getenv("GOLDLENS_USER_AGENT", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0 Safari/537.36"),
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-IN,en;q=0.8",
    }
    async with httpx.AsyncClient(headers=headers) as client:
        checked = await asyncio.gather(*(fetch_rate(client, name, cfg) for name, cfg in SOURCES.items()))
    for row in checked:
        if row.last_success_at:
            last_success[row.jeweller] = row.last_success_at
        else:
            row.last_success_at = last_success.get(row.jeweller)
    snapshot = {"updated_at": now(), "sources": [row.model_dump() for row in checked]}
    successful = [row for row in snapshot["sources"] if row["status"] == "available"]
    if successful:
        history.append({"updated_at": snapshot["updated_at"], "prices": successful})
    return snapshot


def filter_rates(snapshot: dict[str, Any], city: str | None):
    selected = (city or "").strip().casefold()
    rows = [
        row for row in snapshot["sources"]
        if not selected or not row["city"] or row["city"].casefold() == selected
    ]
    reference = [row for row in rows if row["price_type"] == "reference"]
    digital = [row for row in rows if row["price_type"] == "digital_purchase"]
    physical = [row for row in rows if row["price_type"] == "physical_purchase"]
    rates = sorted((row for row in reference if row["rate"] is not None), key=lambda row: (row["rate"], row["jeweller"]))
    failed = [row for row in rows if row["status"] == "unavailable"]
    return {
        "updated_at": snapshot["updated_at"],
        "cities": sorted({cfg["city"] for cfg in SOURCES.values() if cfg.get("city")}),
        "reference_rates": rates + [row for row in reference if row["status"] == "unavailable"],
        "digital_quotes": digital,
        "physical_quotes": physical,
        "failed_sources": failed,
        # Retain the old successful reference lists for existing clients.
        "rates": rates,
        "offers": rates,
        "summary": {
            "sources": len(rows), "rates_found": len(rates),
            "prices_found": len(rows) - len(failed),
            "lowest_rate": rates[0]["rate"] if rates else None,
            "automatic_adapters": len(rows),
        },
    }


@app.get("/api/history")
async def rate_history():
    return {"snapshots": list(history)}


@app.get("/api/health")
def health():
    return {"status": "ok", "version": app.version, "sources": len(SOURCES)}


HTML = r'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>GoldLens · Jeweller Gold Rates</title><style>
:root{color-scheme:dark}*{box-sizing:border-box}body{margin:0;background:#0b1220;color:#e9edf5;font:15px system-ui,Arial}.wrap{max-width:1080px;margin:auto;padding:32px 20px}header{display:flex;justify-content:space-between;gap:20px;align-items:center}h1{font-size:32px;margin:34px 0 8px}.muted{color:#aab5c8}.pill{border:1px solid #4b5563;padding:7px 12px;border-radius:40px}.panel{background:#151f30;border:1px solid #2b384d;border-radius:16px;padding:20px;margin:20px 0}.controls{display:flex;flex-wrap:wrap;align-items:center;gap:14px}.metrics{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}.metric{background:#1b293e;padding:18px;border-radius:12px}.metric b{display:block;font-size:23px;margin-top:8px;color:#f3ca78}button{background:#edc46c;color:#16120a;border:0;border-radius:9px;padding:11px 18px;font-weight:700;cursor:pointer}button:disabled{opacity:.6}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:15px 11px;border-bottom:1px solid #2b384d;vertical-align:top}th{color:#aab5c8}a{color:#f4cf7b}.available{color:#8ee6b0}.scroll{overflow:auto}.note{font-size:13px;max-width:360px;margin-top:5px}@media(max-width:720px){.metrics{grid-template-columns:1fr}h1{font-size:26px}}
</style>
<div class="wrap">
  <header><strong style="color:#f4cf7b">◈ GOLDLENS</strong><span class="pill">INR · per gram</span></header>
  <h1>Gold rates and purchase quotes</h1>
  <div class="panel controls">
    <button id="refresh">Refresh now</button>
    <label>City <select id="city"><option value="">All locations</option></select></label>
    <span id="updated" class="muted" role="status"></span>
  </div>
  <p class="muted">City filters keep online, national and unspecified locations visible. Check the scope on each row.</p>
  <div class="metrics">
    <div class="metric">Lowest reference rate<b id="lowest">—</b></div>
    <div class="metric">Sources available<b id="found">—</b></div>
  </div>
  <section class="panel">
    <h2>Published reference rates</h2>
    <p class="muted">Base rates exclude taxes, product premiums and fees.</p>
    <div class="scroll"><table>
      <thead><tr><th>Provider</th><th>Purity</th><th>Reference rate</th><th>Scope</th><th>Status and last success</th></tr></thead>
      <tbody id="reference"><tr><td colspan="5">Loading…</td></tr></tbody>
    </table></div>
  </section>
  <section class="panel">
    <h2>Digital gold buy quotes</h2>
    <div class="scroll"><table>
      <thead><tr><th>Provider</th><th>Purity</th><th>Scope</th><th>Base price</th><th>GST</th><th>Total</th><th>Status and last success</th></tr></thead>
      <tbody id="digital"><tr><td colspan="7">Loading…</td></tr></tbody>
    </table></div>
  </section>
  <section class="panel">
    <h2>Physical gold purchase quotes</h2>
    <p class="muted">No physical checkout quote sources are configured.</p>
  </section>
  <p class="muted">Auto-refresh uses a five-minute source cache. <a href="/api/history">Recent price history (JSON)</a></p>
</div>
<script>
const get = id => document.getElementById(id);
const money = n => n == null ? '—' : new Intl.NumberFormat('en-IN', {style:'currency',currency:'INR'}).format(n);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const when = s => new Date(s).toLocaleString('en-IN', {timeZone:'Asia/Kolkata'}) + ' IST';
const provider = row => '<a href="' + esc(row.source_url) + '" target="_blank" rel="noopener noreferrer">' + esc(row.jeweller) + '</a>';
const purity = row => esc(row.purity ?? 'Not stated');
function statusCell(row) {
  const status = row.error ? '<strong>Unavailable</strong><div>' + esc(row.error) + '</div>' : '<span class="available">Available</span>';
  const last = row.last_success_at ? esc(when(row.last_success_at)) : 'No successful fetch yet';
  return status + '<div class="muted note">' + last + '</div>';
}
function render(data) {
  get('lowest').textContent = data.summary.lowest_rate == null ? '—' : money(data.summary.lowest_rate) + '/g';
  get('found').textContent = data.summary.prices_found + ' / ' + data.summary.sources;
  get('updated').textContent = 'Checked ' + when(data.updated_at);
  get('reference').innerHTML = data.reference_rates.map(row =>
    '<tr><td>' + provider(row) + '</td><td>' + purity(row) + '</td><td>' + money(row.rate) + '</td><td>' + esc(row.scope) +
    '</td><td>' + statusCell(row) + '</td></tr>'
  ).join('') || '<tr><td colspan="5">No matching reference providers.</td></tr>';
  get('digital').innerHTML = data.digital_quotes.map(row => {
    const gst = money(row.gst_amount) + (row.gst_percent == null ? '' : ' (' + esc(row.gst_percent) + '%)');
    const total = money(row.total_price) + (row.total_is_estimate ? '<div class="muted note">Estimate</div>' : '');
    return '<tr><td>' + provider(row) + '</td><td>' + purity(row) + '</td><td>' + esc(row.scope) + '</td><td>' + money(row.rate) +
      '</td><td>' + gst + '</td><td>' + total + '</td><td>' + statusCell(row) + '</td></tr>';
  }).join('') || '<tr><td colspan="7">No matching digital providers.</td></tr>';
}
async function load(refresh = false) {
  if (get('refresh').disabled) return;
  get('updated').textContent = 'Checking…';
  get('refresh').disabled = get('city').disabled = true;
  try {
    const params = new URLSearchParams({refresh, city: get('city').value});
    const response = await fetch('/api/rates?' + params);
    if (!response.ok) throw new Error('Request failed');
    const data = await response.json();
    if (get('city').options.length === 1) {
      data.cities.forEach(city => get('city').add(new Option(city, city)));
    }
    render(data);
  } catch {
    get('updated').textContent = 'Could not load rates from the server.';
  } finally {
    get('refresh').disabled = get('city').disabled = false;
  }
}
get('refresh').addEventListener('click', () => load(true));
get('city').addEventListener('change', () => load());
load();
setInterval(() => { if (!document.hidden) load(); }, 60000);
</script></html>'''


@app.get("/", response_class=HTMLResponse)
def home():
    return HTML
