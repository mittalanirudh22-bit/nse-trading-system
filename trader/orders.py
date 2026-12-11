"""Order planning file + execution with safety checks.

The evening run writes data/trader/pending_orders.json. The morning run reads it,
re-checks live prices, and places the orders (simulated in paper mode).

Safety rules, checked on every order:
  * STOP file in the project folder -> nothing is placed
  * live orders only if trader.toml says mode = "live" AND the command was given --live
  * per-order, per-run count and per-run turnover caps
  * marketable LIMIT orders only, never more than price_collar_pct away from the last price
  * no order if the bid-ask spread is wider than max_spread_pct
  * sells and futures buy-backs never exceed what the ledger says the system owns
  * two-leg carry trades: shares first, then the future; if the second leg fails the
    position is flagged UNHEDGED in the ledger events and on the dashboard
"""
from __future__ import annotations

import json
import math
import time
from datetime import date, datetime
from pathlib import Path

from carry import costs as carry_costs
from carry import engine as carry_engine

from .broker import BrokerError


def write_pending(path: Path, orders: list[dict], notes: list[str], for_date: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"created": datetime.now().isoformat(timespec="seconds"),
                                "for_date": for_date, "orders": orders, "notes": notes},
                               indent=1, default=str), encoding="utf-8")


def read_pending(path: Path) -> dict:
    if not path.exists():
        return {"orders": [], "notes": [], "created": None}
    return json.loads(path.read_text(encoding="utf-8"))


def _round_tick(px: float, tick: float, up: bool) -> float:
    tick = tick or 0.05
    n = px / tick
    n = math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)
    return round(n * tick, 2)


def charges_for(inst: dict, side: str, value: float, carry_cfg) -> float:
    ch, br = carry_cfg.charges, carry_cfg.broker
    if inst["kind"] == "EQ":
        f = carry_costs.cash_buy if side == "BUY" else carry_costs.cash_sell
    else:
        f = carry_costs.fut_buy if side == "BUY" else carry_costs.fut_sell
    return float(f(value, ch, br)["total"])


