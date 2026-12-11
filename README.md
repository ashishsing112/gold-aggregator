# GoldLens — gold rates and purchase quotes

GoldLens compares published 24K reference rates and displays digital gold buy quotes in a separate section. Prices are in INR per gram.

## Included sources

- Tanishq — official India gold-rate page
- Dhan — Delhi reference rate from the India 24K rate page
- Malabar Gold & Diamonds — Pan India live metal-rate feed
- CaratLane — India gold-rate page (the page notes that city rates can vary)
- Candere by Kalyan — Mumbai gold-rate page
- Indriya — published 24K/999 store-rate feed
- PNG Jewellers — published online metal rate
- MMTC-PAMP — digital gold buy quote

Reference rates exclude product premiums, making charges, and taxes. MMTC-PAMP supplies its own GST and total through the buy quote endpoint. If the endpoint fails, GoldLens reads the labelled buy price from the page and shows an estimated total only when the page explicitly states the GST rate. A zero-price placeholder is treated as unavailable. No physical checkout quote source is configured.

The purity column reports the provider's stated karat or fineness for the selected rate or product. Indriya labels its feed 24KT 999. [MMTC-PAMP specifies 999.9 for its digital gold](https://www.mmtcpamp.com/blog/blog-detail/the-first-timer-s-guide-to-digital-gold-and-what-it-means-for-you).

## Refresh, city filters, and history

- `/api/rates` returns reference rates, digital quotes, physical quotes, and failed sources. The legacy `rates` and `offers` fields still return successful reference rates.
- `?city=Mumbai` or `?city=Delhi` filters city-specific sources. Online, national, and unspecified scopes remain visible with their original labels.
- Failed sources remain visible with an error and the last successful fetch time, if any. The timestamp records when GoldLens received a result. The API separately exposes the provider's publication time when available.
- The dashboard polls each minute while visible. The server caches each batch for five minutes, and **Refresh now** forces a fetch.
- `/api/history` returns up to 100 snapshots with successful prices, recorded when a source fetch runs. History and last-success timestamps are kept in memory per process and reset on restart. No polling runs when the dashboard is closed and no one calls the rates API.

## Run

Requires Python 3.10 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --reload
```

Open <http://127.0.0.1:8000>. Force an update with <http://127.0.0.1:8000/api/rates?refresh=true>.

## Test

```bash
pip install -r requirements-dev.txt
pytest -q
```
