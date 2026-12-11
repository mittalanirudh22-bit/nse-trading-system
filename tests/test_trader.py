"""Paper-mode tests for the trading system.  Run:  python tests/test_trader.py

Uses synthetic prices, a synthetic instrument list and the real NSE files cached for
1 Dec 2026 (if present) for an end-to-end evening + morning run. Nothing touches the
network or Angel One.
"""
from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import zipfile
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from carry.config import load_config  # noqa: E402
from trader import momentum as mom  # noqa: E402
from trader.broker import PaperBroker  # noqa: E402
from trader.carry_sleeve import plan_carry  # noqa: E402
from trader.instruments import NIFTY_INDEX, Instruments  # noqa: E402
from trader.ledger import Ledger  # noqa: E402
from trader.marketdata import adjust_splits  # noqa: E402
from trader.orders import Executor  # noqa: E402
from trader.settings import Momentum, load_settings  # noqa: E402
from trader.tracker import value_sleeves  # noqa: E402

CARRY_CFG = load_config(ROOT / "tests" / "no_such_config.toml")  # built-in cost defaults


def _env(tmp: Path, extra: str = ""):
    (tmp / "trader.toml").write_text(
        '[trading]\nmode = "paper"\nfill_wait_seconds = 0\nmax_reprices = 1\n'
        '[momentum]\nholdings = 5\nkeep_rank = 8\nmin_turnover_cr = 1\n' + extra, encoding="utf-8")
    s = load_settings(tmp / "trader.toml")
    lg = Ledger(s.ledger_path)
    lg.initialise({"carry": 1_000_000, "momentum": 1_000_000, "buffer": 300_000, "intraday": 200_000},
                  date.today().isoformat())
    return s, lg


def _eq(sym, token, tick=0.05):
    return {"exchange": "NSE", "tradingsymbol": f"{sym}-EQ", "token": str(token), "symbol": sym,
            "tick": tick, "lot": 1, "kind": "EQ", "expiry": None}


def _fut(sym, token, lot, expiry):
    return {"exchange": "NFO", "tradingsymbol": f"{sym}{expiry.replace('-', '')}FUT", "token": str(token),
            "symbol": sym, "tick": 0.05, "lot": lot, "kind": "FUT", "expiry": expiry}


def _order(group, leg, sleeve, inst, side, qty, product, note="", **kw):
    return {"group": group, "leg": leg, "sleeve": sleeve, "symbol": inst["symbol"], "inst": inst,
            "side": side, "qty": qty, "product": product, "note": note, **kw}


# ----------------------------------------------------------------------- momentum
def test_momentum_ranks_steady_risers_first():
    idx = pd.bdate_range("2025-06-01", periods=300)
    rng = np.random.default_rng(1)
    closes = pd.DataFrame({
        "STEADY": 100 * np.exp(np.cumsum(np.full(300, 0.0015) + rng.normal(0, 0.004, 300))),
        "WILD": 100 * np.exp(np.cumsum(np.full(300, 0.0015) + rng.normal(0, 0.03, 300))),
        "FLAT": 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 300))),
        "SHORT": np.r_[np.full(200, np.nan), np.linspace(100, 150, 100)],
    }, index=idx)
    values = closes * 0 + 100.0
    sc = mom.score_table(closes, values, Momentum(min_turnover_cr=1))
    ranked = sc[sc["eligible"]]["symbol"].tolist()
    assert ranked[0] == "STEADY", ranked
    assert "SHORT" not in ranked  # not enough history


def test_trend_filter_and_band():
    s = pd.Series(np.r_[np.linspace(100, 120, 150), np.linspace(120, 110, 30)])
    st = mom.trend_state(s, Momentum(), None)
    assert st.average > 0 and st.on == (st.close > st.average)
    # with a 5% band, being ON stays ON slightly below the average
    s2 = pd.Series(np.r_[np.full(99, 100.0), 99.0])
    assert mom.trend_state(s2, Momentum(filter_band=0.05), True).on
    assert not mom.trend_state(s2, Momentum(filter_band=0.0), True).on


