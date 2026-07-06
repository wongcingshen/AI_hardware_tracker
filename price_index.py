#!/usr/bin/env python3
"""
Hardware Price Index Tracker
============================
Daily pipeline:
  1. Pull second-hand market prices from eBay Browse API for a fixed basket
     of DRAM / GPU / AI-hardware SKUs.
  2. Trim outliers (IQR), compute per-item median price + sample size.
  3. Append raw observations to the "Raw Data" sheet (with source, date,
     day-over-day % change).
  4. Compute a normalized index per category (base = 100 at each item's
     first observation) and append to the index table on "Index Chart".
  5. Create the line chart once (idempotent); the chart reads an open-ended
     range so it auto-updates as rows are appended.

Required environment variables (GitHub Actions secrets):
  EXCEL_ID                     Google Sheets spreadsheet ID
  GOOGLE_SERVICE_ACCOUNT_JSON  Full service-account JSON (the sheet must be
                               shared with the service account email)
  EBAY_CLIENT_ID               eBay developer App ID (production keyset)
  EBAY_CLIENT_SECRET           eBay developer Cert ID

Optional (enables China-market categories via Xianyu/Goofish):
  APIFY_TOKEN                  Apify API token
  APIFY_XIANYU_ACTOR           Actor ID, e.g. "gantianca~xianyu-goofish-search"
                               (defaults to that actor if unset)

If APIFY_TOKEN is missing, China categories are skipped gracefully and the
international (eBay) pipeline runs as normal.
"""

import base64
import json
import os
import statistics
import sys
from datetime import datetime, timezone, timedelta

import requests
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SGT = timezone(timedelta(hours=8))
TODAY = datetime.now(SGT).strftime("%Y-%m-%d")

RAW_SHEET = "Raw Data"
CHART_SHEET = "Index Chart"

# Fixed baskets. Keep these stable — changing an item mid-series breaks
# comparability. Add new items freely (they get their own base date).
# "query" is the search string; "must_have" tokens must all appear in
# the listing title (case-insensitive) to filter accessory/junk listings.
#
# Each category declares a provider:
#   ebay   -> eBay Browse API, USD, international second-hand market
#   xianyu -> Xianyu/Goofish via Apify actor, CNY, China second-hand market
# The index is currency-agnostic (base-100 ratios), so CNY and USD
# categories plot comparably on the same chart.
PROVIDERS = {
    "DRAM Spot":         {"provider": "dramexchange", "currency": "USD"},
    "DRAM":              {"provider": "ebay",   "currency": "USD"},
    "GPU":               {"provider": "ebay",   "currency": "USD"},
    "AI Hardware":       {"provider": "ebay",   "currency": "USD"},
    "DRAM (CN)":         {"provider": "xianyu", "currency": "CNY"},
    "GPU (CN)":          {"provider": "xianyu", "currency": "CNY"},
    "AI Hardware (CN)":  {"provider": "xianyu", "currency": "CNY"},
}

