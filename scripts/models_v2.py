"""Equity valuation engine — 3 categories, 9 models.

Category 1 — Present value (discounted at cost of equity, CAPM):
  ddm_gordon     Constant-growth (Gordon) dividend discount model
  ddm_two_stage  Two-stage dividend discount model (5y high growth + stable)
  fcfe           Free-cash-flow-to-equity model (5y projection + Gordon terminal)

Category 2 — Multiplier / relative value (peer medians):
  pe_comps       Peer median trailing P/E x company TTM EPS
  pb_comps       Peer median P/B x company book value per share
  ev_ebita       Peer median EV/EBIT x company EBIT (-> EV -> equity -> /share)
                 Labelled EV/EBIT in the app: EBIT is what is actually
                 used (amortization is not broken out, so no EBITA).

Category 3 — Asset-based:
  book_value     Total stockholders' equity / diluted shares
  liquidation    Asset recovery schedule (stated discounts) less all liabilities
  replacement    Current assets @1.0x + PPE @1.35x + other tangible NCA @1.15x
                 less liabilities (stated construction-cost inflation assumption)

Reads:  data/raw/<TICKER>.json, data/raw/peers/<TICKER>.json,
        data/raw/market.json, assumptions/global.json,
        assumptions/peers.json, assumptions/<TICKER>.json
"""
import json
import statistics
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Minimum ke - g spread for Gordon-type terminals. Below this the
# 1/(ke-g) term explodes (HSY: ke 5.07%, g 5% -> $8,470 on a $180
# stock), so the model is N/A instead of a meaningless number.
MIN_KE_G_SPREAD = 0.02

# Sane band for Yahoo betas. Wild prints (the Dec 2026 snapshot max was
# 3.62) flow straight into CAPM ke; a large negative beta puts ke below
# the risk-free rate. Clip rather than trust, and let the caller note it.
BETA_MIN, BETA_MAX = -0.5, 3.0


def _get(row, *names):
    for n in names:
        v = row.get(n)
        if v is not None:
            return v
    return None


def load_company(ticker):
    d = json.loads((ROOT / "data" / "raw" / f"{ticker}.json").read_text())
    inc, bs, cf = d["financials"], d["balance_sheet"], d["cashflow"]
    yi = sorted(inc.keys())[-1]
    yb = sorted(bs.keys())[-1]
    yc = sorted(cf.keys())[-1]
    return {
        "raw": d, "info": d["info"],
        "year": yi,
        "price": d.get("lastClose5d") or d["info"].get("currentPrice"),
        "inc": inc[yi], "bs": bs[yb], "cf": cf[yc],
    }


def load_global():
    return json.loads((ROOT / "assumptions" / "global.json").read_text())


def load_ticker_assumptions(ticker):
    return json.loads((ROOT / "assumptions" / f"{ticker}.json").read_text())


def cost_of_equity(info, rf, erp):
    """CAPM ke with beta clipped to [BETA_MIN, BETA_MAX].

    Missing beta defaults to 1.0 (caller notes it); a genuine 0.0 beta
    is kept as 0.0, not silently replaced by 1.0. Returns (ke, beta)
    where beta is the clipped value actually used, so the caller can
    note when clipping changed it."""
    raw = info.get("beta")
    beta = 1.0 if raw is None else max(BETA_MIN, min(BETA_MAX, float(raw)))
    return rf + beta * erp, beta


def rescale_shares(price, shares, mktcap):
    """Share-class gate: cross-check price x shares against market cap.

    The statement share count can belong to a different class than the
    price (BRK.B: A-share count against the B-share price put every
    per-share model ~1,500x too large). If price x shares is off from
    market cap by more than 2x either way, rescale shares into
    price-class units (mktcap / price). Returns (shares, ratio) where
    ratio is mktcap / (price x shares) when rescaled, else None."""
    if price and shares and mktcap:
        ratio = mktcap / (price * shares)
        if ratio > 2 or ratio < 0.5:
            return mktcap / price, ratio
    return shares, None


def shares_out(c):
    return (c["raw"].get("dilutedShares")
            or c["bs"].get("Ordinary Shares Number")
            or c["info"].get("sharesOutstanding"))


def annualized_dividend(c, asof=None):
    """Trailing-12-month dividends summed by ex-date.

    Summing the last 4 payments assumes quarterly payers: it understates
    monthly payers ~3x (Realty Income read $1.089 vs ~$3.26 true) and
    overstates semi-annual/annual payers. Anchor defaults to the raw
    valuation_date, else the latest dividend date.
    """
    divs = c["raw"].get("dividends") or []
    if not divs:
        return 0.0
    if asof is None:
        asof = c["raw"].get("valuation_date") or max(str(d)[:10] for d, _ in divs)
    anchor = date.fromisoformat(str(asof)[:10])
    lo = anchor - timedelta(days=365)
    return sum(v for d, v in divs
               if lo < date.fromisoformat(str(d)[:10]) <= anchor)