def test_momentum_plan_sells_everything_when_filter_off():
    sc = pd.DataFrame({"symbol": ["A", "B"], "price": [100, 200], "score": [2, 1], "eligible": [True, True],
                       "rank": [1, 2], "reason": ["", ""]})
    p = mom.plan(sc, {"A": 10, "B": 5}, 1e6, Momentum(holdings=2), trend_on=False, rebalance=False)
    assert p["sell"] == {"A": 10, "B": 5} and not p["buy"]


def test_momentum_plan_keeps_top_ranks_and_fills_slots():
    sc = pd.DataFrame({"symbol": list("ABCDE"), "price": [100] * 5, "score": [5, 4, 3, 2, 1],
                       "eligible": [True] * 5, "rank": [1, 2, 3, 4, 5], "reason": [""] * 5})
    p = mom.plan(sc, {"C": 10, "E": 10}, 300_000, Momentum(holdings=3, keep_rank=3), trend_on=True, rebalance=True)
    assert p["keep"] == ["C"] and p["sell"] == {"E": 10}
    assert set(p["buy"]) == {"A", "B"} and p["buy"]["A"] == 1000


def test_split_adjustment():
    df = pd.DataFrame({"date": pd.bdate_range("2026-01-01", periods=4), "open": [100, 102, 51, 52],
                       "high": [101, 103, 52, 53], "low": [99, 101, 50, 51], "close": [100, 102, 51, 52],
                       "volume": [10, 10, 20, 20]})
    out, notes = adjust_splits(df)
    assert abs(out["close"].iloc[1] - 51) < 1e-9 and notes


# ----------------------------------------------------------------------- execution
def test_paper_buy_sell_and_cash():
    with tempfile.TemporaryDirectory() as t:
        s, lg = _env(Path(t))
        a = _eq("AAA", 1)
        b = PaperBroker(Path(t) / "paper.json", closes={"1": 500.0})
        ex = Executor(b, lg, s, CARRY_CFG, live=False, sleep=lambda x: None, log=lambda *x: None)
        ex.run({"orders": [_order("g1", 1, "momentum", a, "BUY", 100, "DELIVERY", "buy")]})
        assert lg.owned_qty("momentum", "AAA-EQ") == 100
        cash = lg.cash("momentum")
        assert 1_000_000 - 100 * 500.3 - 100 < cash < 1_000_000 - 100 * 500, cash
        # selling more than the system owns is refused
        ex.run({"orders": [_order("g2", 1, "momentum", a, "SELL", 150, "DELIVERY", "too many")]})
        assert ex.results[-1]["status"] == "failed" and lg.owned_qty("momentum", "AAA-EQ") == 100
        ex.run({"orders": [_order("g3", 1, "momentum", a, "SELL", 100, "DELIVERY", "all")]})
        assert lg.owned_qty("momentum", "AAA-EQ") == 0


def test_never_sells_unmanaged_holdings():
    with tempfile.TemporaryDirectory() as t:
        s, lg = _env(Path(t))
        a = _eq("TCS", 2)
        b = PaperBroker(Path(t) / "paper.json", closes={"2": 3000.0})
        b.state["holdings"]["TCS-EQ"] = 270   # bought by hand earlier, not by the system
        ex = Executor(b, lg, s, CARRY_CFG, live=False, sleep=lambda x: None, log=lambda *x: None)
        ex.run({"orders": [_order("g", 1, "carry", a, "SELL", 270, "DELIVERY", "should be refused")]})
        assert ex.results[-1]["status"] == "failed"
        assert b.state["holdings"]["TCS-EQ"] == 270


