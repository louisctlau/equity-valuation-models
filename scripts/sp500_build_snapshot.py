#!/usr/bin/env python3
"""Build the S&P 500 valuation snapshot (daily batch).

Pass 1: per ticker, fetch yfinance statements/info/dividends/price,
map to the study's engine names, apply systematic assumptions, compute
Category 1 + 3 models via scripts/models_v2.py. Results are written
incrementally to data/snapshot/snapshot_work/<TICKER>.json, so a rerun
resumes instead of restarting (rate-limit safety).

Pass 2: sector medians (GICS sector, from the snapshot's own info
multiples; index-wide median if a sector has < 5 valid names) and
Category 2 models per ticker.

Output: data/snapshot/latest.json (the app's only input) +
data/snapshot/manifest.json (run metadata) + data/snapshot/runs.csv.
Publishing is gated: only a full-universe run with >= 490 valued
constituents overwrites the production files (atomically); subset or
partial runs exit non-zero and leave production untouched.

Usage: python scripts/sp500_build_snapshot.py [--subset N] [--force]
       [--skip-constituents]   (constituent refresh is a separate step:
       run scripts/sp500_fetch_constituents.py first, or daily before this)
"""
import argparse
import csv
import json
import os
import statistics
import sys
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import warnings

warnings.filterwarnings("ignore")
import yfinance as yf

import sp500_lib_v2 as L
from models_v2 import (MIN_KE_G_SPREAD, annualized_dividend, book_value,
                       cost_of_equity, ddm_gordon, ddm_two_stage, fcfe_base,
                       fcfe_components, fcfe_model, liquidation,
                       replacement_cost, rescale_shares, shares_out)

ROOT = Path(__file__).resolve().parent.parent
SP = ROOT / "data" / "sp500"
SNAP = ROOT / "data" / "snapshot"
WORK = SNAP / "snapshot_work"
WORK.mkdir(parents=True, exist_ok=True)

SLEEP_BETWEEN = 0.5

# Publish gate: production latest.json/manifest.json/history.json are
# only overwritten by a full-universe run with at least this many
# successfully valued constituents. A --subset run or a mass Yahoo
# failure day must never replace the production snapshot with a
# partial one (the daily push job's only check is the manifest date,
# which a partial run would still satisfy).
MIN_PUBLISH_OK = 490


