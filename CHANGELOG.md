# Changelog — S&P 500 Valuation

## 2026-12-28 — Freshness wording, pinned requirements, guard tests (audit Tier 2 items 14+17)
- **Freshness labelling:** the header caption no longer says "refreshed daily" — it now reads "refreshed each NYSE trading day (weekday evenings; weekends and market holidays keep the prior batch)", and the history caption says "trading-day batch". The stale-snapshot warning (batch more than 2 weekdays old, `STALE_WEEKDAYS`) is unchanged in threshold and now names it; a Thursday batch before a Friday holiday correctly shows no warning on Monday (2 weekdays, Monday batch not due until evening) and warns Tuesday (3). No model, floor, grid or snapshot numbers changed; snapshot not rebuilt.
- **Requirements pinned** to known-good venv minors (`~=`, patch-only): streamlit 1.66, matplotlib 3.11, yfinance 1.7, pandas 3.1, requests 2.34, lxml 6.1 — a Cloud rebuild can no longer jump a minor silently.
- **Tests:** `tests/test_model_guards.py` grows 7 → 10 (ke−g floor boundary at exactly 2pp for Gordon/FCFE, publish gate as-is — full universe + ≥490, subset/truncated refused, stale threshold incl. holiday-adjacent Monday). Run with the project venv for full coverage; system python skips the yfinance/streamlit-dependent two.

## 2026-12-12 — Hygiene: schema validation, honest labels, guard tests
- **Snapshot schema validation (app):** `latest.json`/`history.json` are shape-checked on load (manifest keys, per-record keys, all 9 model keys, assumptions). A schema-invalid GitHub copy falls back to the bundled file; if both fail, the app shows an error naming the missing keys instead of a page of n/a. Current production files pass.
- **EV/EBITA relabelled EV/EBIT:** EBIT was always the actual input (amortization is not broken out); the model row, methodology, builder note and README now say EV/EBIT. Snapshot key `ev_ebita` unchanged. The other eight labels were checked against their formulas and confirmed.
- **Builder guards (next daily batch):** statement columns are chosen by majority of ever-populated fields, so a stub latest column no longer stitches into the models; income/balance-sheet fiscal years >1 apart are flagged as mixed statement years; missing FCFE components (D&A/capex/working capital) are named in fallbacks and all-three-missing makes FCFE N/A instead of net-income-plus-borrowing; beta is clipped to [-0.5, 3.0] with a note (snapshot max was 3.62; a genuine 0.0 beta is no longer replaced by 1.0). Resume cache is stamped with a model version — a mid-day code change no longer mixes vintages. Constituent fetch validates columns, 480-530 row band, ticker shape/uniqueness and populated name/sector before writing, and picks the Wikipedia table by columns, not position.
- **History chart:** lines break across >10-day batch gaps and missing values instead of connecting/dropping whole series; points beyond ±10x the latest price (BRK.B's pre-fix ~$531k mean) are off-scale with a caption count, history data untouched; every date stays labelled, type stepping 8→7→6→5pt as dates accrue past 70/110/160.
- **Tables:** value/upside columns are numeric (sort by value, not "$1,234" strings) with green/red upside colouring; sensitivity grids highlight the base-case cell. Matplotlib figures are closed after rendering. Dependencies pinned with floors/ceilings (requests/lxml declared for the constituent fetch). Modules renamed `models.py`→`models_v2.py`, `sp500_lib.py`→`sp500_lib_v2.py`. Guard tests in `tests/test_model_guards.py` (7 tests, synthetic, not in cron).
- Snapshot not rebuilt for this change: today's 503/503 batch stands; builder guards take effect on the next daily run.

## 2026-12-12 — Publish gate, honest staleness labelling, median-first breadth
- **Publish gate (builder):** production `latest.json`/`manifest.json`/`history.json` are now overwritten only by a full-universe run with ≥490 valued constituents, via temp-file-and-rename atomic writes. A `--subset` run or a mass-Yahoo-failure day exits non-zero with "PUBLISH REFUSED" and leaves production byte-identical, instead of replacing it with a partial snapshot whose manifest date would pass the daily push job's only check. A corrupt `history.json` now aborts the run loudly instead of being silently reset to empty (which would have wiped every accumulated history date).
- **Honest staleness labelling:** the caption now shows batch age (calendar days + weekdays), whether the data came via GitHub or the bundled local fallback, the recorded price-bar date(s), and the risk-free rate's actual source. The builder records `rf_source`/`rf_date` and per-record `price_date` (manifest carries the range) from the next batch on; batches built before this change read "source not recorded in this batch" / "price date not recorded in this batch" instead of claiming ^TNX or implying the batch date. A visible warning appears when the batch is more than 2 weekdays old.
- **Breadth median-first:** the headline is now median-model-above-price (54 names, 10.7%) with median upside −57.0%; mean-model-above-price (73, 14.5%) is secondary and labelled, since negative and blowout model values drag the mean. Histogram and sector breadth follow the median. Consensus and tightest-agreement tables now require ≥7 models (479 of 503 eligible) so thin coverage can't masquerade as agreement.
- Snapshot not rebuilt for this change: today's 503/503 batch stands; the new manifest fields populate on the next daily run.

## 2026-12-12 — Three valuation defects fixed: share-class gate, Gordon floor, TTM dividends
- **Share-class gate (builder):** price × statement shares is now cross-checked against market cap; if off by more than 2×, shares are rescaled to market cap ÷ price with a note on the record. BRK.B was valued on the A-share count against the B-share price — FCFE read $1,250,433, book value $498,823; now $846.50 and $337.69 against the $560.72 price. The gate also caught IBKR (3.8×), SNDK (7.8×), SKYD (4.6×) and TKO (2.4×), where the statement count covered only one class/float.
- **ke − g floor:** Gordon DDM and the FCFE terminal are N/A when ke − g < 2pp, with the reason in the record's fallbacks. HSY (ke 5.07%, g 5%) read $8,469.96 on a $179.65 stock; 86 names' Gordon is now N/A (coverage 419 → 315) and NOC's FCFE likewise (503 → 502). Disclosed in the methodology expander.
- **Dividends annualised by date:** trailing-12-month sums by ex-date replace "sum of last 4 payments", which understated monthly payers ~3× (Realty Income $1.089 → $3.254; Gordon $42.49 → $126.97) and double-counted semi-annual payers (FOX/FOXA/NWS/NWSA halved). 20 names with no payment in 12 months (BA, INTC, TDG specials, …) no longer get DDMs built on years-old payments; two-stage coverage 421 → 401. Dividend-growth CAGR now uses complete calendar years only.
- **Snapshot rebuilt same day** (503/503, batch stamped 2026-12-13 on the UTC clock, Friday closes) instead of waiting for Monday's job. Breadth moved with the poison removed: mean-model-above-price 91 → 73, median 66 → 54. No model value now exceeds 50× price. History points before today still carry the old numbers (BRK.B's history mean ~$549k) — left as computed; say the word if they should be restated.

