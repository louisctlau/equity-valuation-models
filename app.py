"""S&P 500 Valuation app — ticker lookup over the daily snapshot.

Reads data/snapshot/latest.json (built by scripts/sp500_build_snapshot.py).
No live market calls at request time: the snapshot is the data.

The snapshot is fetched from the raw GitHub URL first (so a new daily
batch pushed to the repo shows up without a Streamlit redeploy), with
the bundled local file as fallback when the fetch fails or is offline.
9 models, 3 families (same engine as the 6-ticker study):
  1a Gordon DDM, 1b two-stage DDM, 1c FCFE model,
  2a P/E comps, 2b P/B comps, 2c EV/EBIT (sector medians, not hand peers;
  EBIT is the actual input, so no EBITA label),
  3a book value, 3b liquidation, 3c replacement cost.
Sensitivity grids are computed live from the snapshot's stored inputs.
"""
import json
import math
import statistics
import urllib.request
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import matplotlib.pyplot as plt
import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent
SNAP = ROOT / "data" / "snapshot" / "latest.json"
HIST = ROOT / "data" / "snapshot" / "history.json"
# Raw GitHub URLs for the same files (USMS pattern: remote first, local
# fallback). The daily snapshot cron pushes new batches to the repo; the
# app picks them up on the next cache refresh instead of waiting for a
# redeploy.
SNAP_URL = ("https://raw.githubusercontent.com/louisctlau/"
            "equity-valuation-models/main/data/snapshot/latest.json")
HIST_URL = ("https://raw.githubusercontent.com/louisctlau/"
            "equity-valuation-models/main/data/snapshot/history.json")

MODEL_ROWS = [
    ("1a. Gordon DDM", "Present value", "ddm_gordon"),
    ("1b. Two-stage DDM", "Present value", "ddm_two_stage"),
    ("1c. FCFE model", "Present value", "fcfe"),
    ("2a. P/E comps", "Multiples / relative", "pe_comps"),
    ("2b. P/B comps", "Multiples / relative", "pb_comps"),
    ("2c. EV/EBIT", "Multiples / relative", "ev_ebita"),
    ("3a. Book value", "Asset-based", "book_value"),
    ("3b. Liquidation", "Asset-based", "liquidation"),
    ("3c. Replacement cost", "Asset-based", "replacement_cost"),
]

# One distinct marker + colour per model on the range chart, keyed by model
# key (not position) so a model keeps its marker even when others are N/A.
MODEL_MARKERS = {
    "ddm_gordon": ("*", "gold"),
    "ddm_two_stage": ("s", "tab:blue"),
    "fcfe": ("^", "tab:red"),
    "pe_comps": ("o", "tab:green"),
    "pb_comps": ("D", "purple"),
    "ev_ebita": ("p", "orange"),
    "book_value": ("h", "cyan"),
    "liquidation": ("X", "magenta"),
    "replacement_cost": ("v", "brown"),
}


# --- snapshot schema -------------------------------------------------
# The app reads latest.json/history.json with direct key access, so a
# renamed key in the builder would degrade the page to a sea of "n/a"
# (or a KeyError) with no hint why. Validate the shape on load and
# name what's missing. Required = keys the app dereferences; fields
# older batches legitimately lack (rf_source, price_date, coverage,
# per-record price_date/model_version) stay optional.
MANIFEST_REQUIRED = ("snapshot_date", "rf", "erp", "universe", "ok",
                     "failed")
RECORD_REQUIRED = ("name", "sector", "sub_industry", "price", "fy_end",
                   "beta", "ke", "shares", "dividend_ann", "fcfe_base",
                   "assumptions", "models", "notes", "fallbacks")
ASSUMPTION_REQUIRED = ("gordon_g", "fcfe_g", "terminal_g")
MODEL_KEYS = tuple(key for _label, _cat, key in MODEL_ROWS)