# ---------------------------------------------------------------- category 1

def ddm_gordon(c, ke, g):
    """V0 = D1 / (ke - g). N/A unless D0 > 0 and ke - g clears the
    MIN_KE_G_SPREAD floor (near the singularity the value explodes)."""
    d0 = annualized_dividend(c)
    if d0 <= 0 or ke - g < MIN_KE_G_SPREAD:
        return None
    return d0 * (1 + g) / (ke - g)


def ddm_two_stage(c, ke, g1, g2, years=5):
    """High dividend growth g1 for `years`, then Gordon at g2."""
    d0 = annualized_dividend(c)
    if d0 <= 0 or ke <= g2:
        return None
    pv = 0.0
    d = d0
    for t in range(1, years + 1):
        d *= (1 + g1)
        pv += d / (1 + ke) ** t
    tv = d * (1 + g2) / (ke - g2)
    pv += tv / (1 + ke) ** years
    return pv


def fcfe_components(c):
    """Raw FCFE inputs, None where the statement row is missing.

    capex is the signed cash-flow row (negative outflow); dwc is the
    signed cash impact of the working-capital change."""
    return {
        "ni": _get(c["inc"], "Net Income"),
        "da": _get(c["cf"], "Depreciation And Amortization",
                   "Depreciation Amortization Depletion"),
        "capex": _get(c["cf"], "Capital Expenditure"),
        "dwc": _get(c["cf"], "Change In Working Capital"),
        "issued": _get(c["cf"], "Issuance Of Debt", "Long Term Debt Issued",
                       "Net Issuance Of Debt"),
        "repaid": _get(c["cf"], "Repayment Of Debt",
                       "Long Term Debt Payments"),
    }


def fcfe_base(c):
    """FCFE0 = NI + D&A + capex_row(neg) + wc_change_row + net borrowing.

    A single missing component defaults to 0 (the builder notes each
    one), but if capex, D&A and the working-capital change are ALL
    missing the base is just net income plus borrowing — a fabricated
    FCFE — so it is None (model N/A) instead."""
    k = fcfe_components(c)
    if k["da"] is None and k["capex"] is None and k["dwc"] is None:
        return None
    return sum(v or 0 for v in k.values())


def fcfe_model(c, ke, g_5y, g_terminal, shares, years=5):
    """Project FCFE years 1-5 at g_5y, Gordon terminal at g_terminal."""
    f0 = fcfe_base(c)
    if (f0 is None or ke - g_terminal < MIN_KE_G_SPREAD
            or shares is None or shares <= 0):
        return None
    pv, f = 0.0, f0
    for t in range(1, years + 1):
        f *= (1 + g_5y)
        pv += f / (1 + ke) ** t
    tv = f * (1 + g_terminal) / (ke - g_terminal)
    pv += tv / (1 + ke) ** years
    return pv / shares


# ---------------------------------------------------------------- category 2

def peer_median(ticker, key):
    d = json.loads((ROOT / "data" / "raw" / "peers" / f"{ticker}.json").read_text())
    vals = []
    for p, pd_ in d["data"].items():
        if key == "ev_ebit":
            ev = pd_["info"].get("enterpriseValue")
            ebit = pd_.get("ebit")
            if ev and ebit and ebit > 0:
                vals.append(ev / ebit)
        else:
            v = pd_["info"].get(key)
            if v is not None and v > 0:
                vals.append(v)
    return statistics.median(vals) if vals else None


def pe_comps(c, ticker):
    med = peer_median(ticker, "trailingPE")
    eps = c["info"].get("trailingEps")
    if med is None or eps is None or eps <= 0:
        return None
    return med * eps


def pb_comps(c, ticker, shares):
    med = peer_median(ticker, "priceToBook")
    equity = _get(c["bs"], "Stockholders Equity",
                  "Total Equity Gross Minority Interest",
                  "Common Stock Equity")
    if med is None or equity is None or not shares:
        return None
    return med * (equity / shares)


def ev_ebita(c, ticker, shares):
    """Peer median EV/EBIT x company EBIT -> EV -> equity/share.
    (Key stays ev_ebita for snapshot compatibility; the app labels it
    EV/EBIT because EBIT is the actual input.)"""
    med = peer_median(ticker, "ev_ebit")
    ebit = _get(c["inc"], "EBIT", "Operating Income")
    if med is None or ebit is None or ebit <= 0 or not shares:
        return None
    ev = med * ebit
    debt = _get(c["bs"], "Total Debt") or c["info"].get("totalDebt") or 0
    cash = (_get(c["bs"], "Cash And Cash Equivalents",
                 "Cash Cash Equivalents And Short Term Investments")
            or c["info"].get("totalCash") or 0)
    return (ev - debt + cash) / shares


# ---------------------------------------------------------------- category 3

