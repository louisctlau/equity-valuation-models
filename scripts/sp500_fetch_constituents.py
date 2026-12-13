#!/usr/bin/env python3
"""Fetch the S&P 500 constituent list from Wikipedia.

Saves data/sp500/constituents.json: [{symbol, yahoo_symbol, name,
sector, sub_industry, cik}]. Yahoo Finance uses '-' where Wikipedia
uses '.' (BRK.B -> BRK-B).

Re-run to refresh membership (adds/drops); the daily batch reads this
file, so membership refreshes with the batch's own schedule only if
this script is re-run. The batch job runs this first.

The parsed table is validated before anything is written: a Wikipedia
layout change must fail loudly and leave the previous constituents
file in place, never silently write a wrong universe for the batch.
"""
import json
import os
import re
import sys
from collections import Counter
from io import StringIO
from pathlib import Path

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "sp500"
OUT.mkdir(parents=True, exist_ok=True)

URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "Chrome/120 Safari/537.36")

REQUIRED_COLUMNS = ["Symbol", "Security", "GICS Sector",
                    "GICS Sub-Industry", "CIK"]
# The index holds ~500 names (503 with dual-class listings); anything
# far outside this band means the wrong table or a layout change.
MIN_ROWS, MAX_ROWS = 480, 530
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


def validate_constituents(rows, columns):
    """Return a list of problems with a parsed constituent table.

    Empty list = safe to write. Checks the columns the parser relied
    on, the row-count band, ticker shape/uniqueness, and that name and
    sector are populated (a shifted column shows up as 'nan' strings).
    """
    problems = []
    missing = [c for c in REQUIRED_COLUMNS if c not in columns]
    if missing:
        problems.append(f"missing required column(s): {', '.join(missing)} "
                        f"(table columns: {list(columns)})")
    if not MIN_ROWS <= len(rows) <= MAX_ROWS:
        problems.append(f"row count {len(rows)} outside "
                        f"{MIN_ROWS}-{MAX_ROWS} band")
    seen = Counter(r["symbol"] for r in rows)
    dupes = sorted(s for s, n in seen.items() if n > 1)
    if dupes:
        problems.append(f"duplicate symbol(s): {', '.join(dupes)}")
    bad = [r["symbol"] for r in rows if not TICKER_RE.match(r["symbol"])]
    if bad:
        problems.append(f"malformed ticker(s): {', '.join(bad[:10])}")
    blank = [r["symbol"] for r in rows
             if not r["name"] or r["name"].lower() == "nan"
             or not r["sector"] or r["sector"].lower() == "nan"]
    if blank:
        problems.append(f"blank name/sector for: {', '.join(blank[:10])}")
    return problems


def main():
    html = requests.get(URL, headers={"User-Agent": UA}, timeout=30).text
    tables = pd.read_html(StringIO(html))
    # Pick the constituents table by its columns, not by position: a
    # new infobox table ahead of it would silently shift [0].
    table = next((t for t in tables
                  if "Symbol" in t.columns and "GICS Sector" in t.columns),
                 tables[0] if tables else None)
    if table is None:
        sys.exit("ABORT: no tables parsed from Wikipedia page; "
                 "keeping previous constituents.json")
    rows = []
    for _, r in table.iterrows():
        sym = str(r.get("Symbol", "")).strip()
        if not sym or sym.lower() == "nan":
            continue
        rows.append({
            "symbol": sym,
            "yahoo_symbol": sym.replace(".", "-"),
            "name": str(r.get("Security", "")).strip(),
            "sector": str(r.get("GICS Sector", "")).strip(),
            "sub_industry": str(r.get("GICS Sub-Industry", "")).strip(),
            "cik": str(r.get("CIK", "")).strip(),
        })
    problems = validate_constituents(rows, list(table.columns))
    if problems:
        sys.exit("ABORT: constituent table failed validation, keeping "
                 "previous constituents.json:\n- " + "\n- ".join(problems))
    out = OUT / "constituents.json"
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(json.dumps(rows, indent=1))
    os.replace(tmp, out)
    print(f"wrote {len(rows)} constituents")
    print(Counter(r["sector"] for r in rows))


if __name__ == "__main__":
    main()
