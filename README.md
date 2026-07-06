# Hardware Price Index Tracker

Daily GitHub Actions pipeline tracking pricing for **DRAM**, **GPUs**, and **AI hardware** across three market layers, publishing indices + raw data to a Google Sheet.

## Data sources (consolidated)

| Layer | Source | Categories | Currency | Access |
|---|---|---|---|---|
| Industry spot benchmark | DRAMeXchange/TrendForce homepage (free tables) | `DRAM Spot` — DDR5/DDR4 chips, DDR5 RDIMM server module, GDDR6 | USD | HTML scrape, no key |
| International second-hand | eBay Browse API | `DRAM`, `GPU`, `AI Hardware` | USD | Free API key |
| China second-hand | Xianyu/Goofish via Apify actor | `DRAM (CN)`, `GPU (CN)`, `AI Hardware (CN)` | CNY | Apify token (optional) |

All seven indices are base-100 ratios, so they plot comparably on one chart regardless of currency or unit (chips vs. modules).

## What it does every day at 9:00 AM SGT

1. Queries the **eBay Browse API** (US marketplace, fixed-price active listings) for a fixed basket of SKUs per category.
2. Junk-filters listings ("box only", "for parts", accessories) and removes outliers via IQR trimming, then takes the **median** price per SKU.
3. Appends per-SKU observations to the **Raw Data** sheet: date, category, item, median price, sample size, day-over-day % change, and source citation.
4. Computes each category's index — base 100 at each item's first observation, equal-weighted mean of price ratios — and appends the row to the index table on the **Index Chart** sheet.
5. On first run, creates a line chart on **Index Chart** anchored to an open-ended range, so it grows automatically each day. No daily chart edits needed.

## Setup

### 1. Google Sheets
Already done on your side, per your setup. Just confirm the spreadsheet is **shared (Editor)** with the service account email (`...@...iam.gserviceaccount.com`).

### 2. eBay Developer keys (free)
1. Register at https://developer.ebay.com → create a **Production** keyset.
2. Note the **App ID (Client ID)** and **Cert ID (Client Secret)**.
The script uses the client-credentials OAuth flow — no user login needed.

### 3. Apify (China market — optional)
Xianyu/Goofish has no official public API and geo-blocks non-Chinese IPs, so
China data goes through a managed Apify search actor that calls Xianyu's
internal mtop search endpoint.

1. Create a free account at https://apify.com → grab your API token
   (Settings → Integrations).
2. Default actor is `gantianca~xianyu-goofish-search`. Any keyword-search
   Xianyu actor works — set `APIFY_XIANYU_ACTOR` to override. If results
   come back empty, check the actor's input schema on its Apify page and
   adjust the `json={...}` payload in `fetch_xianyu_prices()` (field names
   like `keyword` vs `keywords` vary by actor).
3. Cost: pay-per-result; at ~60 listings × ~11 CN items daily this is cents
   per run. If `APIFY_TOKEN` is absent, CN categories are skipped and the
   eBay pipeline runs normally.

### 4. GitHub repository secrets
Settings → Secrets and variables → Actions:

| Secret | Value |
|---|---|
| `EXCEL_ID` | The spreadsheet ID (the long string in the sheet URL) |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Full contents of the service-account JSON key file |
| `EBAY_CLIENT_ID` | eBay App ID |
| `EBAY_CLIENT_SECRET` | eBay Cert ID |
| `APIFY_TOKEN` | Apify API token (optional — enables China categories) |
| `APIFY_XIANYU_ACTOR` | Optional actor override |

### 4. Deploy
Push this repo. Trigger a manual run first (Actions → Daily Hardware Price Index → Run workflow) to verify before the cron takes over.

## Index methodology

- **Fixed baskets** (defined in `BASKETS` in `price_index.py`). Don't rename or swap items mid-series — that breaks comparability. Adding a new item is safe; it gets its own base date and joins the mean from that day.
- **Per-item price** = IQR-trimmed median of up to 60 active fixed-price USD listings. Median of active asks is a proxy for transaction prices (eBay restricts sold-price data to its Marketplace Insights partner program).
- **Category index** = `100 × mean(price_today / price_base)` across the basket, base = first observation. All three categories start at 100 and diverge from there.
- Items with fewer than 5 clean listings on a given day are skipped (recorded in the Actions log), and the index averages over whatever remains.
- **`DRAM Spot`** scrapes the free tables on the DRAMeXchange homepage (Session Average column) — this is TrendForce's own daily spot assessment, the closest thing to an industry benchmark that exists without their US$4K/yr membership. Only the *current-day* snapshot is free; your sheet becomes the historical archive, which is exactly why this pipeline appends daily. Chip spot updates daily; the module and GDDR tables update roughly weekly, so those items flatline between updates (harmless to the index). The scraper matches rows by substring and takes column 6, so it tolerates minor site tweaks; if TrendForce restructures the homepage, the Actions log will show "row not found" failures.
- No sample-size/IQR treatment applies to `DRAM Spot` (it's an assessed price, not a listing sample) — the Sample Size column shows "-".
- **China categories** (`DRAM (CN)`, `GPU (CN)`, `AI Hardware (CN)`) come from Xianyu/闲鱼 active listings in **CNY**. No FX conversion is needed for the index: each series is a base-100 ratio, so currency cancels out and CN/US series are directly comparable in *shape* on the same chart. Raw Data carries a Currency column so absolute prices stay unambiguous.
- Xianyu listings are noisier than eBay: buy-requests (求购/回收), rentals (出租), and accessory listings are filtered by CN token blacklist plus a per-item `min_price` floor, then IQR-trimmed. Expect CN series to still be jumpier — watch the sample-size column.
- If you're upgrading a sheet that already has v1 data: the header row auto-updates, but **delete the old chart once** so `ensure_chart` recreates it with all 6 series.

## Extending

- `fetch_ebay_prices()` is the only provider — plug your existing TrendForce/CFM DRAM spot scrapers in as an additional source by producing `(category, item) → median` pairs and merging into `todays`.
- To alert on big moves, bolt your Telegram alerting onto the DoD % values before `append_rows` — same pattern as your anomaly agent.

## Notes / caveats

- GitHub cron fires in UTC; `0 1 * * *` = 9:00 AM SGT. Expect occasional 5–15 min delays — GitHub schedules are best-effort.
- Scheduled workflows on free-tier repos are **auto-disabled after 60 days of no repo activity**; an occasional commit keeps it alive.
- The script is idempotent per day: if today's data already exists in Raw Data, it exits without duplicating.
- H100/A100 listings on eBay are thin and noisy; expect those series to be jumpier than consumer GPUs. Sample size is logged per row so you can judge reliability.