def atomic_write_text(path, text):
    """Write via a temp file in the same directory + os.replace, so an
    interrupted run can never leave a truncated/corrupt production
    file behind for the app to fall back from."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def publish_refusal(subset, universe, full_universe, ok):
    """Return a refusal message if this run must not publish, else None."""
    if subset:
        return (f"--subset {subset} run ({ok} valued) must not overwrite "
                "the production snapshot")
    if universe != full_universe:
        return (f"universe is {universe}, expected the full "
                f"{full_universe} constituents")
    if ok < MIN_PUBLISH_OK:
        return (f"only {ok} of {universe} constituents valued "
                f"(< {MIN_PUBLISH_OK} publish floor) — likely a mass "
                "Yahoo failure; keeping the previous production snapshot")
    return None


def load_history_checked(path):
    """Load history.json, aborting loudly if it exists but is corrupt.

    The old behaviour silently reset a corrupt history to empty,
    wiping every accumulated date on the next run. History is
    irreplaceable (past batches can't be recomputed), so a parse or
    shape failure is fatal and leaves every production file untouched.
    """
    if not path.exists():
        return {"dates": [], "tickers": {}}
    try:
        hist = json.loads(path.read_text())
    except Exception as e:
        raise SystemExit(
            f"ABORT: {path} exists but does not parse "
            f"({type(e).__name__}: {e}). Refusing to reset valuation "
            "history to empty; fix or restore the file, then rerun.")
    if (not isinstance(hist, dict)
            or not isinstance(hist.get("dates"), list)
            or not isinstance(hist.get("tickers"), dict)):
        raise SystemExit(
            f"ABORT: {path} parsed but has an unexpected shape "
            "(expected {'dates': [...], 'tickers': {...}}). Refusing "
            "to overwrite valuation history; inspect the file, then rerun.")
    return hist


def fetch_ticker(ysym):
    tk = yf.Ticker(ysym)
    inc = L.map_statement(tk.get_income_stmt(), L.INC_NAMES)
    bs = L.map_statement(tk.get_balance_sheet(), L.BS_NAMES)
    cf = L.map_statement(tk.get_cashflow(), L.CF_NAMES)
    info = tk.get_info() or {}
    divs = tk.dividends
    div_list = []
    if divs is not None and len(divs):
        div_list = [[str(d.date()), float(v)] for d, v in divs.items()]
    price = None
    price_date = None
    try:
        hist = tk.history(period="5d")
        if hist is not None and not hist.empty:
            price = float(hist["Close"].iloc[-1])
            # The bar's own date, not the batch date: on a holiday
            # rerun the last close is days old and must not wear
            # today's stamp in the manifest.
            price_date = str(hist.index[-1].date())
    except Exception:
        pass
    if price is None:
        price = (info.get("currentPrice") or info.get("regularMarketPrice")
                 or info.get("previousClose"))
        price_date = None
    return inc, bs, cf, info, div_list, price, price_date


def build_record(meta, inc, bs, cf, info, div_list, price, rf, glob,
                 price_date=None):
    fy, inc_d = L.latest_mapped(inc)
    bs_y, bs_d = L.latest_mapped(bs)
    cf_y, cf_d = L.latest_mapped(cf)
    if fy is None or not inc_d or not bs_d:
        raise ValueError("missing latest statements")
    fallbacks_pre = []
    for label, chosen, m in (("income", fy, inc), ("balance sheet", bs_y, bs),
                             ("cash flow", cf_y, cf)):
        if m and chosen != sorted(m.keys())[-1]:
            fallbacks_pre.append(
                f"{label} uses {chosen}; latest column "
                f"{sorted(m.keys())[-1]} was a stub/empty in Yahoo's feed")
    # Mixed statement years: income and balance sheet from fiscal years
    # more than a year apart means the models stitch different eras
    # (e.g. a fresh stub income column against an old balance sheet).
    try:
        if abs(int(str(fy)[:4]) - int(str(bs_y)[:4])) > 1:
            fallbacks_pre.append(
                f"mixed statement years: income FY end {fy}, balance "
                f"sheet {bs_y}, cash flow {cf_y}")
    except (TypeError, ValueError):
        pass
    raw = {"dividends": div_list,
           "valuation_date": str(date.today()),
           "dilutedShares": bs_d.get("Ordinary Shares Number")
                            or info.get("sharesOutstanding")}
    c = {"raw": raw, "info": info, "inc": inc_d, "bs": bs_d, "cf": cf_d}
    ke, beta = cost_of_equity(info, rf, L.ERP)
    sh = shares_out(c)
    # Share-class gate: the statement share count can belong to a
    # different class than the price (BRK.B: A-share count against the
    # B-share price put every per-share model ~1,500x too large).
    # Cross-check price x shares against market cap; if off by more
    # than 2x either way, rescale shares into price-class units so the
    # per-share models stay live and sane. Generic: catches any future
    # dual-class mismatch, not just BRK.B.
    sh, share_ratio = rescale_shares(price, sh, info.get("marketCap"))
    share_note = None
    if share_ratio is not None:
        share_note = ("shares rescaled to market cap / price "
                      "(statement share count inconsistent with the "
                      f"priced share class, "
                      f"{max(share_ratio, 1 / share_ratio):,.1f}x off)")
    d0 = annualized_dividend(c)

    # Systematic assumptions.
    div_g1, div_note = L.div_g1_rule(div_list)
    # FCFE growth: 5y CAGR of the annual FCFE base.
    bases = {}
    for y in sorted(cf.keys()):
        ci = {k: v for k, v in inc.get(y, {}).items() if v is not None}
        cc = {k: v for k, v in cf.get(y, {}).items() if v is not None}
        if ci and cc:
            base_y = fcfe_base({"inc": ci, "cf": cc})
            if base_y is not None:  # all-three-missing years are not bases
                bases[y] = base_y
    byears = sorted(bases.keys())[-6:]
    fcfe_g, fcfe_note = L.FCFE_G_FALLBACK, "fallback"
    if len(byears) >= 2:
        g = L.cagr(bases[byears[0]], bases[byears[-1]], len(byears) - 1)
        if g is not None:
            fcfe_g, fcfe_note = max(0.0, min(g, L.FCFE_G_CAP)), "5y FCFE CAGR clipped"
        else:
            fcfe_note = "fallback: non-positive FCFE base year"

    models, notes = {}, []
    if d0 > 0:
        models["ddm_gordon"] = ddm_gordon(c, ke, L.GORDON_G)
        models["ddm_two_stage"] = ddm_two_stage(c, ke, div_g1, L.STABLE_G)
    else:
        models["ddm_gordon"] = None
        models["ddm_two_stage"] = None
        notes.append("DDM N/A: pays no dividend")
    models["fcfe"] = fcfe_model(c, ke, fcfe_g, L.TERMINAL_G, sh)
    models["book_value"] = book_value(c, sh)
    liq = liquidation(c, sh, glob["liquidation_schedule"])
    models["liquidation"] = liq["per_share"] if liq else None
    models["replacement_cost"] = replacement_cost(c, sh, glob["replacement_params"])

    equity = (bs_d.get("Stockholders Equity")
              or bs_d.get("Total Equity Gross Minority Interest")
              or bs_d.get("Common Stock Equity"))
    ebit = inc_d.get("EBIT") or inc_d.get("Operating Income")
    ev = info.get("enterpriseValue")
    fallbacks = list(fallbacks_pre)
    if share_note:
        fallbacks.append(share_note)
    if d0 > 0 and ke - L.GORDON_G < MIN_KE_G_SPREAD:
        fallbacks.append(
            f"Gordon DDM N/A: ke-g spread {100 * (ke - L.GORDON_G):.2f}pp "
            f"below the {100 * MIN_KE_G_SPREAD:.0f}pp floor")
    if ke - L.TERMINAL_G < MIN_KE_G_SPREAD and fcfe_base(c) is not None:
        fallbacks.append(
            f"FCFE N/A: ke-terminal-g spread "
            f"{100 * (ke - L.TERMINAL_G):.2f}pp below the "
            f"{100 * MIN_KE_G_SPREAD:.0f}pp floor")
    if "Total Liabilities Net Minority Interest" not in bs_d:
        fallbacks.append("liabilities via assets-minus-equity")
    if info.get("beta") is None:
        fallbacks.append("beta=1.0")
    elif float(info["beta"]) != beta:
        fallbacks.append(
            f"beta clipped {float(info['beta']):.2f} -> {beta:.2f} "
            "(sane band -0.5 to 3.0) for cost of equity")
    if bs_d.get("Ordinary Shares Number") is None:
        fallbacks.append("shares via info sharesOutstanding")
    if cf_d.get("Issuance Of Debt") is None:
        fallbacks.append("debt issuance treated as 0 in FCFE base")
    # FCFE components that silently defaulted to 0 get named; all three
    # missing makes the model N/A (fcfe_base returns None).
    comp = fcfe_components(c)
    missing = [label for key, label in
               (("da", "D&A"), ("capex", "capex"),
                ("dwc", "working-capital change")) if comp[key] is None]
    if len(missing) == 3:
        fallbacks.append(
            "FCFE N/A: D&A, capex and working-capital change all "
            "missing from the cash-flow statement")
    else:
        for label in missing:
            fallbacks.append(f"{label} treated as 0 in FCFE base")

    return {
        "ticker": meta["symbol"], "yahoo_symbol": meta["yahoo_symbol"],
        "name": meta["name"], "sector": meta["sector"],
        "sub_industry": meta["sub_industry"],
        "price": price, "price_date": price_date,
        "fy_end": fy, "beta": beta, "ke": ke, "rf": rf,
        "shares": sh, "dividend_ann": d0, "fcfe_base": fcfe_base(c),
        "assumptions": {"gordon_g": L.GORDON_G, "div_g1": div_g1,
                        "div_g1_note": div_note, "fcfe_g": fcfe_g,
                        "fcfe_g_note": fcfe_note, "stable_g": L.STABLE_G,
                        "terminal_g": L.TERMINAL_G, "erp": L.ERP},
        "cat2_inputs": {
            "eps": info.get("trailingEps"),
            "bvps": (equity / sh) if equity is not None and sh else None,
            "ebit": ebit,
            "equity": equity,
            "debt": bs_d.get("Total Debt") or info.get("totalDebt"),
            "cash": (bs_d.get("Cash And Cash Equivalents")
                     or bs_d.get("Cash Cash Equivalents And Short Term Investments")
                     or info.get("totalCash")),
            "trailingPE": info.get("trailingPE"),
            "priceToBook": info.get("priceToBook"),
            "ev_ebit": (ev / ebit) if ev and ebit and ebit > 0 else None,
        },
        "models": models, "notes": notes, "fallbacks": fallbacks,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--subset", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    consts = json.loads((SP / "constituents.json").read_text())
    full_universe = len(consts)
    if args.subset:
        consts = consts[:args.subset]
    glob = json.loads((ROOT / "assumptions" / "global.json").read_text())
    today = str(date.today())

    rf, rf_source, rf_date = None, None, None
    try:
        tnx = yf.Ticker("^TNX").history(period="5d")
        if not tnx.empty:
            rf = float(tnx["Close"].iloc[-1]) / 100
            rf_source = "^TNX"
            rf_date = str(tnx.index[-1].date())
    except Exception:
        rf = None
    if rf is None:
        rf = glob["risk_free_fallback"]
        rf_source = "fallback"
        print("WARN: ^TNX failed, using fallback rf", rf)
    print(f"rf={rf:.4%}  universe={len(consts)}  date={today}", flush=True)

    ok, failed = [], []
    for i, meta in enumerate(consts, 1):
        wpath = WORK / f"{meta['symbol']}.json"
        if not args.force and wpath.exists():
            try:
                cached = json.loads(wpath.read_text())
            except Exception:
                cached = {}
            # Resume only from today's cache built by the same model
            # version: a code change mid-day must not mix vintages.
            if (cached.get("snapshot_date") == today
                    and cached.get("model_version") == L.MODEL_VERSION):
                ok.append(meta["symbol"])
                continue
        rec = None
        for attempt in range(3):
            try:
                inc, bs, cf, info, div_list, price, price_date = \
                    fetch_ticker(meta["yahoo_symbol"])
                rec = build_record(meta, inc, bs, cf, info, div_list, price,
                                   rf, glob, price_date=price_date)
                break
            except Exception as e:
                print(f"  {meta['symbol']} attempt {attempt+1}: {type(e).__name__} {str(e)[:100]}", flush=True)
                time.sleep(5 if attempt == 0 else 15)
        if rec is None:
            failed.append(meta["symbol"])
        else:
            rec["snapshot_date"] = today
            rec["model_version"] = L.MODEL_VERSION
            wpath.write_text(json.dumps(rec, indent=1))
            ok.append(meta["symbol"])
        if i % 50 == 0:
            print(f"  ...{i}/{len(consts)} ok={len(ok)} failed={len(failed)}", flush=True)
        time.sleep(SLEEP_BETWEEN)

    # Pass 2: sector medians + Category 2.
    records = {}
    for sym in ok:
        try:
            records[sym] = json.loads((WORK / f"{sym}.json").read_text())
        except Exception:
            pass
    by_sector = {}
    for r in records.values():
        by_sector.setdefault(r["sector"], []).append(r)

    def median_for(sector, key):
        vals = [r["cat2_inputs"][key] for r in by_sector.get(sector, [])]
        med = L.median_or_none(vals)
        n = len([v for v in vals if v is not None and v > 0])
        if med is None or n < L.SECTOR_MIN_COUNT:
            allv = [r["cat2_inputs"][key] for r in records.values()]
            med = L.median_or_none(allv)
            return med, "index"
        return med, "sector"

    medians = {}
    for sector in by_sector:
        medians[sector] = {}
        for key in ("trailingPE", "priceToBook", "ev_ebit"):
            med, src = median_for(sector, key)
            medians[sector][key] = {"value": med, "source": src}

    for r in records.values():
        ci, sh, med = r["cat2_inputs"], r["shares"], medians[r["sector"]]
        pe_m, pb_m, ev_m = med["trailingPE"]["value"], med["priceToBook"]["value"], med["ev_ebit"]["value"]
        eps, bvps = ci["eps"], ci["bvps"]
        r["models"]["pe_comps"] = (pe_m * eps) if (pe_m and eps and eps > 0) else None
        if not (pe_m and eps and eps > 0):
            r["notes"].append("P/E comps N/A: no valid sector median or EPS<=0")
        eq = ci["equity"]
        r["models"]["pb_comps"] = (pb_m * bvps) if (pb_m and eq and eq > 0 and sh) else None
        if not (pb_m and eq and eq > 0 and sh):
            r["notes"].append("P/B comps N/A: no valid sector median or equity<=0")
        ebit = ci["ebit"]
        if ev_m and ebit and ebit > 0 and sh:
            ev = ev_m * ebit
            r["models"]["ev_ebita"] = (ev - (ci["debt"] or 0) + (ci["cash"] or 0)) / sh
        else:
            r["models"]["ev_ebita"] = None
            r["notes"].append("EV/EBIT N/A: no valid sector median or EBIT<=0")
        r["sector_medians"] = medians[r["sector"]]

    model_keys = ["ddm_gordon", "ddm_two_stage", "fcfe", "pe_comps",
                  "pb_comps", "ev_ebita", "book_value", "liquidation",
                  "replacement_cost"]
    coverage = {k: sum(1 for r in records.values() if r["models"].get(k) is not None)
                for k in model_keys}

    # Publish gate + history check BEFORE any production file is
    # touched: a refused publish leaves latest/manifest/history/runs
    # exactly as they were and exits non-zero, so the daily job
    # reports failure instead of pushing a partial snapshot whose
    # manifest date would pass its only check.
    refusal = publish_refusal(args.subset, len(consts), full_universe,
                              len(records))
    if refusal:
        print(f"PUBLISH REFUSED: {refusal}. Production snapshot "
              "unchanged.", flush=True)
        sys.exit(1)
    hist_path = SNAP / "history.json"
    hist = load_history_checked(hist_path)

    price_dates = sorted(r["price_date"] for r in records.values()
                         if r.get("price_date"))
    manifest = {"snapshot_date": today,
                "snapshot_datetime":
                    datetime.now(ZoneInfo("America/Toronto")).isoformat(timespec="minutes"),
                "rf": rf, "rf_source": rf_source, "rf_date": rf_date,
                "price_date": price_dates[-1] if price_dates else None,
                "price_date_min": price_dates[0] if price_dates else None,
                "erp": L.ERP,
                "universe": len(consts), "ok": len(records),
                "failed": failed, "coverage": coverage}
    atomic_write_text(SNAP / "latest.json", json.dumps(
        {"manifest": manifest, "tickers": records}, indent=1))
    atomic_write_text(SNAP / "manifest.json", json.dumps(manifest, indent=1))

    # Append today's per-ticker price/mean/median to the history file the
    # app's valuation-history chart reads. Re-running a date overwrites
    # that date instead of duplicating it. (hist was loaded and
    # validated above, before publishing.)
    if today not in hist["dates"]:
        hist["dates"].append(today)
    for sym, r in records.items():
        vals = [v for v in r["models"].values() if v is not None]
        hist["tickers"].setdefault(sym, {})[today] = {
            "price": round(r["price"], 2) if r["price"] else None,
            "mean": round(statistics.mean(vals), 2) if vals else None,
            "median": round(statistics.median(vals), 2) if vals else None,
            "n": len(vals)}
    atomic_write_text(hist_path, json.dumps(hist, indent=1))
    runs = SNAP / "runs.csv"
    new = not runs.exists()
    with open(runs, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["date", "universe", "ok", "failed_n", "rf"])
        w.writerow([today, len(consts), len(records), len(failed), rf])
    print(f"DONE ok={len(records)} failed={len(failed)}")
    print("coverage:", coverage)
    if failed:
        print("failed:", failed)


if __name__ == "__main__":
    main()
