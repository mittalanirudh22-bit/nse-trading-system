"""Run:  python -m pytest tests   (or: python tests/test_engine.py)"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from carry import costs, engine  # noqa: E402
from carry.config import load_config  # noqa: E402
from carry.nse import (normalise_fo, parse_ban_list, parse_corporate_actions)  # noqa: E402

# built-in defaults (no file), so the tests don't change when you edit config.toml for your broker
CFG = load_config(Path(__file__).resolve().parent / "no_such_config.toml")


def approx(a, b, tol=0.01):
    assert abs(a - b) <= tol, f"{a} != {b}"


def test_round_trip_by_hand():
    # 375 shares bought at 1617.69, future sold at 1630.16, both legs closed at 1630.16
    S, F, q = 1617.69, 1630.16, 375
    c = costs.round_trip(S * q, F * q, F * q, CFG.charges, CFG.broker, "square_off")
    sv, fv = S * q, F * q
    by_hand = (
        # buy shares: STT 0.1%, exchange, SEBI, stamp 0.015%, GST on (exchange+SEBI); zero brokerage
        sv * 0.001 + sv * 0.0000307 + sv * 1e-6 + sv * 0.00015 + 0.18 * (sv * 0.0000307 + sv * 1e-6)
        # sell future: Rs20 brokerage, STT 0.05%, exchange, SEBI, GST
        + 20 + fv * 0.0005 + fv * 0.0000183 + fv * 1e-6 + 0.18 * (20 + fv * 0.0000183 + fv * 1e-6)
        # sell shares: STT 0.1%, exchange, SEBI, GST, DP Rs16
        + fv * 0.001 + fv * 0.0000307 + fv * 1e-6 + 0.18 * (fv * 0.0000307 + fv * 1e-6) + 16
        # buy back future: Rs20, exchange, SEBI, stamp 0.002%, GST
        + 20 + fv * 0.0000183 + fv * 1e-6 + fv * 0.00002 + 0.18 * (20 + fv * 0.0000183 + fv * 1e-6)
    )
    approx(float(c["total"]), by_hand)
    approx(float(c["total"]), 1763.42)
    # STT is most of the cost: 0.1% + 0.05% + 0.1%
    approx(float(c["by_stt"]), sv * 0.001 + fv * 0.0015)


def test_quote_matches_formula():
    r = engine.what_if("VOLTAS", 1617.69, 1630.16, 375, 28, CFG)
    approx(r["net_pnl"], (1630.16 - 1617.69) * 375 - 1763.42)
    capital = 1617.69 * 375 + 720.32 + 343.18 + 1630.16 * 375 * 0.2 * 0.5
    approx(r["capital"], capital, tol=0.05)
    approx(r["net_yield"], r["net_pnl"] / capital * 365 / 28, tol=1e-6)
    # at the break-even future price the excess over risk-free is zero
    z = engine.what_if("VOLTAS", 1617.69, r["breakeven_fut"], 375, 28, CFG)
    assert abs(z["excess_pnl"]) < 1.0


def test_physical_exit_has_no_futures_buyback():
    S, F, q = 1000.0, 1008.0, 500
    sq = costs.round_trip(S * q, F * q, F * q, CFG.charges, CFG.broker, "square_off")
    ph = costs.round_trip(S * q, F * q, F * q, CFG.charges, CFG.broker, "physical")
    assert "exit_fut_buy" not in ph and "exit_physical" in ph
    approx(float(ph["exit_physical"]), F * q * 0.001 + 16)
    assert ph["total"] < sq["total"]


def test_ban_list_parsing():
    assert parse_ban_list("SECURITIES IN BAN FOR TRADE DATE 01-DEC-2026:\n1,POLICYBZR\n2,IDEA\n") == {"POLICYBZR", "IDEA"}
    assert parse_ban_list("SECURITIES IN BAN FOR TRADE DATE 02-DEC-2026:\nNIL\n") == set()


def test_corporate_action_parsing():
    recs = [
        {"symbol": "COALINDIA", "series": "EQ", "subject": "Interim Dividend - Rs 5.50 Per Share", "exDate": "10-Dec-2026"},
        {"symbol": "TCS", "series": "EQ", "subject": "Interim Dividend - Rs 11 Per Share / Special Dividend - Rs 66 Per Share", "exDate": "15-Jan-2027"},
        {"symbol": "XYZ", "series": "EQ", "subject": "Bonus 1:1", "exDate": "05-Dec-2026"},
        {"symbol": "ABC", "series": "EQ", "subject": "Dividend - Re 0.75 Per Share", "exDate": "bad"},
    ]
    df = parse_corporate_actions(recs)
    assert list(df["symbol"]) == ["COALINDIA", "TCS"]
    approx(df.loc[df.symbol == "TCS", "amount"].iloc[0], 77.0)


def test_big_dividend_not_counted():
    fut = pd.DataFrame({"symbol": ["A", "B"], "expiry": pd.to_datetime(["2026-12-29", "2026-12-29"])})
    spot = pd.Series([100.0, 100.0])
    divs = pd.DataFrame({"symbol": ["A", "B"], "ex_date": pd.to_datetime(["2026-12-10", "2026-12-10"]),
                         "amount": [2.0, 8.0]})
    amt, note = engine.dividend_per_share(fut, divs, pd.Timestamp("2026-12-01"), spot, 0.05)
    assert list(amt) == [2.0, 0.0]
    assert "adjusts" in note.iloc[1]
    # a dividend going ex on the trade date itself is not received by a buyer that day
    amt2, _ = engine.dividend_per_share(fut, divs, pd.Timestamp("2026-12-10"), spot, 0.05)
    assert list(amt2) == [0.0, 0.0]


def _fo_raw(volume_in_contracts: bool):
    lot, px, contracts = 500, 1000.0, 1200
    vol = contracts if volume_in_contracts else contracts * lot
    oi = 30_001 if volume_in_contracts else 30_000 * lot
    return pd.DataFrame({
        "TradDt": ["2026-12-01"] * 2, "FinInstrmTp": ["STF", "IDF"], "TckrSymb": ["AAA", "NIFTY"],
        "XpryDt": ["2026-12-29"] * 2, "ClsPric": [px, 26000], "SttlmPric": [px, 26000],
        "OpnIntrst": [oi, 1], "TtlTradgVol": [vol, 1], "TtlTrfVal": [contracts * lot * px, 26000],
        "NewBrdLotQty": [lot, 65], "UndrlygPric": [995.0, 25900],
    })


def test_fo_units_detected_either_way():
    for in_contracts in (False, True):
        fo = normalise_fo(_fo_raw(in_contracts))
        assert list(fo["symbol"]) == ["AAA"]           # index future dropped
        approx(fo["fut_volume_sh"].iloc[0], 1200 * 500)
        approx(fo["fut_turnover_cr"].iloc[0], 1200 * 500 * 1000 / 1e7)
        assert 29_000 < fo["oi_lots"].iloc[0] < 31_000


def test_unwind_metric():
    h = pd.DataFrame({
        "symbol": ["A"] * 4, "expiry": pd.to_datetime(["2026-12-29"] * 4),
        "trade_date": pd.to_datetime(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]),
        "basis": [5.0, 2.0, -3.0, 1.0], "spot": [100.0] * 4,
    })
    out = engine.add_unwind_metric(h)
    # from day 1 the deepest later discount is -3 -> 3% extra; from day 3 nothing later is negative
    assert np.allclose(out["early_exit_extra_pct"].to_numpy(), [0.03, 0.03, 0.0, 0.0])


def test_curve_check_spots_a_low_cash_close():
    # futures curve carries 0.25%/10 days; cash close printed 0.5% below where the curve puts it
    true_spot, near_days, next_days = 1000.0, 20, 50
    f1 = true_spot * (1 + 0.025 * near_days / 100)
    f2 = true_spot * (1 + 0.025 * next_days / 100)
    rows = pd.DataFrame({
        "symbol": ["A", "A"], "series": ["near", "next"], "fut_traded": [True, True],
        "oi_lots": [5000, 5000], "expiry": pd.to_datetime(["2026-12-21", "2027-01-20"]),
        "days": [near_days, next_days], "fut": [f1, f2], "spot": [true_spot * 0.995] * 2,
        "underlying": [true_spot] * 2, "dividend_ps": [0.0, 0.0],
    })
    rows["basis_pct"] = rows["fut"] / rows["spot"] - 1
    cc = engine.curve_check(rows, CFG)
    gap = cc["curve_gap"].iloc[0]
    assert 0.004 < gap < 0.0055, gap
    approx(cc["curve_spot"].iloc[0], true_spot, tol=1.0)


if __name__ == "__main__":
    fns = [v for k, v in dict(globals()).items() if k.startswith("test_")]
    for fn in fns:
        fn()
        print("ok ", fn.__name__)
    print(f"{len(fns)} tests passed")