BASKETS = {
    # --- Industry spot benchmark (TrendForce/DRAMeXchange, free homepage
    # tables). "match" must be a substring of the row's item name on
    # https://www.dramexchange.com/ — we take the Session Average column.
    # Chip spot updates daily; module/GDDR tables update ~weekly (values
    # repeat between updates, which simply flattens the index).
    "DRAM Spot": [
        {"item": "DDR5 16Gb (2Gx8) 4800/5600 chip", "match": "DDR5 16Gb (2Gx8) 4800"},
        {"item": "DDR4 16Gb (2Gx8) 3200 chip",      "match": "DDR4 16Gb (2Gx8) 3200"},
        {"item": "DDR4 8Gb (1Gx8) 3200 chip",       "match": "DDR4 8Gb (1Gx8) 3200"},
        {"item": "DDR5 RDIMM 32GB module (server)", "match": "DDR5 RDIMM 32GB"},
        {"item": "GDDR6 8Gb (GPU memory)",          "match": "GDDR6 8Gb"},
    ],
    "DRAM": [
        {"item": "DDR5 32GB 6000MHz kit",  "query": "DDR5 32GB 6000",          "must_have": ["ddr5", "32gb"]},
        {"item": "DDR5 64GB 6000MHz kit",  "query": "DDR5 64GB 6000",          "must_have": ["ddr5", "64gb"]},
        {"item": "DDR4 32GB 3600MHz kit",  "query": "DDR4 32GB 3600",          "must_have": ["ddr4", "32gb"]},
        {"item": "DDR4 ECC 32GB server",   "query": "DDR4 32GB ECC RDIMM",     "must_have": ["ddr4", "32gb", "ecc"]},
    ],
    "GPU": [
        {"item": "NVIDIA RTX 4090",        "query": "NVIDIA RTX 4090",         "must_have": ["4090"]},
        {"item": "NVIDIA RTX 4080",        "query": "NVIDIA RTX 4080",         "must_have": ["4080"]},
        {"item": "NVIDIA RTX 3090",        "query": "NVIDIA RTX 3090",         "must_have": ["3090"]},
        {"item": "NVIDIA RTX 5090",        "query": "NVIDIA RTX 5090",         "must_have": ["5090"]},
        {"item": "AMD RX 7900 XTX",        "query": "AMD RX 7900 XTX",         "must_have": ["7900", "xtx"]},
    ],
    "AI Hardware": [
        {"item": "NVIDIA A100 40GB",       "query": "NVIDIA A100 40GB",        "must_have": ["a100"]},
        {"item": "NVIDIA H100 80GB",       "query": "NVIDIA H100 80GB",        "must_have": ["h100"]},
        {"item": "NVIDIA Tesla V100 32GB", "query": "NVIDIA Tesla V100 32GB",  "must_have": ["v100"]},
        {"item": "NVIDIA Jetson Orin Dev", "query": "NVIDIA Jetson Orin developer kit", "must_have": ["jetson", "orin"]},
        {"item": "NVIDIA RTX 6000 Ada",    "query": "NVIDIA RTX 6000 Ada",     "must_have": ["6000", "ada"]},
    ],
    # --- China market (Xianyu/闲鱼), prices in CNY ---
    # NOTE: if you prefer CFM/TrendForce spot for China DRAM, replace this
    # basket's provider output with your existing scraper (see README).
    "DRAM (CN)": [
        {"item": "DDR5 32GB 6000 套条",     "query": "DDR5 32G 6000 内存条",     "must_have": ["ddr5"], "min_price": 200},
        {"item": "DDR4 32GB 3600 套条",     "query": "DDR4 32G 3600 内存条",     "must_have": ["ddr4"], "min_price": 100},
        {"item": "DDR4 32GB ECC 服务器内存", "query": "DDR4 32G ECC 服务器内存",  "must_have": ["ecc"],  "min_price": 80},
    ],
    "GPU (CN)": [
        {"item": "RTX 4090 (CN)",           "query": "RTX 4090 显卡",           "must_have": ["4090"], "min_price": 5000},
        {"item": "RTX 4080 (CN)",           "query": "RTX 4080 显卡",           "must_have": ["4080"], "min_price": 3000},
        {"item": "RTX 3090 (CN)",           "query": "RTX 3090 显卡",           "must_have": ["3090"], "min_price": 2000},
        {"item": "RTX 5090 (CN)",           "query": "RTX 5090 显卡",           "must_have": ["5090"], "min_price": 8000},
    ],
    "AI Hardware (CN)": [
        {"item": "NVIDIA A100 (CN)",        "query": "NVIDIA A100 显卡",        "must_have": ["a100"], "min_price": 20000},
        {"item": "NVIDIA H100 (CN)",        "query": "NVIDIA H100",             "must_have": ["h100"], "min_price": 100000},
        {"item": "Tesla V100 (CN)",         "query": "Tesla V100 显卡",         "must_have": ["v100"], "min_price": 1500},
        {"item": "RTX 6000 Ada (CN)",       "query": "RTX 6000 Ada 显卡",       "must_have": ["6000"], "min_price": 20000},
    ],
}