def validate_snapshot(data):
    """Return schema problems with a latest.json payload ([] = usable)."""
    if not isinstance(data, dict):
        return ["top level is not an object"]
    problems = []
    for key in ("manifest", "tickers"):
        if key not in data:
            problems.append(f"missing top-level key '{key}'")
    if problems:
        return problems
    man, tickers = data["manifest"], data["tickers"]
    if not isinstance(man, dict):
        problems.append("'manifest' is not an object")
    else:
        for key in MANIFEST_REQUIRED:
            if key not in man:
                problems.append(f"manifest missing '{key}'")
        if "failed" in man and not isinstance(man["failed"], list):
            problems.append("manifest 'failed' is not a list")
    if not isinstance(tickers, dict) or not tickers:
        problems.append("'tickers' is not a non-empty object")
        return problems
    bad = 0
    for sym, r in tickers.items():
        if not isinstance(r, dict):
            problems.append(f"{sym}: record is not an object")
            bad += 1
        else:
            for key in RECORD_REQUIRED:
                if key not in r:
                    problems.append(f"{sym}: record missing '{key}'")
                    bad += 1
            models = r.get("models")
            if isinstance(models, dict):
                for key in MODEL_KEYS:
                    if key not in models:
                        problems.append(f"{sym}: models missing '{key}'")
                        bad += 1
            elif "models" in r:
                problems.append(f"{sym}: 'models' is not an object")
                bad += 1
            assum = r.get("assumptions")
            if isinstance(assum, dict):
                for key in ASSUMPTION_REQUIRED:
                    if key not in assum:
                        problems.append(
                            f"{sym}: assumptions missing '{key}'")
                        bad += 1
        if bad >= 10:
            problems.append("... (further record problems omitted)")
            break
    return problems


def validate_history(data):
    """Return schema problems with a history.json payload ([] = usable)."""
    if not isinstance(data, dict):
        return ["top level is not an object"]
    problems = []
    if not isinstance(data.get("dates"), list):
        problems.append("'dates' missing or not a list")
    if not isinstance(data.get("tickers"), dict):
        problems.append("'tickers' missing or not an object")
    if problems:
        return problems
    for sym, per_date in data["tickers"].items():
        if not isinstance(per_date, dict):
            problems.append(f"{sym}: history is not an object")
            break
        entry = next(iter(per_date.values()), None)
        if entry is not None and not isinstance(entry, dict):
            problems.append(f"{sym}: history entry is not an object")
            break
    return problems


def _load_json_remote_first(url, local_path, validate):
    """Fetch a snapshot JSON from its raw GitHub URL; fall back to the
    bundled local file on any failure (offline, timeout, bad payload,
    schema mismatch). Returns (data, source, problems): source is
    "GitHub" or "bundled local fallback" so the caption can say where
    the numbers came from. (None, None, problems) when neither source
    yields a schema-valid payload, with problems naming what failed."""
    problems = []
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.load(resp)
        probs = validate(data)
        if not probs:
            return data, "GitHub", []
        problems.append("GitHub copy: " + "; ".join(probs))
    except Exception as e:
        problems.append(f"GitHub copy: {type(e).__name__}: {e}")
    try:
        with open(local_path) as f:
            data = json.load(f)
        probs = validate(data)
        if not probs:
            return data, "bundled local fallback", []
        problems.append("bundled local copy: " + "; ".join(probs))
    except Exception as e:
        problems.append(f"bundled local copy: {type(e).__name__}: {e}")
    return None, None, problems


@st.cache_data(ttl=3600)
def load_snapshot():
    # ttl=3600 is what makes the remote fetch live: without it the cache
    # would hold the first-loaded batch for the app's whole lifetime and a
    # new push still would not show until a reboot.
    return _load_json_remote_first(SNAP_URL, SNAP, validate_snapshot)


@st.cache_data(ttl=3600)
def load_history():
    return _load_json_remote_first(HIST_URL, HIST, validate_history)



def gordon_grid(d0, ke):
    """V0 = D0*(1+g)/(ke-g) over ke ±2pp x g in {1..5%}."""
    kes = [ke + d for d in (-0.02, -0.01, -0.005, 0.0, 0.005, 0.01, 0.02)]
    gs = [0.01, 0.02, 0.03, 0.04, 0.05]
    rows = {}
    for k in kes:
        row = {}
        for g in gs:
            row[f"g={g:.0%}"] = round(d0 * (1 + g) / (k - g), 2) if k > g else None
        rows[f"ke={k:.2%}"] = row
    return rows


def fcfe_grid(f0, sh, ke, g5):
    """Project 5y at g5, Gordon terminal over ke x terminal-g grid."""
    kes = [ke + d for d in (-0.02, -0.01, -0.005, 0.0, 0.005, 0.01, 0.02)]
    gts = [0.015, 0.02, 0.0275, 0.035, 0.04]
    rows = {}
    for k in kes:
        row = {}
        for gt in gts:
            if k <= gt or not sh:
                row[f"gt={gt:.2%}"] = None
                continue
            pv, f = 0.0, f0
            for t in range(1, 6):
                f *= (1 + g5)
                pv += f / (1 + k) ** t
            pv += f * (1 + gt) / (k - gt) / (1 + k) ** 5
            row[f"gt={gt:.2%}"] = round(pv / sh, 2)
        rows[f"ke={k:.2%}"] = row
    return rows