def test_carry_entry_second_leg_failure_is_urgent():
    with tempfile.TemporaryDirectory() as t:
        s, lg = _env(Path(t), '[carry]\nuse_live_quotes = false\n')
        exp = (date.today() + timedelta(days=30)).isoformat()
        e, f = _eq("XYZ", 10), _fut("XYZ", 11, 500, exp)
        b = PaperBroker(Path(t) / "paper.json", closes={"10": 1000.0, "11": 1006.0})
        b.fail_tokens.add("11")
        ex = Executor(b, lg, s, CARRY_CFG, live=False, sleep=lambda x: None, log=lambda *x: None)
        ex.run({"orders": [_order("c", 1, "carry", e, "BUY", 500, "DELIVERY", "buy shares", two_leg=True),
                           _order("c", 2, "carry", f, "SELL", 500, "CARRYFORWARD", "sell future", two_leg=True)]})
        assert lg.owned_qty("carry", "XYZ-EQ") == 500
        assert lg.owned_qty("carry", f["tradingsymbol"]) == 0
        assert any(ev["level"] == "URGENT" and "UNHEDGED" in ev["text"] for ev in lg.recent_events())


def test_carry_live_check_skips_thin_carry():
    with tempfile.TemporaryDirectory() as t:
        s, lg = _env(Path(t))
        exp = (date.today() + timedelta(days=30)).isoformat()
        e, f = _eq("THIN", 20), _fut("THIN", 21, 500, exp)
        b = PaperBroker(Path(t) / "paper.json", closes={"20": 1000.0, "21": 1000.5})  # almost no premium
        ex = Executor(b, lg, s, CARRY_CFG, live=False, sleep=lambda x: None, log=lambda *x: None)
        cond = {"type": "carry_entry", "min_excess": 0.02}
        ex.run({"orders": [_order("c", 1, "carry", e, "BUY", 500, "DELIVERY", "x", two_leg=True, condition=cond),
                           _order("c", 2, "carry", f, "SELL", 500, "CARRYFORWARD", "y", two_leg=True, condition=cond)]})
        assert ex.results[0]["status"] == "skipped" and not lg.positions()


def test_stop_file_blocks_everything():
    with tempfile.TemporaryDirectory() as t:
        s, lg = _env(Path(t))
        s.stop_file.write_text("x")
        b = PaperBroker(Path(t) / "paper.json", closes={"1": 100.0})
        ex = Executor(b, lg, s, CARRY_CFG, live=False, sleep=lambda x: None, log=lambda *x: None)
        ex.run({"orders": [_order("g", 1, "momentum", _eq("AAA", 1), "BUY", 10, "DELIVERY")]})
        assert not lg.positions() and ex.results[0]["status"] == "alert"


def test_wide_spread_and_order_cap():
    with tempfile.TemporaryDirectory() as t:
        s, lg = _env(Path(t), "")
        b = PaperBroker(Path(t) / "paper.json", closes={"1": 100.0}, half_spread=0.01)  # 2% spread
        ex = Executor(b, lg, s, CARRY_CFG, live=False, sleep=lambda x: None, log=lambda *x: None)
        ex.run({"orders": [_order("g", 1, "momentum", _eq("AAA", 1), "BUY", 10, "DELIVERY")]})
        assert ex.results[0]["status"] == "failed" and "spread" in ex.results[0]["text"]
        b2 = PaperBroker(Path(t) / "p2.json", closes={"1": 100.0})
        ex2 = Executor(b2, lg, s, CARRY_CFG, live=False, sleep=lambda x: None, log=lambda *x: None)
        ex2.run({"orders": [_order("g", 1, "momentum", _eq("AAA", 1), "BUY", 20000, "DELIVERY")]})
        assert "cap" in ex2.results[0]["text"]


def test_futures_accounting():
    with tempfile.TemporaryDirectory() as t:
        s, lg = _env(Path(t))
        f = _fut("XYZ", 5, 100, "2027-01-26")
        lg.record_fill("paper", "carry", f, "SELL", 100, 1000.0, 0.0, "o1")
        lg.record_fill("paper", "carry", f, "BUY", 100, 990.0, 0.0, "o2")
        assert abs(lg.cash("carry") - (1_000_000 + 1000)) < 1e-6
        lg.record_fill("paper", "carry", f, "SELL", 100, 1000.0, 0.0, "o3")
        v = value_sleeves(lg, {"5": 1010.0})
        assert abs(v["values"]["carry"] - (1_001_000 - 1000)) < 1e-6