class Executor:
    def __init__(self, broker, ledger, settings, carry_cfg, live: bool, sleep=time.sleep, log=print):
        self.broker, self.ledger, self.s, self.carry_cfg = broker, ledger, settings, carry_cfg
        self.live = live
        self.mode = "live" if live else "paper"
        self.sleep, self.log = sleep, log
        self.placed = 0
        self.turnover = 0.0
        self.results: list[dict] = []

    # ------------------------------------------------------------------ run
    def run(self, pending: dict) -> list[dict]:
        t = self.s.trading
        if self.s.stop_file.exists():
            self._alert("STOP file present: no orders placed. Delete the STOP file (or run `resume`) to continue.")
            return self.results
        created = pending.get("created")
        if created:
            age = (datetime.now() - datetime.fromisoformat(created)).days
            if age > 3:
                self._alert(f"pending orders are {age} days old: skipped. Run the evening step again first.")
                return self.results
        groups: dict[str, list[dict]] = {}
        for o in pending.get("orders", []):
            groups.setdefault(o["group"], []).append(o)
        for gid, legs in groups.items():
            legs.sort(key=lambda o: o.get("leg", 1))
            if not self._group_ok(legs):
                continue
            done = []
            for o in legs:
                if self.placed >= t.max_orders_per_run:
                    self._alert(f"order cap reached ({t.max_orders_per_run} per run): stopped")
                    return self.results
                ok = self._leg(o)
                done.append(ok)
                if ok is not True:
                    traded_before = any(d is True or d == "partial" for d in done[:-1])
                    if legs[0].get("two_leg") and (traded_before or ok == "partial"):
                        self._alert(f"{legs[0]['symbol']}: '{o['note']}' did not complete after earlier fills. "
                                    "Position may be UNHEDGED: check it in Angel One now.", level="URGENT")
                    break
        return self.results

    # ------------------------------------------------------------------ checks
    def _group_ok(self, legs: list[dict]) -> bool:
        cond = legs[0].get("condition")
        if not cond or cond.get("type") != "carry_entry" or not self.s.carry.use_live_quotes:
            return True
        eq = next(o for o in legs if o["inst"]["kind"] == "EQ")
        fut = next(o for o in legs if o["inst"]["kind"] == "FUT")
        q = self.broker.quotes([eq["inst"], fut["inst"]])
        qe, qf = q.get(str(eq["inst"]["token"])), q.get(str(fut["inst"]["token"]))
        if not qe or not qf:
            self._skip(legs[0], "no live quote for the carry check")
            return False
        spot = qe.ask or qe.ltp
        futp = qf.bid or qf.ltp
        days = (date.fromisoformat(fut["inst"]["expiry"]) - date.today()).days
        if days <= 0:
            self._skip(legs[0], "contract expires today")
            return False
        r = carry_engine.what_if(eq["symbol"], spot, futp, int(fut["inst"]["lot"]), days, self.carry_cfg)
        if r["excess_yield"] < cond["min_excess"]:
            self._skip(legs[0], f"live carry {r['net_yield']:.2%} a year ({r['excess_yield']:+.2%} vs T-bill) is "
                                f"below the {cond['min_excess']:.0%} entry bar at live prices")
            return False
        if self.live:
            need = eq["qty"] * spot + fut["qty"] * futp * self.carry_cfg.capital.futures_margin_pct
            have = self.broker.funds()
            if have < need:
                self._skip(legs[0], f"needs about Rs {need:,.0f} (shares + futures margin), "
                                    f"Angel One shows Rs {have:,.0f} available")
                return False
        self.log(f"  {eq['symbol']}: live carry {r['net_yield']:.2%} a year ({r['excess_yield']:+.2%} vs T-bill), entering")
        return True

    def _owned_ok(self, o: dict) -> bool:
        inst, side, qty = o["inst"], o["side"], int(o["qty"])
        owned = self.ledger.owned_qty(o["sleeve"], inst["tradingsymbol"])
        if inst["kind"] == "EQ" and side == "SELL":
            if qty > owned:
                return self._fail(o, f"would sell {qty} but the system owns only {owned}")
            if self.live:
                held = self.broker.holdings().get(inst["tradingsymbol"], 0)
                if held < qty:
                    return self._fail(o, f"demat shows {held} shares, fewer than the {qty} to sell")
        if inst["kind"] == "FUT" and side == "BUY" and o.get("closing", True):
            if owned >= 0 or qty > -owned:
                return self._fail(o, f"would buy back {qty} but the system is short only {-owned if owned < 0 else 0}")
        if inst["kind"] == "FUT" and qty % int(inst.get("lot") or 1):
            return self._fail(o, f"quantity {qty} is not a multiple of the lot ({inst['lot']})")
        return True

    # ------------------------------------------------------------------ one order
    def _leg(self, o: dict) -> bool:
        t = self.s.trading
        if not self._owned_ok(o):
            return False
        inst, side, qty = o["inst"], o["side"], int(o["qty"])
        filled_total, cost_total, oid = 0, 0.0, None
        for attempt in range(t.max_reprices + 1):
            q = self.broker.quotes([inst]).get(str(inst["token"]))
            if q is None or not q.ltp:
                return self._fail(o, "no quote")
            if q.bid and q.ask:
                mid = (q.bid + q.ask) / 2
                if (q.ask - q.bid) / mid > t.max_spread_pct:
                    return self._fail(o, f"spread {(q.ask - q.bid) / mid:.2%} wider than {t.max_spread_pct:.2%}")
            if side == "BUY":
                px = min((q.ask or q.ltp) * (1 + t.limit_buffer_pct), q.ltp * (1 + t.price_collar_pct))
                px = _round_tick(px, inst.get("tick", 0.05), up=True)
            else:
                px = max((q.bid or q.ltp) * (1 - t.limit_buffer_pct), q.ltp * (1 - t.price_collar_pct))
                px = _round_tick(px, inst.get("tick", 0.05), up=False)
            remaining = qty - filled_total
            value = remaining * px
            if value > t.max_order_value:
                return self._fail(o, f"order value Rs {value:,.0f} above the Rs {t.max_order_value:,.0f} cap")
            if self.turnover + value > t.max_turnover_per_run:
                return self._fail(o, f"run turnover cap Rs {t.max_turnover_per_run:,.0f} reached")
            try:
                if oid is None:
                    oid = self.broker.place(inst, side, remaining, px, o["product"])
                    self.placed += 1
                    self.turnover += value
                else:  # Angel One's modify takes the order's full quantity, not what's left
                    self.broker.modify(oid, inst, side, qty, px, o["product"])
            except BrokerError as exc:
                return self._fail(o, str(exc))
            status, filled, avg, text = self._wait(oid)
            if status == "complete":
                self._book(o, filled - filled_total if filled else remaining, avg or px, oid)
                return self._ok(o, qty, avg or px, oid)
            if status in ("rejected", "cancelled"):
                if filled > filled_total:
                    self._book(o, filled - filled_total, avg or px, oid)
                    filled_total = filled
                self._fail(o, f"{status}: {text}" + (f" ({filled_total} of {qty} filled)" if filled_total else ""))
                return "partial" if filled_total else False
            if filled > filled_total:  # partial: book what filled, keep repricing the rest
                self._book(o, filled - filled_total, avg or px, oid)
                filled_total = filled
        try:
            self.broker.cancel(oid)
        except Exception:
            pass
        status, filled, avg, _ = self.broker.order_status(oid)  # it may have filled while cancelling
        if filled > filled_total:
            self._book(o, filled - filled_total, avg or px, oid)
            filled_total = filled
        if filled_total >= qty:
            return self._ok(o, qty, avg or px, oid)
        self._fail(o, f"not filled after {t.max_reprices} reprices; cancelled"
                      + (f" ({filled_total} of {qty} filled)" if filled_total else ""))
        return "partial" if filled_total else False

    def _wait(self, oid: str):
        t = self.s.trading
        waited, step = 0, 3
        status, filled, avg, text = self.broker.order_status(oid)
        while status == "open" and waited < t.fill_wait_seconds:
            self.sleep(step)
            waited += step
            status, filled, avg, text = self.broker.order_status(oid)
        return status, filled, avg, text

    def _book(self, o, qty, price, oid):
        if qty <= 0:
            return
        ch = charges_for(o["inst"], o["side"], qty * price, self.carry_cfg)
        self.ledger.record_fill(self.mode, o["sleeve"], o["inst"], o["side"], qty, price, ch, oid, o.get("note", ""))

    # ------------------------------------------------------------------ results
    def _ok(self, o, qty, price, oid):
        msg = f"{o['side']} {qty} {o['inst']['tradingsymbol']} @ {price:.2f} ({o['note']})"
        self.results.append({"status": "filled", "order": o, "price": price, "order_id": oid, "text": msg})
        self.ledger.event("INFO", f"[{self.mode}] {msg}")
        self.log("  filled  " + msg)
        return True

    def _fail(self, o, why):
        msg = f"{o['side']} {o['qty']} {o['inst']['tradingsymbol']}: {why}"
        self.results.append({"status": "failed", "order": o, "text": msg})
        self.ledger.event("WARN", f"[{self.mode}] {msg}")
        self.log("  FAILED  " + msg)
        return False

    def _skip(self, o, why):
        msg = f"{o['symbol']}: skipped, {why}"
        self.results.append({"status": "skipped", "order": o, "text": msg})
        self.ledger.event("INFO", f"[{self.mode}] {msg}")
        self.log("  skipped " + msg)

    def _alert(self, text, level="WARN"):
        self.results.append({"status": "alert", "text": text})
        self.ledger.event(level, f"[{self.mode}] {text}")
        self.log(("  !!! " if level == "URGENT" else "  ! ") + text)