def batch_label(man):
    """Display stamp for the last batch: '2026-10-25 03:24 EDT' when the
    manifest recorded a timestamp, else the snapshot date."""
    raw = man.get("snapshot_datetime")
    if raw:
        try:
            dt = datetime.fromisoformat(raw).astimezone(ZoneInfo("America/Toronto"))
            return dt.strftime("%Y-%m-%d %H:%M %Z")
        except Exception:
            return raw
    return man["snapshot_date"]


# A batch more than this many weekdays old gets a visible stale
# warning. Weekdays approximate trading days (holidays are not
# modelled): a Thursday batch before a Friday holiday reads 2
# weekdays old on Monday — no warning, correctly, since the Monday
# batch is not due until that evening — and 3 on Tuesday, when a
# missing Monday batch really is a failed refresh.
STALE_WEEKDAYS = 2


def batch_age(man, today=None):
    """(calendar_days, weekdays) from the batch date to Toronto today.

    The batch date is the snapshot_datetime's Toronto calendar date
    when recorded (snapshot_date alone can be a UTC date a day ahead
    of Toronto). Weekdays approximate trading days — holidays are not
    modelled, so a holiday can make a fresh batch look one weekday
    older than it is; the stale threshold has slack for that.
    Returns (None, None) if the manifest carries no parseable date."""
    batch_date = None
    raw = man.get("snapshot_datetime")
    if raw:
        try:
            batch_date = (datetime.fromisoformat(raw)
                          .astimezone(ZoneInfo("America/Toronto")).date())
        except Exception:
            batch_date = None
    if batch_date is None:
        try:
            batch_date = datetime.strptime(
                man["snapshot_date"], "%Y-%m-%d").date()
        except Exception:
            return None, None
    if today is None:
        today = datetime.now(ZoneInfo("America/Toronto")).date()
    cal = (today - batch_date).days
    weekdays, d = 0, batch_date
    while d < today:
        d += timedelta(days=1)
        if d.weekday() < 5:
            weekdays += 1
    return cal, weekdays


def is_stale_snapshot(man, today=None):
    """True when the batch is more than STALE_WEEKDAYS weekdays old.

    An unparseable manifest date is not called stale here — schema
    validation upstream refuses to render that snapshot at all."""
    _cal, weekdays = batch_age(man, today=today)
    return weekdays is not None and weekdays > STALE_WEEKDAYS


def rf_label(man):
    """Risk-free rate with its actual source. Older batches recorded
    no source — say so rather than claiming ^TNX, since the builder
    silently substitutes a 5.0% fallback when ^TNX fails."""
    src = man.get("rf_source")
    if src == "^TNX":
        when = f" {man['rf_date']}" if man.get("rf_date") else ""
        return f"risk-free {man['rf']:.2%} (^TNX{when})"
    if src == "fallback":
        return (f"risk-free {man['rf']:.2%} (fallback — ^TNX was "
                "unavailable for this batch)")
    return f"risk-free {man['rf']:.2%} (source not recorded in this batch)"


def price_date_label(man):
    """Price-bar date(s) recorded in the manifest. Older batches
    recorded none — say so rather than implying the batch date."""
    latest, earliest = man.get("price_date"), man.get("price_date_min")
    if not latest:
        return "price date not recorded in this batch"
    if earliest and earliest != latest:
        return f"prices as of {earliest} to {latest}"
    return f"prices as of {latest}"


def _upside_css(v):
    """Green above price / red below, font colour only so it reads on
    both light and dark themes."""
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return ""
    if v > 0:
        return "color: #1a9850; font-weight: 600"
    if v < 0:
        return "color: #d73027; font-weight: 600"
    return ""


def _style_upside(df, cols):
    return df.style.map(_upside_css, subset=cols)


def _grid_frame(rows, base_row, base_col):
    """Sensitivity grid as a styled DataFrame with the base-case cell
    (current ke row x current growth column) highlighted."""
    df = pd.DataFrame(rows).T
    styler = df.style.format("${:,.2f}", na_rep="N/A")
    if base_row in df.index and base_col in df.columns:
        styler = styler.set_properties(
            subset=pd.IndexSlice[base_row, base_col],
            **{"background-color": "#ffe08a", "color": "#000000",
               "font-weight": "700",
               "border": "2px solid #b58900"})
    return styler