CATEGORIES = list(BASKETS.keys())

EBAY_TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
EBAY_SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
EBAY_MARKETPLACE = "EBAY_US"  # deepest liquidity for hardware; prices in USD
MAX_LISTINGS_PER_ITEM = 60
MIN_SAMPLE_SIZE = 5           # below this, skip the item for the day

APIFY_ACTOR_DEFAULT = "gantianca~xianyu-goofish-search"
APIFY_RUN_URL = "https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items"

# Junk-listing tokens (title contains any -> excluded)
BAD_TOKENS_EN = ("box only", "for parts", "not working", "broken", "fan only",
                 "shroud", "backplate", "cable", "bracket", "sticker", "empty")
BAD_TOKENS_CN = ("空盒", "盒子", "支架", "风扇", "转接", "贴纸", "延长线",
                 "坏", "维修", "寄修", "出租", "租用", "回收", "求购",
                 "收一", "诚收", "高价收")

RAW_HEADER = [
    "Date", "Category", "Item", "Median Price", "Currency", "Sample Size",
    "DoD % Change", "Source", "Source Detail",
]
INDEX_HEADER = ["Date"] + CATEGORIES


# ---------------------------------------------------------------------------
# eBay provider
# ---------------------------------------------------------------------------

def ebay_app_token(client_id: str, client_secret: str) -> str:
    auth = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    resp = requests.post(
        EBAY_TOKEN_URL,
        headers={
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={
            "grant_type": "client_credentials",
            "scope": "https://api.ebay.com/oauth/api_scope",
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def fetch_ebay_prices(token: str, query: str, must_have: list[str]) -> list[float]:
    """Return a list of listing prices (USD) for a query, junk-filtered."""
    resp = requests.get(
        EBAY_SEARCH_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "X-EBAY-C-MARKETPLACE-ID": EBAY_MARKETPLACE,
        },
        params={
            "q": query,
            "limit": MAX_LISTINGS_PER_ITEM,
            "filter": "buyingOptions:{FIXED_PRICE},priceCurrency:USD,price:[20..100000]",
            "sort": "price",
        },
        timeout=30,
    )
    resp.raise_for_status()
    items = resp.json().get("itemSummaries", [])

    prices = []
    for it in items:
        title = it.get("title", "").lower()
        if not all(tok.lower() in title for tok in must_have):
            continue
        if any(bad in title for bad in BAD_TOKENS_EN):
            continue
        try:
            prices.append(float(it["price"]["value"]))
        except (KeyError, ValueError, TypeError):
            continue
    return prices


# ---------------------------------------------------------------------------
# DRAMeXchange provider (TrendForce industry spot, free homepage tables)
# ---------------------------------------------------------------------------

DRAMEXCHANGE_URL = "https://www.dramexchange.com/"

def fetch_dramexchange_spot() -> dict[str, float]:
    """
    Scrape the free spot tables on the DRAMeXchange homepage.
    Returns {row item name: session average}.

    All spot tables share the same 8-column layout:
      Item | High | Low | Session High | Session Low | Session Average |
      Change | History
    so we take column index 5 for every table row that parses.
    """
    from bs4 import BeautifulSoup

    resp = requests.get(
        DRAMEXCHANGE_URL,
        headers={
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/126.0 Safari/537.36"),
            "Accept-Language": "en-US,en;q=0.9",
        },
        timeout=60,
    )
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    out = {}
    for tr in soup.find_all("tr"):
        cells = [td.get_text(strip=True) for td in tr.find_all(["td", "th"])]
        if len(cells) < 6:
            continue
        name = cells[0]
        try:
            avg = float(cells[5].replace(",", ""))
        except ValueError:
            continue
        if name and avg > 0:
            out[name] = avg
    return out


def lookup_spot(spot_table: dict[str, float], match: str) -> float | None:
    """Substring match against scraped row names (site tweaks spacing often)."""
    m = match.lower().replace(" ", "")
    for name, price in spot_table.items():
        if m in name.lower().replace(" ", ""):
            return price
    return None




def _extract_price(record: dict) -> float | None:
    """Actors vary in schema; try common price fields, strip ¥ and commas."""
    for key in ("price", "soldPrice", "priceText", "price_text", "itemPrice"):
        v = record.get(key)
        if v is None:
            continue
        if isinstance(v, (int, float)):
            return float(v)
        s = str(v).replace("¥", "").replace("￥", "").replace(",", "").strip()
        try:
            return float(s)
        except ValueError:
            continue
    return None


def fetch_xianyu_prices(apify_token: str, actor: str, query: str,
                        must_have: list[str], min_price: float = 0) -> list[float]:
    """Return CNY listing prices from Xianyu via an Apify search actor."""
    resp = requests.post(
        APIFY_RUN_URL.format(actor=actor),
        params={"token": apify_token},
        json={
            # Common input fields across Xianyu search actors; harmless if
            # an actor ignores extras. Adjust to your actor's input schema
            # if results come back empty (check its README on Apify).
            "keyword": query,
            "keywords": [query],
            "maxItems": MAX_LISTINGS_PER_ITEM,
            "minPrice": min_price,
        },
        timeout=300,
    )
    resp.raise_for_status()
    records = resp.json()
    if not isinstance(records, list):
        return []

    prices = []
    for rec in records:
        title = str(rec.get("title", "")).lower()
        if must_have and not all(tok.lower() in title for tok in must_have):
            continue
        if any(bad in title for bad in BAD_TOKENS_CN):
            continue
        p = _extract_price(rec)
        if p is not None and p >= min_price:
            prices.append(p)
    return prices


def trimmed_median(prices: list[float]) -> tuple[float | None, int]:
    """IQR-trim then median. Returns (median, effective sample size)."""
    if len(prices) < MIN_SAMPLE_SIZE:
        return None, len(prices)
    s = sorted(prices)
    q1 = s[len(s) // 4]
    q3 = s[(3 * len(s)) // 4]
    iqr = q3 - q1
    lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    kept = [p for p in s if lo <= p <= hi]
    if len(kept) < MIN_SAMPLE_SIZE:
        return None, len(kept)
    return round(statistics.median(kept), 2), len(kept)


# ---------------------------------------------------------------------------
# Google Sheets helpers
# ---------------------------------------------------------------------------

def sheets_service():
    creds_json = os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]
    creds = Credentials.from_service_account_info(
        json.loads(creds_json),
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def get_sheet_meta(svc, spreadsheet_id):
    return svc.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        fields="sheets(properties(sheetId,title),charts(chartId))",
    ).execute()


def ensure_sheets(svc, spreadsheet_id, meta):
    """Make sure 'Index Chart' and 'Raw Data' sheets exist; return {title: sheetId}."""
    existing = {s["properties"]["title"]: s["properties"]["sheetId"]
                for s in meta["sheets"]}
    requests_body = []
    for title in (CHART_SHEET, RAW_SHEET):
        if title not in existing:
            requests_body.append({"addSheet": {"properties": {"title": title}}})
    if requests_body:
        resp = svc.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id, body={"requests": requests_body}
        ).execute()
        for r in resp["replies"]:
            props = r["addSheet"]["properties"]
            existing[props["title"]] = props["sheetId"]
    return existing


def read_values(svc, spreadsheet_id, rng):
    resp = svc.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range=rng
    ).execute()
    return resp.get("values", [])


def append_rows(svc, spreadsheet_id, rng, rows):
    svc.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=rng,
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": rows},
    ).execute()