# ----------------------------------------------------------------------- carry planning
def _screen(rows, roll=None, ban=()):
    return {"date": date.today(), "rows": pd.DataFrame(rows), "roll": roll if roll is not None else pd.DataFrame(),
            "ban": set(ban), "warning": ""}


def _master(syms_lots: dict[str, tuple[int, list[str]]]):
    recs, tok = [], 100
    for sym, (lot, exps) in syms_lots.items():
        recs.append({"token": str(tok), "symbol": f"{sym}-EQ", "name": sym, "expiry": "", "strike": "-1",
                     "lotsize": "1", "instrumenttype": "", "exch_seg": "NSE", "tick_size": "5.0"}); tok += 1
        for e in exps:
            d = date.fromisoformat(e)
            recs.append({"token": str(tok), "symbol": f"{sym}{d:%d%b%y}FUT".upper(), "name": sym,
                         "expiry": f"{d:%d%b%Y}".upper(), "strike": "-1", "lotsize": str(lot),
                         "instrumenttype": "FUTSTK", "exch_seg": "NFO", "tick_size": "10.0"}); tok += 1
    return Instruments.from_records(recs)


def test_carry_plan_entry_roll_and_exit():
    today = date(2026, 12, 25)
    near, nxt = "2026-12-29", "2027-01-26"
    ins = _master({"GOOD": (500, [near, nxt]), "BAD": (300, [near, nxt]), "NEW": (250, [near, nxt])})
    with tempfile.TemporaryDirectory() as t:
        s, lg = _env(Path(t))
        # GOOD and BAD are held, both 4 days from expiry
        for sym, lot in (("GOOD", 500), ("BAD", 300)):
            lg.record_fill("paper", "carry", ins.equity(sym), "BUY", lot, 1000.0, 0.0, "x")
            lg.record_fill("paper", "carry", ins.future(sym, near), "SELL", lot, 1005.0, 0.0, "y")
        roll = pd.DataFrame({"symbol": ["GOOD", "BAD"], "roll_yield": [0.08, 0.03],
                             "excess_yield": [0.025, -0.025]})
        rows = [{"symbol": "NEW", "expiry": pd.Timestamp(nxt), "days": 32, "eligible": True, "rank_excess": 0.03,
                 "excess_yield": 0.03, "net_yield": 0.085, "capital": 100000.0, "lot": 250, "spot": 1000.0,
                 "fut": 1010.0}]
        orders, notes = plan_carry(today, lg, ins, s, CARRY_CFG, _screen(rows, roll))
        sides = [(o["symbol"], o["side"], o["inst"]["kind"]) for o in orders]
        assert ("GOOD", "BUY", "FUT") in sides and ("GOOD", "SELL", "FUT") in sides   # roll
        assert ("BAD", "BUY", "FUT") in sides and ("BAD", "SELL", "EQ") in sides      # exit
        assert ("NEW", "BUY", "EQ") in sides and ("NEW", "SELL", "FUT") in sides      # entry (3rd slot)
        assert any("ROLL" in n for n in notes) and any("EXIT" in n for n in notes)


class _PartialBroker(PaperBroker):
    """Fills only half of every order, then never more (to test partial-fill handling)."""
    def place(self, inst, side, qty, price, product):
        oid = super().place(inst, side, qty, price, product)
        o = self.state["orders"][oid]
        if o["status"] == "complete":
            o["status"], o["filled"] = "open", qty // 2
        return oid

    def order_status(self, order_id):
        o = self.state["orders"][order_id]
        return (o["status"], o["filled"], o["price"], o["text"])

    def modify(self, *a, **k):
        pass


def test_partial_first_leg_is_urgent():
    with tempfile.TemporaryDirectory() as t:
        s, lg = _env(Path(t))
        exp = (date.today() + timedelta(days=30)).isoformat()
        e, f = _eq("PRT", 30), _fut("PRT", 31, 400, exp)
        b = _PartialBroker(Path(t) / "paper.json", closes={"30": 500.0, "31": 505.0})
        ex = Executor(b, lg, s, CARRY_CFG, live=False, sleep=lambda x: None, log=lambda *x: None)
        ex.run({"orders": [_order("c", 1, "carry", e, "BUY", 400, "DELIVERY", "buy shares", two_leg=True),
                           _order("c", 2, "carry", f, "SELL", 400, "CARRYFORWARD", "sell future", two_leg=True)]})
        assert lg.owned_qty("carry", "PRT-EQ") == 200          # the half that filled is on the books
        assert lg.owned_qty("carry", f["tradingsymbol"]) == 0  # the future was never tried
        assert any(ev["level"] == "URGENT" for ev in lg.recent_events())