def main():
    st.set_page_config(page_title="S&P 500 - Equity Valuation: 9 Models", layout="wide")
    # Sidebar nav is hidden: the app is a single-page lookup, and the
    # changelog page is reached via the link under the title (USMS pattern).
    st.markdown("<style>[data-testid='stSidebarNav']{display:none;}</style>",
                unsafe_allow_html=True)
    data, data_source, snap_problems = load_snapshot()
    if data is None:
        st.title("S&P 500 - Equity Valuation: 9 Models")
        st.error("Snapshot failed schema validation — refusing to render "
                 "a page of n/a values. Problems: "
                 + " | ".join(snap_problems))
        st.stop()
    hist, _hist_source, hist_problems = load_history()
    man, tickers = data["manifest"], data["tickers"]

    st.title("S&P 500 - Equity Valuation: 9 Models")
    st.markdown("<p style='color:red;'>For educational and experimental purposes "
                "only. Not investment advice.</p>",
                unsafe_allow_html=True)
    cal_age, weekday_age = batch_age(man)
    age_txt = ""
    if cal_age is not None:
        age_txt = (f" · batch age {cal_age}d "
                   f"({weekday_age} weekday{'s' if weekday_age != 1 else ''})")
    st.caption(
        f"Last batch loaded **{batch_label(man)}**{age_txt} · "
        f"data via {data_source} · {price_date_label(man)} · "
        f"{man['ok']} of {man['universe']} "
        f"constituents valued · {len(man['failed'])} failed · "
        f"{rf_label(man)} · ERP {man['erp']:.1%} · "
        f"refreshed each NYSE trading day (weekday evenings; weekends "
        f"and market holidays keep the prior batch). Sector medians "
        f"anchor the relative models."
    )
    if weekday_age is not None and weekday_age > STALE_WEEKDAYS:
        st.warning(
            f"Stale snapshot: this batch is {weekday_age} weekdays old "
            f"(more than {STALE_WEEKDAYS}; loaded {batch_label(man)}, "
            f"data via {data_source}). A trading-day refresh may have "
            "failed — treat every value below as of the batch date, "
            "not today.")
    st.page_link("pages/changelog.py", label="Changelog")
    tab_lookup, tab_breadth = st.tabs(["Ticker lookup", "Market breadth"])


    with tab_lookup:
        options = sorted(tickers.keys())
        labels = {s: f"{s} — {tickers[s]['name']}" for s in options}
        default = options.index("NVDA") if "NVDA" in options else 0
        sym = st.selectbox("Company", options, index=default,
                           format_func=lambda s: labels[s])
        r = tickers[sym]
        price = r["price"]

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Market price", f"${price:,.2f}" if price else "N/A")
        c2.metric("Sector", r["sector"])
        c3.metric("Cost of equity", f"{r['ke']:.2%}")
        c4.metric("Statements FY end", r["fy_end"])
        shares_txt = (f"{r['shares']/1e9:.2f}B" if r["shares"] else "N/A")
        fcfe_txt = (f"${r['fcfe_base']/1e9:.1f}B"
                    if r["fcfe_base"] is not None else "N/A")
        st.write(
            f"{r['sub_industry']} · β {r['beta']:.2f} · annual dividend "
            f"${r['dividend_ann']:.2f} · shares {shares_txt} · "
            f"FCFE base {fcfe_txt}"
        )

        st.subheader("Model values (US$/share)")
        # Numeric cells (formatted via column_config) so the columns
        # sort by value, not lexicographically by "$1,234.56" string.
        rows = []
        for label, cat, key in MODEL_ROWS:
            v = r["models"].get(key)
            rows.append({
                "Model": label, "Category": cat, "Value": v,
                "vs price %": ((v / price - 1) * 100
                               if (v is not None and price) else None),
            })
        st.dataframe(
            _style_upside(pd.DataFrame(rows), ["vs price %"]),
            width="stretch", hide_index=True,
            column_config={
                "Value": st.column_config.NumberColumn(
                    "Value", format="$%,.2f"),
                "vs price %": st.column_config.NumberColumn(
                    "vs price", format="%+.1f%%"),
            })

        vals = [(label, key, r["models"][key]) for label, _, key in MODEL_ROWS
                if r["models"].get(key) is not None]
        if vals and price:
            fig, ax = plt.subplots(figsize=(9, 3.5))
            for label, key, x in vals:
                marker, color = MODEL_MARKERS[key]
                ax.scatter([x], [label], marker=marker, color=color, s=100,
                           edgecolors="black", linewidths=0.5, zorder=3)
            ax.axvline(price, color="red", linestyle="--", label=f"Price ${price:,.2f}")
            # Summary lines over the plotted model values, each its own colour
            # (and linestyle, so they stay distinct from each other and the
            # price line). Mode = most common whole-dollar-rounded value; with
            # continuous values a repeat is what makes a mode meaningful, so no
            # mode line is drawn when every rounded value is unique.
            xs_all = [x for _, _, x in vals]
            mean_v = statistics.mean(xs_all)
            median_v = statistics.median(xs_all)
            rounded = Counter(round(x) for x in xs_all)
            mode_v = None
            if max(rounded.values()) > 1:
                mode_v = min(v for v, c in rounded.items()
                             if c == max(rounded.values()))
            ax.axvline(mean_v, color="black", linestyle="-", linewidth=1.5,
                       label=f"Mean ${mean_v:,.2f}")
            ax.axvline(median_v, color="navy", linestyle="-.", linewidth=1.5,
                       label=f"Median ${median_v:,.2f}")
            if mode_v is not None:
                ax.axvline(mode_v, color="olive", linestyle=":", linewidth=1.8,
                           label=f"Mode ${mode_v:,.0f}")
            ax.set_xlabel("US$/share")
            ax.legend()
            ax.grid(axis="x", alpha=0.3)
            st.pyplot(fig)
            plt.close(fig)
            if mode_v is None:
                st.caption("Mode: none — no two models round to the same whole dollar.")

        med = r.get("sector_medians", {})
        if med:
            st.subheader("Relative-model anchors (sector medians)")
            st.write(
                " · ".join(
                    f"{k}: {v['value']:.2f} ({v['source']})"
                    for k, v in med.items() if v["value"] is not None)
            )

        st.subheader("Sensitivity")
        a = r["assumptions"]
        if r["dividend_ann"] > 0:
            st.write("Gordon DDM — value vs cost of equity and dividend growth")
            base_col = f"g={min((0.01, 0.02, 0.03, 0.04, 0.05), key=lambda g: abs(g - a['gordon_g'])):.0%}"
            st.dataframe(
                _grid_frame(gordon_grid(r["dividend_ann"], r["ke"]),
                            f"ke={r['ke']:.2%}", base_col),
                width="stretch")
            st.caption(f"Highlighted cell is the base case "
                       f"(ke={r['ke']:.2%}, {base_col}).")
        if r["fcfe_base"] is not None and r["shares"]:
            st.write("FCFE model — value vs cost of equity and terminal growth "
                     f"(5y growth {a['fcfe_g']:.1%})")
            base_col = f"gt={min((0.015, 0.02, 0.0275, 0.035, 0.04), key=lambda g: abs(g - a['terminal_g'])):.2%}"
            st.dataframe(
                _grid_frame(fcfe_grid(r["fcfe_base"], r["shares"], r["ke"],
                                      a["fcfe_g"]),
                            f"ke={r['ke']:.2%}", base_col),
                width="stretch")
            st.caption(f"Highlighted cell is the base case "
                       f"(ke={r['ke']:.2%}, {base_col}).")

        if hist is None and hist_problems:
            st.warning("Valuation history unavailable — history.json "
                       "failed schema validation: "
                       + " | ".join(hist_problems))
        if hist is not None and sym in hist["tickers"]:
            st.subheader("Valuation history")
            hd = hist["tickers"][sym]
            hdates = [d for d in hist["dates"] if d in hd]
            hrows = [{"Date": d, "Price": hd[d].get("price"),
                      "Mean model": hd[d].get("mean"),
                      "Median model": hd[d].get("median"),
                      "Models": hd[d].get("n")} for d in hdates]
            if len(hdates) >= 2:
                fig2, ax2 = plt.subplots(figsize=(10, 3.8))
                xs = list(range(len(hdates)))
                # Break the lines where batches are >10 days apart
                # (a multi-week outage must not draw as a smooth move)
                # and where a value is missing, instead of dropping
                # the whole series for one None.
                parsed = [datetime.strptime(d, "%Y-%m-%d") for d in hdates]
                gap_after = {i for i in range(len(hdates) - 1)
                             if (parsed[i + 1] - parsed[i]).days > 10}

                def series(key):
                    out = []
                    for i, d in enumerate(hdates):
                        v = hd[d].get(key)
                        out.append(v if v is not None else math.nan)
                        if i in gap_after:
                            out.append(math.nan)
                    return out

                xs_gapped = []
                for i in xs:
                    xs_gapped.append(i)
                    if i in gap_after:
                        xs_gapped.append(i + 0.5)
                pr, mn, md = series("price"), series("mean"), series("median")
                ax2.plot(xs_gapped, pr, color="red", linestyle="--",
                         marker="o", label="Price")
                ax2.plot(xs_gapped, mn, color="black", marker="o",
                         label="Mean model value")
                ax2.plot(xs_gapped, md, color="navy", linestyle="-.",
                         marker="o", label="Median model value")
                # Poisoned pre-fix points (BRK.B mean ~$531k on
                # 2026-12-11) flatten the chart; history is left as
                # computed, so when points lie beyond +/-10x the
                # latest price, scale the axis to the in-band points
                # and caption how many sit off-scale. (A fixed
                # 0.1x-price floor would clip legitimate low medians:
                # NVDA's median model value is ~$11 on a $128 stock.)
                latest_price = next(
                    (hd[d]["price"] for d in reversed(hdates)
                     if hd[d].get("price")), None)
                off_scale = 0
                if latest_price:
                    band = 10 * latest_price
                    in_band = [v for s in (pr, mn, md) for v in s
                               if not math.isnan(v) and -band <= v <= band]
                    off_scale = sum(
                        1 for s in (pr, mn, md) for v in s
                        if not math.isnan(v) and not -band <= v <= band)
                    if off_scale and in_band:
                        lo, hi = min(in_band), max(in_band)
                        pad = 0.05 * (hi - lo) or 1.0
                        ax2.set_ylim(lo - pad, hi + pad)
                # Every date gets a label, in short "Oct 25" form, set
                # vertically. The old 45 deg labels crowded past ~20 dates
                # (26 by late Nov) and a two-row stagger only doubles the
                # headroom; vertical labels keep every tick labelled and
                # readable as history grows past 30, 60, 70 dates. Every
                # date stays labelled; type steps down as points accrue
                # (8pt to 70 dates, 7pt to 110, 6pt to 160, 5pt beyond)
                # so the label column degrades gracefully instead of
                # skipping dates. A taller figure and a fixed bottom
                # margin leave room for the label column (no
                # tight_layout — it would recompute the margin and clip
                # the labels).
                n_h = len(hdates)
                label_fs = (8 if n_h <= 70 else 7 if n_h <= 110
                            else 6 if n_h <= 160 else 5)
                ax2.set_xticks(xs)
                ax2.set_xticklabels(
                    [datetime.strptime(d, "%Y-%m-%d").strftime("%b %d")
                     for d in hdates], rotation=90, ha="center", va="top",
                    fontsize=label_fs)
                fig2.subplots_adjust(bottom=0.26)
                ax2.set_ylabel("US$/share")
                ax2.legend()
                ax2.grid(axis="y", alpha=0.3)
                st.pyplot(fig2)
                plt.close(fig2)
                if off_scale:
                    st.caption(
                        f"{off_scale} history point(s) lie beyond "
                        f"+/-10x the latest price (${latest_price:,.2f}) "
                        "and are off-scale; pre-fix values are left as "
                        "computed — see the table below for the actual "
                        "numbers.")
            st.dataframe(
                hrows, width="stretch", hide_index=True,
                column_config={
                    c: st.column_config.NumberColumn(c, format="$%,.2f")
                    for c in ("Price", "Mean model", "Median model")})
            st.caption("History starts 2026-10-25 and grows with each "
                       "trading-day batch; it tracks the snapshot's own model values, not "
                       "revised fundamentals.")


        if r["notes"] or r["fallbacks"]:
            st.subheader("Notes")
            for n in r["notes"]:
                st.write(f"- {n}")
            for fb in r["fallbacks"]:
                st.write(f"- Data fallback: {fb}")

        with st.expander("Methodology, assumptions and limitations"):
            st.write(
                "- Present-value models discount at CAPM cost of equity "
                "(live β clipped to [-0.5, 3.0], live ^TNX, ERP 4.5%). "
                "FCFE is N/A when D&A, capex and the working-capital "
                "change are all missing from the cash-flow statement; "
                "single missing components default to 0 and are noted. "
                "Gordon g is capped at 5%; "
                "two-stage DDM uses a 5-year dividend CAGR (clipped to 18%) "
                "then 3% stable; FCFE projects 5 years at a 5-year FCFE CAGR "
                "(clipped to 20%) then 2.75% terminal. Fallbacks: 5% dividend "
                "growth, 8% FCFE growth when history is unusable. Gordon DDM "
                "and the FCFE terminal are N/A when ke − g < 2pp — nearer "
                "that singularity the value explodes (a 5.07% cost of equity "
                "at 5% growth prices a $180 stock at $8,470). Dividends are "
                "trailing-12-month sums by ex-date, so monthly payers "
                "annualise correctly; dividend growth uses complete "
                "calendar years only. Where the statement share count "
                "belongs to a different share class than the price (e.g. "
                "BRK.B), shares are rescaled to market cap ÷ price so "
                "per-share models stay in the priced class's units.\n"
                "- Relative models use the median trailing P/E, P/B and "
                "EV/EBIT of the company's own GICS sector, computed from this "
                "same snapshot (index-wide median if a sector has fewer than "
                "5 valid names). P/B is N/A when equity is ≤ 0; P/E is N/A "
                "when EPS ≤ 0; EV/EBIT is N/A when EBIT ≤ 0 (EBIT is the "
                "actual input — amortization is not broken out, so the "
                "model is not labelled EBITA).\n"
                "- Asset-based models use the study's liquidation recovery "
                "schedule (cash 100%, receivables 85%, inventory 55%, PPE 50%, "
                "goodwill/intangibles 0%) and replacement multiples "
                "(PPE 1.35×, other tangible non-current 1.15×).\n"
                "- Financials break the model set: FCFE is ill-defined for "
                "banks and EV/EBIT is meaningless when interest is operating "
                "income — treat those outputs with scepticism.\n"
                "- Data: Yahoo Finance via yfinance (unofficial, no licence), "
                "statements as filed; each ticker's statement fiscal year-end "
                "is shown above. Values are a range across disagreeing "
                "families, not a point estimate or investment advice."
            )
        if man["failed"]:
            with st.expander(f"Failed tickers ({len(man['failed'])})"):
                st.write(", ".join(man["failed"]))


    with tab_breadth:
        st.header("Market breadth — all constituents")
        st.write(
            "Breadth gauge from the latest snapshot: each constituent's "
            "median model value versus its price. The median headlines "
            "because model values include negatives and single-model "
            "blowouts that drag the mean around; the mean is shown "
            "secondarily, labelled. Read the distribution and its "
            "movement, not the level — present-value models sit "
            "structurally below market prices, so a negative median "
            "upside is the norm, not a sell signal.")
        brows = []
        for s, r in tickers.items():
            vals = [v for v in r["models"].values() if v is not None]
            if not vals or not r["price"]:
                continue
            mean_v = statistics.mean(vals)
            median_v = statistics.median(vals)
            brows.append({
                "symbol": s, "name": r["name"], "sector": r["sector"],
                "price": r["price"], "mean_model": mean_v,
                "median_model": median_v,
                "mean_upside": mean_v / r["price"] - 1,
                "median_upside": median_v / r["price"] - 1,
                "n_models": len(vals),
                "all_above": all(v > r["price"] for v in vals),
                "all_below": all(v < r["price"] for v in vals),
                "range_pct": (max(vals) - min(vals)) / r["price"]})
        n_cov = len(brows)
        n_med_above = sum(1 for b in brows if b["median_upside"] > 0)
        n_mean_above = sum(1 for b in brows if b["mean_upside"] > 0)
        med_ups = sorted(b["median_upside"] for b in brows)
        med_up = statistics.median(med_ups) if med_ups else None
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Constituents covered", f"{n_cov}")
        c2.metric("Median model above price",
                  f"{n_med_above} ({100.0 * n_med_above / n_cov:.1f}%)"
                  if n_cov else "N/A")
        c3.metric("Median upside",
                  f"{med_up:+.1%}" if med_up is not None else "N/A")
        c4.metric("Mean model above price (secondary)",
                  f"{n_mean_above} ({100.0 * n_mean_above / n_cov:.1f}%)"
                  if n_cov else "N/A")
        fig3, ax3 = plt.subplots(figsize=(9, 3.5))
        clipped = [max(-100.0, min(100.0, b["median_upside"] * 100))
                   for b in brows]
        n_lo = sum(1 for b in brows if b["median_upside"] * 100 < -100)
        n_hi = sum(1 for b in brows if b["median_upside"] * 100 > 100)
        ax3.hist(clipped, bins=30)
        ax3.axvline(0, color="red", linestyle="--",
                    label="Price = median model")
        ax3.set_xlabel("Median model value vs price (%)")
        ax3.set_ylabel("Constituents")
        ax3.legend()
        ax3.grid(axis="y", alpha=0.3)
        st.pyplot(fig3)
        plt.close(fig3)
        st.caption(f"Histogram window −100% to +100%; {n_lo} names below and "
                   f"{n_hi} above the window are bucketed at the edges.")
        st.subheader("Sector breadth")
        sec_rows = []
        for sec in sorted({b["sector"] for b in brows}):
            ss = [b for b in brows if b["sector"] == sec]
            su = sorted(b["median_upside"] for b in ss)
            sec_rows.append({
                "Sector": sec, "Names": len(ss),
                "Median upside %": statistics.median(su) * 100,
                "% median above price":
                    100.0 * sum(1 for b in ss
                                if b["median_upside"] > 0) / len(ss),
            })
        st.dataframe(
            _style_upside(pd.DataFrame(sec_rows), ["Median upside %"]),
            width="stretch", hide_index=True,
            column_config={
                "Median upside %": st.column_config.NumberColumn(
                    "Median upside", format="%+.1f%%"),
                "% median above price": st.column_config.NumberColumn(
                    format="%.0f%%")})
        st.subheader("Consensus — every model on the same side of the price")
        # >= 7 models only: with fewer models "all on one side" and a
        # tight range are far easier to achieve, so thin-coverage names
        # would otherwise dominate both tables on coverage, not agreement.
        elig = [b for b in brows if b["n_models"] >= 7]
        above = [b for b in elig if b["all_above"]]
        below = [b for b in elig if b["all_below"]]
        st.write(f"Among the {len(elig)} names with at least 7 models "
                 f"({n_cov - len(elig)} thinner-coverage names excluded): "
                 f"all models above price: **{len(above)}** names; "
                 f"all models below price: **{len(below)}** names; "
                 f"the rest ({len(elig) - len(above) - len(below)}) are split.")
        def cons_table(rows, key):
            rows = sorted(rows, key=key)[:25]
            return pd.DataFrame([{
                "Symbol": b["symbol"], "Name": b["name"],
                "Sector": b["sector"], "Price": b["price"],
                "Median model": b["median_model"],
                "Median upside %": b["median_upside"] * 100,
                "Mean upside %": b["mean_upside"] * 100,
                "Models": b["n_models"]} for b in rows])

        cons_config = {
            "Price": st.column_config.NumberColumn(format="$%,.2f"),
            "Median model": st.column_config.NumberColumn(format="$%,.2f"),
            "Median upside %": st.column_config.NumberColumn(
                "Median upside", format="%+.1f%%"),
            "Mean upside %": st.column_config.NumberColumn(
                "Mean upside", format="%+.1f%%")}
        if above:
            st.write("All models above price (highest median upside first)")
            st.dataframe(
                _style_upside(cons_table(above, lambda b: -b["median_upside"]),
                              ["Median upside %", "Mean upside %"]),
                width="stretch", hide_index=True,
                column_config=cons_config)
        if below:
            st.write("All models below price (deepest median downside first)")
            st.dataframe(
                _style_upside(cons_table(below, lambda b: b["median_upside"]),
                              ["Median upside %", "Mean upside %"]),
                width="stretch", hide_index=True,
                column_config=cons_config)
        st.subheader("Tightest agreement — models closest together")
        st.caption("Names with at least 7 models only, so a narrow range "
                   "means agreement, not thin coverage.")
        tight = sorted(elig, key=lambda b: b["range_pct"])[:10]
        st.dataframe(
            _style_upside(pd.DataFrame([{
                "Symbol": b["symbol"], "Name": b["name"],
                "Price": b["price"],
                "Model range % of price": b["range_pct"] * 100,
                "Median upside %": b["median_upside"] * 100,
                "Models": b["n_models"]} for b in tight]),
                ["Median upside %"]),
            width="stretch", hide_index=True,
            column_config={
                "Price": st.column_config.NumberColumn(format="$%,.2f"),
                "Model range % of price": st.column_config.NumberColumn(
                    "Model range", format="%.1f%% of price"),
                "Median upside %": st.column_config.NumberColumn(
                    "Median upside", format="%+.1f%%")})


if __name__ == "__main__":
    main()