## 2026-11-27 — Valuation history x-axis goes vertical; `use_container_width` migrated
- **History chart x-axis:** at 26 dates the 45 deg short labels from Nov 17 were crowding again, exactly as predicted. Every date is still labelled in short "Oct 25" form, now set vertically (90 deg) with a taller figure and a fixed bottom margin instead of `tight_layout`, which would clip them. Verified legible with zero overlapping labels at 26 dates (today) and in simulation at 60 and 70 dates; type steps down from 8pt to 7pt past 70 dates (clean to ~80, about mid-Feb 2027), after which it will need to shrink further.
- **`use_container_width` migration:** all 8 call sites in `app.py` (sensitivity grids, history table) now use `width="stretch"`, the replacement for the parameter deprecated in Streamlit 1.64. Behaviour unchanged. `requirements.txt` floor raised to `streamlit>=1.47`. Verified locally with AppTest: no exceptions, "Valuation history" renders for AAPL.

## 2026-11-17 — Valuation history x-axis dates legible again

- **History chart x-axis:** the chart labelled every batch date as a full
  "YYYY-MM-DD" string — 17 dates and growing, so the labels overlapped
  into an unreadable smear. Every date is now labelled in short
  "Oct 25" form, rotated 45°, with no skipping. Verified legible at
  17 dates; the labels will crowd again as history grows past ~30
  dates (early December), at which point vertical labels or a wider
  chart are the remaining options.

## 2026-11-11 — Snapshot loads from GitHub first, no redeploy needed

- **Remote-first snapshot loading:** the app now fetches
  `data/snapshot/latest.json` and `data/snapshot/history.json` from their
  raw GitHub URLs first (the USMS options-history pattern), falling back
  to the bundled local files when the fetch fails or the app is offline —
  a failed fetch never crashes the app. The "Last batch loaded" caption
  therefore shows the newest batch pushed to the repo, not the batch
  bundled at deploy time: the live app was 8 days stale (showing the
  Nov 3 batch while GitHub already had Nov 10) because a redeploy was
  the only way a new batch reached it.
- **Hourly refresh:** both loaders carry `ttl=3600`, so a newly pushed
  batch appears within an hour of landing on `main` — without a TTL the
  cache would have held the first-loaded batch for the app's whole
  lifetime and a reboot would still have been required.