def test_live_mode_guards():
    from trader import cli
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        s, lg = _env(t)
        lg.set_state("mode", "paper")
        a = _eq("AAA", 1)
        from trader.orders import write_pending
        write_pending(s.pending_path, [_order("g", 1, "momentum", a, "BUY", 1, "DELIVERY", ref_price=100.0)],
                      [], "2026-12-11")
        txt = (t / "trader.toml").read_text().replace('mode = "paper"', 'mode = "live"')
        (t / "trader.toml").write_text(txt)
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["--settings", str(t / "trader.toml"), "execute", "--auto"])   # waits, consumes nothing
        assert json.loads(s.pending_path.read_text())["orders"], "scheduled run must not use up a live plan"
        for argv in (["execute"], ["execute", "--live", "--yes"]):
            try:
                with redirect_stdout(out):
                    cli.main(["--settings", str(t / "trader.toml")] + argv)
                raise AssertionError("should have refused")
            except SystemExit as exc:
                assert "live" in str(exc) or "ledger" in str(exc), exc
        assert not lg.positions()


# ----------------------------------------------------------------------- SmartAPI response parsing
class _FakeSmartConnect:
    """Responses shaped like Angel One's documented JSON (no network)."""
    def __init__(self):
        self.placed = []
    def getMarketData(self, mode, toks):
        ex, t = next(iter(toks.items()))
        return {"status": True, "data": {"fetched": [{"exchange": ex, "symbolToken": x, "ltp": 101.5,
                "depth": {"buy": [{"price": 101.45, "quantity": 10}], "sell": [{"price": 101.55, "quantity": 5}]}}
                for x in t], "unfetched": []}}
    def placeOrder(self, params):
        self.placed.append(params)
        return "250101000000123"
    def orderBook(self):
        return {"status": True, "data": [{"orderid": "250101000000123", "status": "complete", "filledshares": "10",
                                          "averageprice": "101.55", "text": ""}]}
    def holding(self):
        return {"data": [{"tradingsymbol": "AAA-EQ", "quantity": "7", "t1quantity": "3"}]}
    def position(self):
        return {"data": [{"tradingsymbol": "AAA26JAN27FUT", "netqty": "-500"}]}
    def rmsLimit(self):
        return {"data": {"availablecash": "250000.50"}}
    def getCandleData(self, p):
        return {"status": True, "data": [["2026-12-08T00:00:00+05:30", 1, 2, 0.5, 1.5, 100],
                                         ["2026-12-09T00:00:00+05:30", 1.5, 2, 1, 1.8, 120]]}


def test_smartapi_parsing():
    from datetime import datetime
    from trader.broker import SmartAPIBroker
    b = SmartAPIBroker({}, orders_per_second=1000)
    b.api = _FakeSmartConnect()
    b._hist.gap = b._data.gap = 0
    q = b.quotes([_eq("AAA", 7)])["7"]
    assert q.ltp == 101.5 and q.bid == 101.45 and q.ask == 101.55
    oid = b.place(_eq("AAA", 7), "BUY", 10, 101.6, "DELIVERY")
    assert b.api.placed[0]["ordertype"] == "LIMIT" and b.api.placed[0]["quantity"] == "10"
    assert b.order_status(oid)[:3] == ("complete", 10, 101.55)
    assert b.holdings() == {"AAA-EQ": 10} and b.positions() == {"AAA26JAN27FUT": -500}
    assert b.funds() == 250000.50
    df = b.candles("NSE", "7", datetime(2026, 12, 1), datetime(2026, 12, 9))
    assert list(df["close"]) == [1.5, 1.8] and str(df["date"].iloc[-1].date()) == "2026-12-09"