def total_liabilities(c):
    tl = _get(c["bs"], "Total Liabilities Net Minority Interest", "Total Liab")
    if tl is not None:
        return tl
    ta = _get(c["bs"], "Total Assets")
    te = _get(c["bs"], "Total Equity Gross Minority Interest",
              "Stockholders Equity")
    if ta is not None and te is not None:
        return ta - te
    return None


def book_value(c, shares):
    equity = _get(c["bs"], "Stockholders Equity",
                  "Total Equity Gross Minority Interest",
                  "Common Stock Equity")
    if equity is None or not shares:
        return None
    return equity / shares


def liquidation(c, shares, schedule):
    """Sum(asset x recovery rate) - total liabilities, per share."""
    if not shares:
        return None
    bs = c["bs"]
    buckets = [
        (["Cash And Cash Equivalents",
          "Cash Cash Equivalents And Short Term Investments"], "cash"),
        (["Other Short Term Investments"], "st_investments"),
        (["Accounts Receivable", "Receivables",
          "Net Accounts Receivable"], "receivables"),
        (["Inventory"], "inventory"),
        (["Other Current Assets", "Prepaid Assets"], "other_ca"),
        (["Net PPE"], "ppe"),
        (["Goodwill"], "goodwill"),
        (["Other Intangible Assets"], "intangibles"),
        (["Other Non Current Assets", "Investments And Advances",
          "Other Investments"], "other_nca"),
    ]
    recoverable = 0.0
    detail = {}
    for names, key in buckets:
        v = _get(bs, *names) or 0
        rate = schedule.get(key, 0)
        recoverable += v * rate
        detail[key] = {"gross": v, "rate": rate}
    tl = total_liabilities(c)
    if tl is None:
        return None
    net = recoverable - tl
    return {"per_share": net / shares, "recoverable": recoverable,
            "liabilities": tl, "net": net, "detail": detail}


def replacement_cost(c, shares, params):
    """Tangible assets at replacement multiples less liabilities, per share."""
    if not shares:
        return None
    bs = c["bs"]
    ca = _get(bs, "Current Assets") or 0
    ppe = _get(bs, "Net PPE") or 0
    goodwill = _get(bs, "Goodwill") or 0
    intang = _get(bs, "Other Intangible Assets",
                  "Goodwill And Other Intangible Assets") or 0
    if intang == (_get(bs, "Goodwill And Other Intangible Assets") or 0):
        intang = 0  # avoid double count when only the combined row exists
    nca = _get(bs, "Total Non Current Assets") or 0
    other_tangible_nca = max(nca - ppe - goodwill - intang, 0)
    repl = (ca * params.get("current_assets_mult", 1.0)
            + ppe * params.get("ppe_mult", 1.35)
            + other_tangible_nca * params.get("other_nca_mult", 1.15))
    tl = total_liabilities(c)
    if tl is None:
        return None
    return (repl - tl) / shares


# ---------------------------------------------------------------- driver

def value_ticker(ticker):
    g = load_global()
    a = load_ticker_assumptions(ticker)
    mkt = json.loads((ROOT / "data" / "raw" / "market.json").read_text())
    rf = mkt["risk_free_10y"] if mkt.get("risk_free_10y") else g["risk_free_fallback"]
    erp = g["erp"]

    c = load_company(ticker)
    ke, beta = cost_of_equity(c["info"], rf, erp)
    sh = shares_out(c)
    d0 = annualized_dividend(c)

    out = {"ticker": ticker, "valuation_date": c["raw"]["valuation_date"],
           "price": c["price"], "ke": ke, "beta": beta, "rf": rf, "erp": erp,
           "shares": sh, "dividend_ann": d0, "models": {}, "notes": []}

    # ---- category 1: present value
    if d0 > 0:
        out["models"]["ddm_gordon"] = ddm_gordon(c, ke, a["gordon_g"])
        out["models"]["ddm_two_stage"] = ddm_two_stage(
            c, ke, a["div_g1"], g["stable_g"])
    else:
        out["notes"].append("DDM models not applicable: company pays no dividend.")
    out["models"]["fcfe"] = fcfe_model(c, ke, a["fcfe_g"], g["terminal_g"], sh)
    out["fcfe_base"] = fcfe_base(c)

    # ---- category 2: multiples
    out["models"]["pe_comps"] = pe_comps(c, ticker)
    out["models"]["pb_comps"] = pb_comps(c, ticker, sh)
    out["models"]["ev_ebita"] = ev_ebita(c, ticker, sh)
    out["peer_medians"] = {
        "pe": peer_median(ticker, "trailingPE"),
        "pb": peer_median(ticker, "priceToBook"),
        "ev_ebit": peer_median(ticker, "ev_ebit"),
    }

    # ---- category 3: asset-based
    out["models"]["book_value"] = book_value(c, sh)
    liq = liquidation(c, sh, g["liquidation_schedule"])
    out["models"]["liquidation"] = liq["per_share"] if liq else None
    out["liquidation_detail"] = liq
    out["models"]["replacement_cost"] = replacement_cost(
        c, sh, g["replacement_params"])

    return out