def write_header_if_missing(svc, spreadsheet_id, sheet_title, header):
    first_row = read_values(svc, spreadsheet_id, f"'{sheet_title}'!1:1")
    if not first_row or first_row[0][: len(header)] != header:
        svc.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id,
            range=f"'{sheet_title}'!A1",
            valueInputOption="RAW",
            body={"values": [header]},
        ).execute()


# ---------------------------------------------------------------------------
# Index logic
# ---------------------------------------------------------------------------

def load_history(svc, spreadsheet_id):
    """Parse Raw Data into {(category, item): [(date, median), ...]} sorted by date."""
    rows = read_values(svc, spreadsheet_id, f"'{RAW_SHEET}'!A2:E")
    hist = {}
    for r in rows:
        if len(r) < 4:
            continue
        date, cat, item, median = r[0], r[1], r[2], r[3]
        try:
            median = float(str(median).replace(",", ""))
        except ValueError:
            continue
        hist.setdefault((cat, item), []).append((date, median))
    for k in hist:
        hist[k].sort(key=lambda t: t[0])
    return hist


def compute_index(history, todays: dict) -> dict:
    """
    todays: {(category, item): median}
    Index per category = 100 * mean over items of (median_today / median_base),
    where base = first ever observation of that item (including today if new).
    """
    out = {}
    for cat in CATEGORIES:
        ratios = []
        for (c, item), median in todays.items():
            if c != cat:
                continue
            series = history.get((c, item), [])
            base = series[0][1] if series else median
            if base > 0:
                ratios.append(median / base)
        if ratios:
            out[cat] = round(100 * statistics.fmean(ratios), 2)
    return out