# ----------------------------------------------------------------------- end to end
def _synthetic_history(dirpath: Path, token: str, n: int, drift: float, seed: int, start=100.0):
    idx = pd.bdate_range(end=pd.Timestamp("2026-12-01"), periods=n)
    rng = np.random.default_rng(seed)
    c = start * np.exp(np.cumsum(drift + rng.normal(0, 0.012, n)))
    pd.DataFrame({"date": idx, "open": c, "high": c * 1.01, "low": c * 0.99, "close": c,
                  "volume": np.full(n, 2_000_000)}).to_csv(dirpath / f"NSE_{token}.csv", index=False)


def test_end_to_end_paper_run():
    fo_zip = ROOT / "data" / "raw" / "fo" / "BhavCopy_NSE_FO_0_0_0_20261201_F_0000.csv.zip"
    if not fo_zip.exists():
        print("  (skipped: no cached NSE files for 1 Dec 2026)")
        return
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        shutil.copytree(ROOT / "data" / "raw", t / "data" / "raw")
        shutil.copy(ROOT / "config.toml", t / "config.toml")
        s, lg = _env(t, '[momentum]\n' if False else "")
        # synthetic Angel master from the real F&O file
        with zipfile.ZipFile(fo_zip) as z:
            raw = pd.read_csv(z.open(z.namelist()[0]), low_memory=False)
        stf = raw[raw["FinInstrmTp"].astype(str).str.strip() == "STF"]
        recs, tok = [], 1000
        for sym, g in stf.groupby("TckrSymb"):
            recs.append({"token": str(tok), "symbol": f"{sym}-EQ", "name": sym, "expiry": "", "strike": "-1",
                         "lotsize": "1", "instrumenttype": "", "exch_seg": "NSE", "tick_size": "5.0"}); tok += 1
            for r in g.itertuples():
                d = pd.Timestamp(r.XpryDt).date()
                recs.append({"token": str(tok), "symbol": f"{sym}{d:%d%b%y}FUT".upper(), "name": sym,
                             "expiry": f"{d:%d%b%Y}".upper(), "strike": "-1", "lotsize": str(int(r.NewBrdLotQty)),
                             "instrumenttype": "FUTSTK", "exch_seg": "NFO", "tick_size": "10.0"}); tok += 1
        (s.data_dir / "instruments").mkdir(parents=True)
        (s.data_dir / "instruments" / "scripmaster_20261201.json").write_text(json.dumps(recs))
        ins = Instruments.from_records(recs)
        hist_dir = s.data_dir / "history"
        hist_dir.mkdir(parents=True)
        syms = ins.fno_underlyings()[:40]
        for k, sym in enumerate(syms):
            _synthetic_history(hist_dir, ins.equity(sym)["token"], 300, 0.0004 * (k % 7), k)
        _synthetic_history(hist_dir, NIFTY_INDEX["token"], 300, 0.0006, 99, start=20000)
        from trader import cli
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["--settings", str(t / "trader.toml"), "eod", "--offline", "--date", "2026-12-01"])
        pend = json.loads(s.pending_path.read_text())
        kinds = {(o["sleeve"], o["side"]) for o in pend["orders"]}
        assert ("momentum", "BUY") in kinds, out.getvalue()[-2000:]
        assert (s.output_dir / "dashboard.html").exists()
        n_mom = sum(o["sleeve"] == "momentum" for o in pend["orders"])
        with redirect_stdout(out):
            try:
                cli.main(["--settings", str(t / "trader.toml"), "execute"])
            except SystemExit:
                pass
        held = [p for p in lg.positions("momentum")]
        assert len(held) == n_mom, (len(held), n_mom, out.getvalue()[-3000:])
        assert lg.cash("momentum") > 0
        # running the same plan twice is impossible: the pending file is cleared
        assert json.loads(s.pending_path.read_text())["orders"] == []
        print("   eod+execute output (tail):\n" + "\n".join("     " + l for l in out.getvalue().splitlines()[-12:]))


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(tests)} tests passed")
