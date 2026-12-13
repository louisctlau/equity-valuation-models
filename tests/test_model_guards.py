"""Unit tests for the valuation model guards (synthetic inputs only).

Run: python tests/test_model_guards.py   (or pytest tests/)
No network, no snapshot files, not wired into cron.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import models_v2 as M
import sp500_lib_v2 as L


def _company(inc=None, cf=None, divs=None, valuation_date="2026-12-12"):
    return {"raw": {"dividends": divs or [],
                    "valuation_date": valuation_date},
            "info": {}, "inc": inc or {}, "bs": {}, "cf": cf or {}}


def test_ke_g_floor():
    # HSY case: ke 5.07%, g 5% -> spread 0.07pp, Gordon must be N/A,
    # not $8,470 on a $180 stock.
    c = _company(divs=[["2026-06-01", 1.0]] * 4)
    assert M.ddm_gordon(c, 0.0507, 0.05) is None
    assert M.ddm_gordon(c, 0.09, 0.05) is not None
    # FCFE terminal same floor.
    c2 = _company(inc={"Net Income": 100.0},
                  cf={"Capital Expenditure": -10.0})
    assert M.fcfe_model(c2, 0.045, 0.08, 0.0275, 10.0) is None
    assert M.fcfe_model(c2, 0.09, 0.08, 0.0275, 10.0) is not None


def test_share_class_gate():
    # BRK.B shape: A-share count against B-share price -> rescale.
    sh, ratio = M.rescale_shares(price=560.72, shares=1_000_000,
                                 mktcap=560.72 * 1_500_000_000)
    assert ratio is not None and ratio > 2
    assert abs(sh - 1_500_000_000) < 1
    # Consistent count: untouched.
    sh, ratio = M.rescale_shares(100.0, 1e9, 1.05e11)
    assert (sh, ratio) == (1e9, None)
    # Missing inputs: untouched, no crash.
    assert M.rescale_shares(None, 1e9, 1e11) == (1e9, None)
    assert M.rescale_shares(100.0, None, None) == (None, None)


def test_dividend_annualisation():
    # Monthly payer: 12 x $0.27 in the trailing year = $3.24, not the
    # $1.08 a sum-of-last-4 would give.
    divs = [[f"2026-{m:02d}-15", 0.27] for m in range(1, 13)]
    c = _company(divs=divs, valuation_date="2026-12-31")
    assert abs(M.annualized_dividend(c) - 3.24) < 1e-9
    # Payment older than 12 months excluded; non-payer is 0.
    c = _company(divs=[["2025-01-15", 5.0]], valuation_date="2026-12-31")
    assert M.annualized_dividend(c) == 0.0
    assert M.annualized_dividend(_company()) == 0.0


def test_fcfe_all_missing_na():
    # NI + borrowing only is not FCFE.
    c = _company(inc={"Net Income": 100.0},
                 cf={"Issuance Of Debt": 50.0})
    assert M.fcfe_base(c) is None
    assert M.fcfe_model(c, 0.09, 0.08, 0.0275, 10.0) is None
    # One real component present: computes, missing ones default 0.
    c = _company(inc={"Net Income": 100.0},
                 cf={"Capital Expenditure": -30.0,
                     "Issuance Of Debt": 50.0})
    assert M.fcfe_base(c) == 120.0
    assert M.fcfe_model(c, 0.09, 0.08, 0.0275, 10.0) is not None


def test_beta_clip():
    ke, beta = M.cost_of_equity({"beta": 3.616}, 0.0488, 0.045)
    assert beta == 3.0 and abs(ke - (0.0488 + 3.0 * 0.045)) < 1e-12
    _ke, beta = M.cost_of_equity({"beta": -1.2}, 0.0488, 0.045)
    assert beta == -0.5
    _ke, beta = M.cost_of_equity({}, 0.0488, 0.045)
    assert beta == 1.0          # missing -> default
    _ke, beta = M.cost_of_equity({"beta": 0.0}, 0.0488, 0.045)
    assert beta == 0.0          # genuine zero kept
    _ke, beta = M.cost_of_equity({"beta": 1.1}, 0.0488, 0.045)
    assert beta == 1.1          # in-band untouched


def test_latest_mapped_majority():
    full = {"Net Income": 10.0, "EBIT": 12.0, "Operating Income": 12.0}
    stub = {"Net Income": None, "EBIT": 1.0, "Operating Income": None}
    # Stub newest column loses to the older full column.
    y, d = L.latest_mapped({"2025-12-31": full, "2026-12-31": stub})
    assert y == "2025-12-31" and d["Net Income"] == 10.0
    # Normal newest full column is chosen (unchanged behaviour).
    y, _d = L.latest_mapped({"2024-12-31": full, "2025-12-31": full})
    assert y == "2025-12-31"
    # Fields never populated don't count against the column: a bank
    # balance sheet with no Inventory still qualifies on its own fields.
    bank = {"Total Assets": 5.0, "Inventory": None, "Net PPE": None}
    y, _d = L.latest_mapped({"2025-12-31": bank})
    assert y == "2025-12-31"
    assert L.latest_mapped({}) == (None, {})


def test_constituent_validation():
    try:
        import sp500_fetch_constituents as F
    except ImportError:
        return  # pandas/requests unavailable in this interpreter
    cols = F.REQUIRED_COLUMNS
    good = [{"symbol": f"T{i}", "name": "Co", "sector": "Tech"}
            for i in range(503)]
    assert F.validate_constituents(good, cols) == []
    assert F.validate_constituents(good[:100], cols)          # row band
    assert F.validate_constituents(good, ["Symbol"])          # columns
    bad = [dict(r) for r in good]
    bad[0]["symbol"] = "not a ticker!"
    assert F.validate_constituents(bad, cols)                 # ticker shape
    bad = [dict(r) for r in good]
    bad[1]["symbol"] = bad[0]["symbol"]
    assert F.validate_constituents(bad, cols)                 # duplicates
    bad = [dict(r) for r in good]
    bad[0]["sector"] = "nan"
    assert F.validate_constituents(bad, cols)                 # blank sector


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        fn()
        print(f"ok {name}")
    print(f"{len(tests)} tests passed")
