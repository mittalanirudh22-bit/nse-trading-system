"""python -m trader <command>

  init          start the ledger with the sleeve amounts in trader.toml (once)
  check-login   test the Angel One login, static IP and data access (places no orders)
  eod           evening: carry screen, momentum ranks, trend filter -> orders for next morning
  execute       morning: place the planned orders (paper by default; --live for real orders)
  status        print sleeves, positions, planned orders and recent events
  dashboard     rebuild output/trader/dashboard.html
  set-value     record the value of the buffer or intraday sleeve (kept outside the system)
  stop / resume kill switch: while the STOP file exists nothing is placed
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from carry.config import load_config
from carry.nse import NSEUnavailable

from . import momentum as mom
from .broker import BrokerError, PaperBroker, SmartAPIBroker
from .carry_sleeve import plan_carry, run_screen
from .dashboard import build as build_dashboard
from .instruments import NIFTY_INDEX, InstrumentError, Instruments
from .ledger import Ledger
from .marketdata import History, yahoo_nifty
from .orders import Executor, read_pending, write_pending
from .settings import have_credentials, load_env, load_settings
from .tracker import value_sleeves


def _ledger(s, must_exist=True) -> Ledger:
    lg = Ledger(s.ledger_path)
    if must_exist and not lg.initialised():
        sys.exit("The system isn't set up yet: run  python -m trader init")
    return lg


def _feed(s, quiet=False):
    env = load_env(s.base_dir)
    if not have_credentials(env):
        if not quiet:
            print("  (no Angel One credentials in .env: using cached prices only)")
        return None
    try:
        return SmartAPIBroker(env, s.trading.orders_per_second).login()
    except BrokerError as exc:
        print(f"  ! {exc}. Continuing without live data.")
        return None


def _trend(lg):
    raw = lg.get_state("trend_json")
    return json.loads(raw) if raw else None


def _next_weekday(d: date) -> date:
    d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


# ======================================================================= commands
def cmd_init(args, s):
    lg = _ledger(s, must_exist=False)
    if lg.initialised():
        sys.exit(f"Already set up (ledger: {s.ledger_path}). To start over, delete the folder {s.data_dir}.")
    sleeves = {"carry": s.sleeves.carry, "momentum": s.sleeves.momentum,
               "buffer": s.sleeves.buffer, "intraday": s.sleeves.intraday}
    lg.initialise(sleeves, date.today().isoformat())
    lg.set_state("mode", s.trading.mode)
    lg.event("INFO", f"System started in {s.trading.mode} mode with "
                     + ", ".join(f"{k} Rs {v:,.0f}" for k, v in sleeves.items()))
    print(f"Ledger created: {s.ledger_path}")
    print("Sleeves: " + ", ".join(f"{k} Rs {v:,.0f}" for k, v in sleeves.items()))
    print(f"Mode: {s.trading.mode}. Next: python -m trader check-login, then python -m trader eod")


def cmd_check_login(args, s):
    env = load_env(s.base_dir)
    if not have_credentials(env):
        sys.exit("Missing credentials. Copy .env.example to .env and fill in all four ANGEL_ values.")
    try:
        b = SmartAPIBroker(env, s.trading.orders_per_second).login()
    except BrokerError as exc:
        sys.exit(f"Login failed: {exc}")
    print("Login OK.")
    try:
        print(f"Available cash/margin per Angel One: Rs {b.funds():,.0f}")
    except Exception as exc:
        print(f"  ! couldn't read funds: {exc}")
    try:
        ins = Instruments.load(s.data_dir / "instruments")
        rel = ins.equity("RELIANCE")
        q = b.quotes([rel]).get(str(rel["token"]))
        print(f"Live quote check: RELIANCE {q.ltp if q else 'no quote'}"
              + (f" (bid {q.bid}, ask {q.ask})" if q and q.bid else ""))
    except Exception as exc:
        print(f"  ! quote check failed: {exc}")
    try:
        df = b.candles(NIFTY_INDEX["exchange"], NIFTY_INDEX["token"], datetime.now() - timedelta(days=10), datetime.now())
        print(f"History check: {len(df)} NIFTY daily candles in the last 10 days")
    except Exception as exc:
        print(f"  ! history check failed: {exc}")
    print("No orders were placed. Order placement also needs your static IP registered with Angel One "
          "(SmartAPI > profile) and the NSE undertaking; see TRADER_README.md.")


def cmd_eod(args, s):
    lg = _ledger(s)
    today = datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else date.today()
    carry_cfg = load_config(s.base_dir / s.carry.carry_config)
    feed = None if args.offline else _feed(s)
    print(f"Evening run for {today:%d %b %Y} ({s.trading.mode} mode)")
    try:
        ins = Instruments.load(s.data_dir / "instruments", offline=args.offline, today=today)
    except InstrumentError as exc:
        sys.exit(f"Instrument list unavailable: {exc}")
    hist = History(s.data_dir / "history", feed=feed, offline=args.offline)
    notes: list[str] = []

    # ---------------------------------------------------------------- trend filter
    nifty_df = hist.daily(NIFTY_INDEX, days=300, today=today)
    nifty = nifty_df.set_index("date")["close"] if not nifty_df.empty else pd.Series(dtype=float)
    if len(nifty) < s.momentum.trend_ma_days and not args.offline:
        try:
            nifty = yahoo_nifty(300)
            nifty = nifty[nifty.index.date <= today]
        except Exception as exc:
            print(f"  ! NIFTY history unavailable from Yahoo too: {exc}")
    prev = lg.get_state("trend_on")
    prev_on = None if prev is None else prev == "True"
    try:
        ts = mom.trend_state(nifty, s.momentum, prev_on)
        trend = {"on": ts.on, "close": ts.close, "average": ts.average, "date": ts.date}
        print(f"  Trend filter: NIFTY {ts.close:,.0f} vs {s.momentum.trend_ma_days}-day average {ts.average:,.0f} -> "
              + ("ON" if ts.on else "OFF"))
        if prev_on is not None and prev_on != ts.on:
            notes.append(f"TREND FILTER switched {'ON' if ts.on else 'OFF'}: momentum will "
                         + ("buy its holdings" if ts.on else "sell everything") + " in the morning")
    except ValueError as exc:
        trend, ts = None, None
        notes.append(f"Trend filter not available ({exc}): momentum trades skipped tonight")
        print(f"  ! {exc}")

    # ---------------------------------------------------------------- momentum
    syms = ins.fno_underlyings()
    insts = {x: ins.equity(x) for x in syms}
    print(f"  Momentum universe: {len(syms)} F&O stocks; updating price history...")
    closes, values = hist.matrix(list(insts.values()), days=420, today=today)
    scores = mom.score_table(closes, values, s.momentum) if not closes.empty else pd.DataFrame()
    held = {p["symbol"]: p["qty"] for p in lg.positions("momentum") if p["kind"] == "EQ"}
    last_px = closes.ffill().iloc[-1].to_dict() if not closes.empty else {}
    mom_value = lg.cash("momentum") + sum(q * last_px.get(sym, 0) for sym, q in held.items())
    month = today.strftime("%Y-%m")
    rebalance = lg.get_state("last_rebalance_month") != month
    orders: list[dict] = []
    meta = {}
    if ts is not None and (scores is not None and not scores.empty):
        mp = mom.plan(scores, held, mom_value, s.momentum, ts.on, rebalance)
        # buys must fit the cash left after the sells
        cash_after = lg.cash("momentum") + sum(q * last_px.get(sym, 0) for sym, q in mp["sell"].items())
        cost = sum(q * last_px.get(sym, 0) for sym, q in mp["buy"].items())
        if cost > cash_after * 0.995 and cost > 0:
            f = cash_after * 0.995 / cost
            mp["buy"] = {k: int(q * f) for k, q in mp["buy"].items() if int(q * f) > 0}
        for sym, q in mp["sell"].items():
            orders.append({"group": f"mom-sell-{sym}", "leg": 1, "sleeve": "momentum", "symbol": sym,
                           "inst": insts.get(sym) or ins.equity(sym), "side": "SELL", "qty": int(q),
                           "product": "DELIVERY", "note": "momentum: " + ("trend filter off" if not ts.on else "dropped out of the top 40"),
                           "ref_price": last_px.get(sym)})
        for sym, q in mp["buy"].items():
            orders.append({"group": f"mom-buy-{sym}", "leg": 1, "sleeve": "momentum", "symbol": sym,
                           "inst": insts[sym], "side": "BUY", "qty": int(q), "product": "DELIVERY",
                           "note": f"momentum: rank {int(scores.set_index('symbol').loc[sym, 'rank'])}",
                           "ref_price": last_px.get(sym)})
        notes.append("MOMENTUM: " + mp["why"])
        if ts.on and (rebalance or not held):
            meta["momentum_rebalance_month"] = month
    else:
        notes.append("MOMENTUM: no plan tonight (missing price history or trend data)")
    notes += hist.notes[:10]

    # ---------------------------------------------------------------- carry
    screen = None
    try:
        screen = run_screen(carry_cfg, offline=args.offline, on_date=today)
        print(f"  Carry screen for {screen['date']}: {int(screen['rows']['eligible'].sum())} eligible contracts")
        corders, cnotes = plan_carry(today, lg, ins, s, carry_cfg, screen)
        for o in corders:  # reference closes for paper pricing
            r = screen["rows"]
            if o["inst"]["kind"] == "EQ":
                hit = r[r["symbol"] == o["symbol"]]
                o["ref_price"] = float(hit["spot"].iloc[0]) if not hit.empty else None
            else:
                hit = r[(r["symbol"] == o["symbol"]) & (r["expiry"].dt.date.astype(str) == o["inst"]["expiry"])]
                o["ref_price"] = float(hit["fut"].iloc[0]) if not hit.empty else None
        orders = corders + orders
        notes = cnotes + notes
        if screen["warning"]:
            notes.append("Carry price check: " + screen["warning"].splitlines()[0])
    except NSEUnavailable as exc:
        notes.append(f"CARRY: NSE files unavailable tonight ({exc}); carry not planned")
        print(f"  ! NSE files unavailable: {exc}")

    for_date = _next_weekday(today).isoformat()
    write_pending(s.pending_path, orders, notes, for_date)
    pending = read_pending(s.pending_path)
    pending.update(meta)
    s.pending_path.write_text(json.dumps(pending, indent=1, default=str), encoding="utf-8")
    if ts is not None:
        lg.set_state("trend_on", ts.on)
        lg.set_state("trend_json", json.dumps(trend))
    if scores is not None and not scores.empty:
        lg.set_state("ranks_json", json.dumps({r.symbol: (None if pd.isna(r.rank) else int(r.rank))
                                               for r in scores.itertuples()}))

    # ---------------------------------------------------------------- value + dashboard
    prices = {str(insts[k]["token"]): v for k, v in last_px.items() if k in insts and pd.notna(v)}
    if screen is not None:
        r = screen["rows"]
        for p in lg.positions("carry"):
            if p["kind"] == "EQ":
                hit = r[r["symbol"] == p["symbol"]]
                if not hit.empty:
                    prices[str(p["token"])] = float(hit["spot"].iloc[0])
            else:
                hit = r[(r["symbol"] == p["symbol"]) & (r["expiry"].dt.date.astype(str) == p["expiry"])]
                if not hit.empty:
                    prices[str(p["token"])] = float(hit["fut"].iloc[0])
    val = value_sleeves(lg, prices)
    lg.snapshot(today.isoformat(), val["values"])
    lg.set_state("last_eod", datetime.now().isoformat(timespec="seconds"))
    html_path, _ = build_dashboard(s, lg, val, trend, pending, scores)
    print(f"\nPlanned for {for_date}: {len(orders)} orders")
    for n in notes:
        print("  - " + n)
    print(f"\nDashboard: {html_path}")


def cmd_execute(args, s):
    lg = _ledger(s)
    carry_cfg = load_config(s.base_dir / s.carry.carry_config)
    pending = read_pending(s.pending_path)
    if not pending.get("orders"):
        print("No planned orders.")
    live = bool(args.live)
    if args.auto:  # scheduled run: live only if trader.toml says live AND allows unattended orders
        if s.trading.mode == "live" and not s.trading.auto_confirm_live:
            print("Live mode without auto_confirm_live: waiting for you to run  python -m trader execute --live")
            return
        live = s.trading.mode == "live"
        args.yes = live
    if s.trading.mode == "live" and not live:
        sys.exit('trader.toml is in live mode: use  execute --live  (paper fills would mix into the live ledger)')
    book_mode = lg.get_state("mode", s.trading.mode)
    if book_mode != s.trading.mode:
        sys.exit(f"This ledger was started in {book_mode} mode but trader.toml now says {s.trading.mode}. "
                 f"Delete the folder {s.data_dir} and run  python -m trader init  to start the {s.trading.mode} "
                 "ledger cleanly.")
    env = load_env(s.base_dir)
    if live:
        if s.trading.mode != "live":
            sys.exit('Refusing: --live given but trader.toml has mode = "paper". Change it there first.')
        if not have_credentials(env):
            sys.exit("Refusing: no Angel One credentials in .env")
        if not (args.yes or s.trading.auto_confirm_live):
            if not sys.stdin.isatty():
                sys.exit("Refusing: live orders need --yes, or auto_confirm_live = true in trader.toml")
            print(f"About to place {len(pending.get('orders', []))} LIVE orders with real money:")
            for o in pending.get("orders", []):
                print(f"  {o['side']:4} {o['qty']:>6} {o['inst']['tradingsymbol']:<24} {o.get('note', '')}")
            if input("Type YES to place them: ").strip() != "YES":
                sys.exit("Cancelled. Nothing was placed.")
        try:
            broker = SmartAPIBroker(env, s.trading.orders_per_second).login()
        except BrokerError as exc:
            lg.event("URGENT", f"[live] login failed, nothing placed: {exc}")
            sys.exit(f"Login failed, nothing placed: {exc}")
    else:
        feed = _feed(s, quiet=True) if have_credentials(env) else None
        closes = {str(o["inst"]["token"]): o["ref_price"] for o in pending.get("orders", []) if o.get("ref_price")}
        for p in lg.positions():
            closes.setdefault(str(p["token"]), p["avg_price"])
        broker = PaperBroker(s.data_dir / "paper_broker.json", feed=feed, closes=closes)
        print("PAPER mode: fills are simulated" + (" on live Angel One quotes." if feed else " on last closing prices."))
    ex = Executor(broker, lg, s, carry_cfg, live=live)
    results = ex.run(pending)
    mom_failed = any(r["status"] == "failed" and r.get("order", {}).get("sleeve") == "momentum" for r in results)
    if pending.get("momentum_rebalance_month") and not s.stop_file.exists():
        if mom_failed:  # leave the rebalance open so tomorrow evening re-plans the missing trades
            lg.event("WARN", "Some momentum orders failed: the rebalance will be re-planned this evening")
        else:
            lg.set_state("last_rebalance_month", pending["momentum_rebalance_month"])
    # archive and clear so the same plan can't run twice
    if pending.get("orders") and not s.stop_file.exists():
        arch = s.data_dir / "pending_archive"
        arch.mkdir(parents=True, exist_ok=True)
        shutil.copy(s.pending_path, arch / f"pending_{datetime.now():%Y%m%d_%H%M%S}.json")
        write_pending(s.pending_path, [], ["This morning's orders have been placed; the next plan comes "
                                             "after the evening run."], pending.get("for_date", ""))
    lg.set_state("last_execute", datetime.now().isoformat(timespec="seconds"))
    # value at live/last prices
    pos = lg.positions()
    insts = [{"exchange": p["exchange"], "token": p["token"], "tradingsymbol": p["tradingsymbol"]} for p in pos]
    try:
        q = broker.quotes(insts) if insts else {}
        prices = {k: v.ltp for k, v in q.items() if v and v.ltp}
    except Exception:
        prices = {}
    val = value_sleeves(lg, prices)
    lg.snapshot(date.today().isoformat(), val["values"])
    html_path, _ = build_dashboard(s, lg, val, _trend(lg), read_pending(s.pending_path))
    filled = sum(r["status"] == "filled" for r in results)
    failed = sum(r["status"] == "failed" for r in results)
    print(f"\nDone: {filled} filled, {failed} failed, "
          f"{sum(r['status'] == 'skipped' for r in results)} skipped. Dashboard: {html_path}")
    if failed:
        sys.exit(2)


def cmd_status(args, s):
    lg = _ledger(s)
    val = value_sleeves(lg, {})
    v = val["values"]
    print(f"Mode: {s.trading.mode}   last evening run: {lg.get_state('last_eod', '-')}   "
          f"last morning run: {lg.get_state('last_execute', '-')}")
    print("Sleeves (positions at entry price): " + ", ".join(f"{k} Rs {v[k]:,.0f}" for k in
                                                           ("carry", "momentum", "buffer", "intraday"))
          + f"   total Rs {v['total']:,.0f}")
    for p in lg.positions():
        print(f"  {p['sleeve']:9} {p['tradingsymbol']:<24} qty {p['qty']:>7}  entry {p['avg_price']:,.2f}")
    pend = read_pending(s.pending_path)
    print(f"Planned orders: {len(pend.get('orders', []))}")
    for o in pend.get("orders", []):
        print(f"  {o['side']:4} {o['qty']:>6} {o['inst']['tradingsymbol']:<24} {o.get('note', '')}")
    if s.stop_file.exists():
        print("STOP file present: no orders will be placed.")
    for e in lg.recent_events(10)[::-1]:
        print(f"  {e['ts'][:16]} {e['level']:6} {e['text']}")


def cmd_dashboard(args, s):
    lg = _ledger(s)
    val = value_sleeves(lg, {})
    p, _ = build_dashboard(s, lg, val, _trend(lg), read_pending(s.pending_path))
    print(p)


def cmd_set_value(args, s):
    lg = _ledger(s)
    if args.sleeve not in ("buffer", "intraday"):
        sys.exit("set-value is only for buffer or intraday (carry and momentum are valued from positions)")
    lg.set_manual_value(args.sleeve, args.amount)
    lg.event("INFO", f"{args.sleeve} value set to Rs {args.amount:,.0f}")
    print(f"{args.sleeve} = Rs {args.amount:,.0f}")


def cmd_stop(args, s):
    s.stop_file.write_text(f"stopped {datetime.now().isoformat(timespec='seconds')}\n", encoding="utf-8")
    _ledger(s, must_exist=False).event("WARN", "STOP: kill switch on, no orders will be placed")
    print(f"Kill switch ON ({s.stop_file}). No orders will be placed until you run: python -m trader resume")


def cmd_resume(args, s):
    if s.stop_file.exists():
        s.stop_file.unlink()
    _ledger(s, must_exist=False).event("INFO", "Kill switch off")
    print("Kill switch OFF.")


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m trader", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--settings", default="trader.toml")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    sub.add_parser("check-login")
    e = sub.add_parser("eod")
    e.add_argument("--date", help="YYYY-MM-DD (default today)")
    e.add_argument("--offline", action="store_true", help="cached files only")
    x = sub.add_parser("execute")
    x.add_argument("--live", action="store_true", help="place real orders (needs mode = \"live\" in trader.toml)")
    x.add_argument("--yes", action="store_true", help="don't ask for confirmation (live)")
    x.add_argument("--auto", action="store_true",
                   help="scheduled run: live only if mode = \"live\" and auto_confirm_live = true, else paper")
    sub.add_parser("status")
    sub.add_parser("dashboard")
    sv = sub.add_parser("set-value")
    sv.add_argument("sleeve")
    sv.add_argument("amount", type=float)
    sub.add_parser("stop")
    sub.add_parser("resume")
    args = p.parse_args(argv)
    s = load_settings(args.settings)
    {"init": cmd_init, "check-login": cmd_check_login, "eod": cmd_eod, "execute": cmd_execute,
     "status": cmd_status, "dashboard": cmd_dashboard, "set-value": cmd_set_value,
     "stop": cmd_stop, "resume": cmd_resume}[args.cmd](args, s)


if __name__ == "__main__":
    main()