## 2026-10-30 — Market breadth tab and valuation history

- **Market breadth tab:** a second tab beside Ticker lookup, computed from
  the latest snapshot for all 503 constituents — headline breadth (share
  of names whose mean model value sits above price), a histogram of mean
  model value vs price, a sector breadth table (median upside and share
  above price per GICS sector), consensus tables (every model on the same
  side of the price), and the ten names whose models agree most tightly.
  The tab states plainly that present-value models sit structurally below
  market prices, so a negative mean upside is the norm — read breadth as
  the distribution and its movement, not the level.
- **Valuation history:** each ticker's lookup page now charts price, mean
  model value and median model value across past snapshots, with a
  date × price / mean / median table. History is rebuilt from the
  snapshot's own GitHub history back to launch (2026-10-25) and stored in
  `data/snapshot/history.json`; the daily build script appends each new
  batch to it, so the series grows on its own.
- **Histogram window:** breadth upside is shown clipped to −100% to +100%
  with out-of-window counts in the caption — a handful of names have
  extreme means from single-model blowouts in the snapshot itself
  (BRK.B per-share fundamentals, one outsized Gordon value), and an
  unclipped axis hid the whole distribution behind them.

## 2026-10-25 — Mean / median / mode lines on the chart

- The valuation range chart now also draws vertical lines for the mean, median
  and mode of the plotted model values: mean black solid, median navy
  dash-dot, mode olive dotted, each labelled with its value in the legend
  alongside the red dashed price line. Mode is the most common
  whole-dollar-rounded value; when no value repeats, no mode line is drawn
  and a note under the chart says so.

## 2026-10-25 — Distinct chart markers

- The valuation range chart now gives every model its own marker and colour:
  Gordon DDM a yellow star, two-stage DDM a blue square, FCFE a red triangle,
  P/E comps a green circle, P/B comps a purple diamond, EV/EBITA an orange
  pentagon, book value a cyan hexagon, liquidation a magenta X, replacement
  cost a brown down-triangle. Previously every model plotted as the same dot.

## 2026-10-25 — Title renamed

- App title changed to "S&P 500 - Equity Valuation: 9 Models" (main page heading
  and browser tab; changelog tab retitled to match).

## 2026-10-25 — Changelog page, batch timestamp, disclaimer

- Changelog as its own page (USMS / Portfolio Lab pattern): a Changelog link under
  the title opens a separate page rendering this file, with a back-to-dashboard
  link. The auto-generated sidebar page nav is hidden by CSS.
- Header now shows when the last batch was loaded, date and time
  ("Last batch loaded 2026-10-25 03:24 EDT"), recorded by the daily batch in the
  snapshot manifest; older snapshots without a timestamp fall back to the date.
- Red disclaimer under the title: "For educational and experimental purposes
  only. Not investment advice."

## 2026-10-25 — S&P 500 app launch

- The September 6-ticker study scaled to a live Streamlit app covering all 503
  S&P 500 constituents, refreshed by a daily batch (weekdays 18:00 ET).
- First snapshot (2026-10-25, risk-free 4.99% from ^TNX, ERP 4.5%): 503 of 503
  constituents valued. Coverage: Gordon DDM 419, two-stage DDM 420, FCFE 503,
  P/E comps 478, P/B comps 472, EV/EBITA 454, book / liquidation / replacement
  cost 503.
- Ticker lookup with a 9-model table versus price, a valuation range chart with
  a price line, sector-median anchors for the relative models, and Gordon +
  FCFE sensitivity grids computed live from stored inputs.
- Systematic assumptions (no hand peers): Gordon g 5%; dividend growth from the
  5-year dividend CAGR clipped at 18%; FCFE growth from the 5-year FCFE CAGR
  clipped at 20%; sector medians from the snapshot itself, index-wide median
  when a sector has fewer than 5 valid names.
- Data source: Yahoo Finance (yfinance). Two tickers (FDS, FERG) fall back to
  their newest fully-populated statement column (FY2025) and are flagged in the
  snapshot. MU values use FY2026 fundamentals (year ended 2026-08-31).

## 2026-09-25 — Original study: 9 models × 6 mega-caps

- Nine models across three families — present value (Gordon DDM, two-stage DDM,
  FCFE), relative multiples (P/E, P/B, EV/EBITA), asset-based (book value,
  liquidation, replacement cost) — applied to NVDA, AMD, MU, AAPL, META and
  GOOG, with the full workbook (see the repo's docs and the September
  snapshot).
- Finding that carried through to the S&P 500 app: present-value models sit
  well below market prices while relative multiples sit near or above them —
  the honest output is a wide range, not a single target price.