# ---------------------------------------------------------------------------
# Chart (created once, auto-grows)
# ---------------------------------------------------------------------------

def ensure_chart(svc, spreadsheet_id, meta, sheet_ids):
    chart_sheet_id = sheet_ids[CHART_SHEET]
    for s in meta["sheets"]:
        if s["properties"]["sheetId"] == chart_sheet_id and s.get("charts"):
            return  # chart already exists

    series = []
    for i, cat in enumerate(CATEGORIES, start=1):
        series.append({
            "series": {"sourceRange": {"sources": [{
                "sheetId": chart_sheet_id,
                "startRowIndex": 0,
                "startColumnIndex": i,
                "endColumnIndex": i + 1,
            }]}},
            "targetAxis": "LEFT_AXIS",
        })

    req = {
        "addChart": {
            "chart": {
                "spec": {
                    "title": "Hardware Price Indices (base 100)",
                    "basicChart": {
                        "chartType": "LINE",
                        "legendPosition": "BOTTOM_LEGEND",
                        "headerCount": 1,
                        "axis": [
                            {"position": "BOTTOM_AXIS", "title": "Date"},
                            {"position": "LEFT_AXIS", "title": "Index (base = 100)"},
                        ],
                        "domains": [{
                            "domain": {"sourceRange": {"sources": [{
                                "sheetId": chart_sheet_id,
                                "startRowIndex": 0,
                                "startColumnIndex": 0,
                                "endColumnIndex": 1,
                            }]}}
                        }],
                        "series": series,
                    },
                },
                "position": {
                    "overlayPosition": {
                        "anchorCell": {
                            "sheetId": chart_sheet_id,
                            "rowIndex": 1,
                            "columnIndex": len(CATEGORIES) + 2,
                        },
                        "widthPixels": 900,
                        "heightPixels": 480,
                    }
                },
            }
        }
    }
    svc.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id, body={"requests": [req]}
    ).execute()
    print("Chart created on 'Index Chart'.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    spreadsheet_id = os.environ["EXCEL_ID"]
    ebay_id = os.environ["EBAY_CLIENT_ID"]
    ebay_secret = os.environ["EBAY_CLIENT_SECRET"]

    svc = sheets_service()
    meta = get_sheet_meta(svc, spreadsheet_id)
    sheet_ids = ensure_sheets(svc, spreadsheet_id, meta)
    write_header_if_missing(svc, spreadsheet_id, RAW_SHEET, RAW_HEADER)
    write_header_if_missing(svc, spreadsheet_id, CHART_SHEET, INDEX_HEADER)

    history = load_history(svc, spreadsheet_id)

    # Guard against double-runs the same day
    if any(dates and dates[-1][0] == TODAY for dates in history.values()):
        print(f"Data for {TODAY} already present — exiting.")
        return

    ebay_token = ebay_app_token(ebay_id, ebay_secret)
    apify_token = os.environ.get("APIFY_TOKEN", "").strip()
    apify_actor = os.environ.get("APIFY_XIANYU_ACTOR", APIFY_ACTOR_DEFAULT)
    if not apify_token:
        print("APIFY_TOKEN not set — skipping China (Xianyu) categories.")

    raw_rows = []
    todays = {}
    failures = []
    dxc_spot = None  # lazily fetched once

    for cat, basket in BASKETS.items():
        provider = PROVIDERS[cat]["provider"]
        currency = PROVIDERS[cat]["currency"]
        if provider == "xianyu" and not apify_token:
            continue

        for spec in basket:
            try:
                if provider == "dramexchange":
                    if dxc_spot is None:
                        dxc_spot = fetch_dramexchange_spot()
                        print(f"  DRAMeXchange: parsed {len(dxc_spot)} spot rows")
                    price = lookup_spot(dxc_spot, spec["match"])
                    if price is None:
                        failures.append(
                            f"{cat}/{spec['item']}: row '{spec['match']}' "
                            f"not found on DRAMeXchange homepage")
                        continue
                    median, n = round(price, 3), "-"
                    source = "DRAMeXchange / TrendForce (industry spot)"
                    detail = (f"Homepage spot table, session average, "
                              f"row: '{spec['match']}'")
                elif provider == "ebay":
                    prices = fetch_ebay_prices(
                        ebay_token, spec["query"], spec["must_have"])
                    median, n = trimmed_median(prices)
                    source = "eBay (US, active fixed-price listings)"
                    detail = f"Browse API query: '{spec['query']}', IQR-trimmed median"
                else:
                    prices = fetch_xianyu_prices(
                        apify_token, apify_actor, spec["query"],
                        spec["must_have"], spec.get("min_price", 0))
                    median, n = trimmed_median(prices)
                    source = "Xianyu/Goofish 闲鱼 (China, active listings)"
                    detail = (f"Apify actor '{apify_actor}', keyword: "
                              f"'{spec['query']}', IQR-trimmed median")
            except Exception as e:
                failures.append(f"{cat}/{spec['item']}: {e}")
                continue
            if median is None:
                print(f"  SKIP {cat}/{spec['item']}: sample too small ({n})")
                continue

            series = history.get((cat, spec["item"]), [])
            dod = ""
            if series:
                prev = series[-1][1]
                if prev > 0:
                    dod = f"{round(100 * (median - prev) / prev, 2)}%"

            todays[(cat, spec["item"])] = median
            raw_rows.append([
                TODAY, cat, spec["item"], median, currency, n, dod,
                source, detail,
            ])
            print(f"  OK   {cat}/{spec['item']}: {median} {currency} "
                  f"(n={n}, DoD {dod or 'n/a'})")

    if not todays:
        print("ERROR: no data collected for any item.")
        for f in failures:
            print("  ", f)
        sys.exit(1)

    append_rows(svc, spreadsheet_id, f"'{RAW_SHEET}'!A1", raw_rows)

    idx = compute_index(history, todays)
    index_row = [TODAY] + [idx.get(cat, "") for cat in CATEGORIES]
    append_rows(svc, spreadsheet_id, f"'{CHART_SHEET}'!A1", [index_row])
    print(f"Index row appended: {index_row}")

    ensure_chart(svc, spreadsheet_id, meta, sheet_ids)

    if failures:
        print("Partial failures:")
        for f in failures:
            print("  ", f)


if __name__ == "__main__":
    main()
