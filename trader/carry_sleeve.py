"""Carry sleeve: run the nse-carry screen, then decide rolls, exits and new entries.

Rules
  * Near expiry (within roll_window_days): roll to next month if the roll still beats the
    T-bill (min_excess_roll), otherwise exit both legs before expiry.
  * New entries: at most one per evening, only while fewer than max_positions are open,
    only contracts with 15+ days left whose curve-checked yield beats the T-bill by
    min_excess_entry, and only if the sleeve has the cash for the shares plus margin.
  * Every entry is re-checked at live bid/ask in the morning before any order is placed.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

import pandas as pd

from carry import cli as carry_cli
from carry import engine as carry_engine
from carry.nse import NSEClient, load_positions

from .instruments import InstrumentError


def run_screen(carry_cfg, offline: bool = False, on_date: date | None = None):
    client = NSEClient(carry_cfg.base_dir / "data" / "raw", offline=offline, verbose=False)
    d = client.latest_trading_day(on_date or date.today())
    cash, fo = client.cash_bhavcopy(d), client.fo_bhavcopy(d)
    ban = client.ban_list(d) if carry_cfg.market.exclude_ban_list else set()
    divs = carry_cli._dividends(client, carry_cfg, d, d + timedelta(days=carry_cfg.market.max_days_to_expiry + 5))
    allrows = carry_engine.compute_carry(cash, fo, d, carry_cfg, ban=ban, divs=divs, apply_filters=False)
    allrows, warning = carry_cli._curve_adjust(allrows, cash, fo, d, carry_cfg, ban, divs)
    roll = carry_engine.compute_roll(allrows, carry_cfg)
    return {"date": d, "rows": allrows, "roll": roll, "ban": ban, "warning": warning}


def _held(ledger) -> dict[str, dict]:
    out: dict[str, dict] = defaultdict(lambda: {"eq": None, "fut": []})
    for p in ledger.positions("carry"):
        if p["kind"] == "EQ":
            out[p["symbol"]]["eq"] = p
        else:
            out[p["symbol"]]["fut"].append(p)
    return out


def _inst(p: dict) -> dict:
    return {"exchange": p["exchange"], "tradingsymbol": p["tradingsymbol"], "token": p["token"],
            "symbol": p["symbol"], "tick": p["tick"], "lot": p["lot"], "kind": p["kind"], "expiry": p["expiry"]}


def margin_reserved(ledger, carry_cfg) -> float:
    cap = carry_cfg.capital
    return sum(abs(p["qty"]) * p["avg_price"] * cap.futures_margin_pct * cap.cash_margin_fraction
               for p in ledger.positions("carry") if p["kind"] == "FUT")


def plan_carry(today: date, ledger, instruments, settings, carry_cfg, screen: dict):
    c = settings.carry
    orders, notes = [], []
    rows, roll, ban = screen["rows"], screen["roll"], screen["ban"]
    roll_by = roll.set_index("symbol") if roll is not None and not roll.empty else pd.DataFrame()
    held = _held(ledger)
    n = 0

    def leg(group, k, sleeve, inst, side, qty, product, note, **extra):
        return {"group": group, "leg": k, "sleeve": sleeve, "symbol": inst["symbol"], "inst": inst,
                "side": side, "qty": int(qty), "product": product, "note": note, **extra}

    # ---------------------------------------------------------- rolls and exits
    for sym, h in held.items():
        if not h["fut"]:
            if h["eq"]:
                notes.append(f"CARRY {sym}: shares held without a short future (unhedged). Check it.")
            continue
        near = sorted(h["fut"], key=lambda p: p["expiry"])[0]
        days_left = (date.fromisoformat(near["expiry"]) - today).days
        eq_qty = h["eq"]["qty"] if h["eq"] else 0
        short_qty = -near["qty"]
        if days_left > c.roll_window_days:
            notes.append(f"CARRY {sym}: hedged, {short_qty} short in the {near['expiry']} future, {days_left} days left")
            continue
        n += 1
        g = f"carry-{sym}-{today:%Y%m%d}"
        r = roll_by.loc[sym] if sym in roll_by.index else None
        nxt = [f for f in instruments.futures(sym) if f["expiry"] > near["expiry"]]
        can_roll = (r is not None and nxt and sym not in ban
                    and float(r["excess_yield"]) >= c.min_excess_roll)
        if can_roll:
            nf = nxt[0]
            lots = max(short_qty // int(near["lot"]), 1)
            new_qty = lots * int(nf["lot"])
            k = 1
            if new_qty > eq_qty:
                eq = instruments.equity(sym)
                orders.append(leg(g, k, "carry", eq, "BUY", new_qty - eq_qty, "DELIVERY",
                                  f"top up shares for next month's lot {nf['lot']}", two_leg=True)); k += 1
            orders.append(leg(g, k, "carry", _inst(near), "BUY", short_qty, "CARRYFORWARD",
                              "roll: buy back the near future", two_leg=True, closing=True)); k += 1
            orders.append(leg(g, k, "carry", nf, "SELL", new_qty, "CARRYFORWARD",
                              "roll: sell the next future", two_leg=True)); k += 1
            if new_qty < eq_qty and h["eq"]:
                orders.append(leg(g, k, "carry", _inst(h["eq"]), "SELL", eq_qty - new_qty, "DELIVERY",
                                  "sell shares no longer hedged (lot size fell)"))
            notes.append(f"CARRY {sym}: ROLL to {nf['expiry']} (roll {float(r['roll_yield']):.1%} a year, "
                         f"{float(r['excess_yield']):+.1%} vs T-bill)")
        else:
            why = ("in F&O ban" if sym in ban else "no next-month contract" if not nxt else
                   "next month too thin to judge" if r is None else
                   f"roll only {float(r['roll_yield']):.1%} a year, below the T-bill")
            orders.append(leg(g, 1, "carry", _inst(near), "BUY", short_qty, "CARRYFORWARD",
                              "exit: buy back the future", two_leg=True, closing=True))
            if h["eq"]:
                orders.append(leg(g, 2, "carry", _inst(h["eq"]), "SELL", eq_qty, "DELIVERY",
                                  "exit: sell the shares", two_leg=True))
            notes.append(f"CARRY {sym}: EXIT before expiry ({why})")

    # ---------------------------------------------------------- one new entry a night
    open_syms = {s for s, h in held.items() if h["fut"] or h["eq"]}
    manual = set(load_positions(carry_cfg.base_dir / (carry_cfg.positions.file if carry_cfg.positions
                                                       else "positions.csv"))["symbol"])
    if len(open_syms) < c.max_positions:
        free = ledger.cash("carry") - margin_reserved(ledger, carry_cfg)
        e = rows[rows["eligible"]].copy()
        if "rank_excess" in e:
            e = e[e["rank_excess"].notna()]
            e["rank_value"] = e["rank_excess"]
        else:
            e["rank_value"] = e["excess_yield"]
        e = e[(e["days"] >= c.min_days_entry) & (e["rank_value"] >= c.min_excess_entry)
              & (~e["symbol"].isin(open_syms)) & (~e["symbol"].isin(ban)) & (~e["symbol"].isin(manual))]
        e = e[e["capital"] <= free].sort_values("rank_value", ascending=False)
        picked = None
        for r in e.itertuples():
            try:
                eq = instruments.equity(r.symbol)
                fut = instruments.future(r.symbol, pd.Timestamp(r.expiry).date())
            except InstrumentError:
                continue
            if int(fut["lot"]) != int(r.lot):
                continue
            picked = (r, eq, fut)
            break
        if picked:
            r, eq, fut = picked
            g = f"carry-{r.symbol}-{today:%Y%m%d}-new"
            cond = {"type": "carry_entry", "min_excess": c.min_excess_entry}
            orders.append(leg(g, 1, "carry", eq, "BUY", int(fut["lot"]), "DELIVERY",
                              "carry entry: buy shares", two_leg=True, condition=cond))
            orders.append(leg(g, 2, "carry", fut, "SELL", int(fut["lot"]), "CARRYFORWARD",
                              "carry entry: sell the future", two_leg=True, condition=cond))
            notes.append(f"CARRY {r.symbol}: NEW ENTRY planned, {fut['expiry']} future, {r.days} days, "
                         f"{r.net_yield:.1%} a year ({r.rank_value:+.1%} vs T-bill), capital ~Rs {r.capital:,.0f}. "
                         "Re-checked at live prices before placing.")
        elif not e.empty or free > 0:
            notes.append(f"CARRY: no new entry tonight (free cash Rs {free:,.0f}; "
                         f"{len(e)} contracts pass the {c.min_excess_entry:.0%} bar and fit the cash)")
    return orders, notes
