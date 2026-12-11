"""Broker access: Angel One SmartAPI for live trading, and a paper broker with the same interface.

Paper mode can still use SmartAPI for prices and history (read-only) if credentials are
set, so paper trades are simulated on real live quotes. Without credentials it prices
from the cached daily closes.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path

import pandas as pd


@dataclass
class Quote:
    ltp: float
    bid: float | None = None
    ask: float | None = None


class BrokerError(Exception):
    pass


class _Throttle:
    def __init__(self, per_second: float):
        self.gap = 1.0 / max(per_second, 0.1)
        self.last = 0.0

    def wait(self):
        dt = time.monotonic() - self.last
        if dt < self.gap:
            time.sleep(self.gap - dt)
        self.last = time.monotonic()


def _status(raw: str) -> str:
    s = (raw or "").lower()
    if "complete" in s:
        return "complete"
    if "reject" in s:
        return "rejected"
    if "cancel" in s:
        return "cancelled"
    return "open"


# ======================================================================= SmartAPI
class SmartAPIBroker:
    """Thin, defensive wrapper around Angel One's smartapi-python SDK."""

    name = "smartapi"

    def __init__(self, env: dict, orders_per_second: float = 2.0):
        self.env = env
        self.api = None
        self._orders = _Throttle(orders_per_second)
        self._hist = _Throttle(2.5)     # historical API allows ~3 requests a second
        self._data = _Throttle(5.0)

    def login(self):
        try:
            from SmartApi import SmartConnect
            import pyotp
        except ImportError as exc:
            raise BrokerError("smartapi-python / pyotp not installed: pip install -r requirements.txt") from exc
        kw = {"api_key": self.env["ANGEL_API_KEY"]}
        for k, arg in (("ANGEL_PUBLIC_IP", "clientPublicIp"), ("ANGEL_LOCAL_IP", "clientLocalIp"),
                       ("ANGEL_MAC", "clientMacAddress")):
            if self.env.get(k):
                kw[arg] = self.env[k]
        try:
            api = SmartConnect(**kw)
        except TypeError:  # older SDKs don't take the IP arguments
            api = SmartConnect(api_key=self.env["ANGEL_API_KEY"])
        totp = pyotp.TOTP(self.env["ANGEL_TOTP_SECRET"]).now()
        resp = api.generateSession(self.env["ANGEL_CLIENT_CODE"], self.env["ANGEL_PIN"], totp)
        if not isinstance(resp, dict) or not resp.get("status"):
            msg = resp.get("message") if isinstance(resp, dict) else str(resp)
            raise BrokerError(f"Angel One login failed: {msg}")
        self.api = api
        return self

    def _need(self):
        if self.api is None:
            self.login()

    # ------------------------------------------------------------ market data
    def quotes(self, insts: list[dict]) -> dict[str, Quote]:
        self._need()
        out: dict[str, Quote] = {}
        by_ex: dict[str, list[str]] = {}
        for i in insts:
            by_ex.setdefault(i["exchange"], []).append(str(i["token"]))
        for ex, toks in by_ex.items():
            for k in range(0, len(toks), 50):
                self._data.wait()
                try:
                    resp = self.api.getMarketData("FULL", {ex: toks[k:k + 50]})
                    rows = (resp or {}).get("data", {}).get("fetched", []) or []
                except Exception:
                    rows = []
                for r in rows:
                    depth = r.get("depth") or {}
                    buy = [d for d in depth.get("buy", []) if float(d.get("price", 0) or 0) > 0]
                    sell = [d for d in depth.get("sell", []) if float(d.get("price", 0) or 0) > 0]
                    out[str(r.get("symbolToken"))] = Quote(
                        ltp=float(r.get("ltp") or 0),
                        bid=float(buy[0]["price"]) if buy else None,
                        ask=float(sell[0]["price"]) if sell else None)
        missing = [i for i in insts if str(i["token"]) not in out]
        for i in missing:  # fall back to LTP one by one
            self._data.wait()
            try:
                r = self.api.ltpData(i["exchange"], i["tradingsymbol"], str(i["token"]))
                ltp = float(r["data"]["ltp"])
                out[str(i["token"])] = Quote(ltp=ltp)
            except Exception:
                pass
        return out

    def candles(self, exchange: str, token: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Daily OHLCV between two datetimes."""
        self._need()
        frames = []
        a = start
        while a <= end:  # the API caps a daily request at about 2000 days
            b = min(end, a + pd.Timedelta(days=1900))
            self._hist.wait()
            resp = None
            for attempt in range(3):
                try:
                    resp = self.api.getCandleData({"exchange": exchange, "symboltoken": str(token),
                                                   "interval": "ONE_DAY",
                                                   "fromdate": a.strftime("%Y-%m-%d 09:15"),
                                                   "todate": b.strftime("%Y-%m-%d 15:30")})
                    if resp and resp.get("data") is not None:
                        break
                except Exception:
                    resp = None
                time.sleep(1.0 + attempt)
            rows = (resp or {}).get("data") or []
            if rows:
                frames.append(pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]))
            a = b + pd.Timedelta(days=1)
        if not frames:
            return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume"])
        df = pd.concat(frames, ignore_index=True)
        df["date"] = pd.to_datetime(df["ts"].astype(str).str[:10])
        return df.drop(columns=["ts"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)

    # ------------------------------------------------------------ account
    def holdings(self) -> dict[str, int]:
        self._need()
        resp = self.api.holding() or {}
        out = {}
        for r in resp.get("data") or []:
            q = int(float(r.get("quantity") or 0)) + int(float(r.get("t1quantity") or 0))
            out[str(r.get("tradingsymbol"))] = out.get(str(r.get("tradingsymbol")), 0) + q
        return out

    def positions(self) -> dict[str, int]:
        self._need()
        resp = self.api.position() or {}
        out = {}
        for r in resp.get("data") or []:
            out[str(r.get("tradingsymbol"))] = out.get(str(r.get("tradingsymbol")), 0) + int(float(r.get("netqty") or 0))
        return out

    def funds(self) -> float:
        self._need()
        resp = self.api.rmsLimit() or {}
        d = resp.get("data") or {}
        for k in ("availablecash", "net"):
            if d.get(k) not in (None, ""):
                return float(d[k])
        return 0.0

    # ------------------------------------------------------------ orders
    def place(self, inst: dict, side: str, qty: int, price: float, product: str) -> str:
        self._need()
        self._orders.wait()
        params = {"variety": "NORMAL", "tradingsymbol": inst["tradingsymbol"], "symboltoken": str(inst["token"]),
                  "transactiontype": side, "exchange": inst["exchange"], "ordertype": "LIMIT",
                  "producttype": product, "duration": "DAY", "price": f"{price:.2f}",
                  "squareoff": "0", "stoploss": "0", "quantity": str(int(qty))}
        try:
            oid = self.api.placeOrder(params)
        except Exception as exc:
            raise BrokerError(f"order rejected by the API: {exc}") from exc
        if not oid:
            raise BrokerError("order not accepted (no order id returned)")
        return str(oid)

    def order_status(self, order_id: str) -> tuple[str, int, float, str]:
        self._need()
        self._data.wait()
        resp = self.api.orderBook() or {}
        for r in resp.get("data") or []:
            if str(r.get("orderid")) == str(order_id):
                return (_status(r.get("status") or r.get("orderstatus")), int(float(r.get("filledshares") or 0)),
                        float(r.get("averageprice") or 0), str(r.get("text") or ""))
        return ("open", 0, 0.0, "not in order book yet")

    def modify(self, order_id: str, inst: dict, side: str, qty: int, price: float, product: str):
        self._need()
        self._orders.wait()
        self.api.modifyOrder({"variety": "NORMAL", "orderid": str(order_id), "ordertype": "LIMIT",
                              "producttype": product, "duration": "DAY", "price": f"{price:.2f}",
                              "quantity": str(int(qty)), "tradingsymbol": inst["tradingsymbol"],
                              "symboltoken": str(inst["token"]), "exchange": inst["exchange"]})

    def cancel(self, order_id: str):
        self._need()
        self._orders.wait()
        self.api.cancelOrder(str(order_id), "NORMAL")


# ======================================================================= paper
class PaperBroker:
    """Simulated fills. Marketable limit orders fill at the opposite side of the quote.

    feed: an object with quotes()/candles() (e.g. a logged-in SmartAPIBroker) for real prices,
    or None to price from `closes` (symbol token -> last close) passed in by the caller.
    """

    name = "paper"

    def __init__(self, state_path: Path, feed=None, closes: dict[str, float] | None = None,
                 half_spread: float = 0.0005):
        self.state_path = Path(state_path)
        self.feed = feed
        self.closes = closes or {}
        self.half_spread = half_spread
        self.fail_tokens: set[str] = set()   # tests: orders on these tokens get rejected
        self.state = {"orders": {}, "holdings": {}, "positions": {}}
        if self.state_path.exists():
            self.state = json.loads(self.state_path.read_text(encoding="utf-8"))

    def login(self):
        if self.feed is not None and getattr(self.feed, "api", None) is None:
            self.feed.login()
        return self

    def _save(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state, indent=1), encoding="utf-8")

    def quotes(self, insts: list[dict]) -> dict[str, Quote]:
        out = {}
        if self.feed is not None:
            try:
                out = self.feed.quotes(insts)
            except Exception:
                out = {}
        for i in insts:
            t = str(i["token"])
            if t in out:
                continue
            px = self.closes.get(t)
            if px:
                out[t] = Quote(ltp=px, bid=px * (1 - self.half_spread), ask=px * (1 + self.half_spread))
        return out

    def candles(self, exchange, token, start, end):
        if self.feed is None:
            return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume"])
        return self.feed.candles(exchange, token, start, end)

    def holdings(self) -> dict[str, int]:
        return dict(self.state["holdings"])

    def positions(self) -> dict[str, int]:
        return dict(self.state["positions"])

    def funds(self) -> float:
        return float("inf")

    def place(self, inst: dict, side: str, qty: int, price: float, product: str) -> str:
        oid = "P" + uuid.uuid4().hex[:10]
        o = {"inst": inst, "side": side, "qty": int(qty), "price": float(price), "product": product,
             "status": "open", "filled": 0, "avg": 0.0, "text": "", "ts": datetime.now().isoformat(timespec="seconds")}
        if str(inst["token"]) in self.fail_tokens:
            o["status"], o["text"] = "rejected", "simulated rejection"
        else:
            self._try_fill(o)
        self.state["orders"][oid] = o
        self._save()
        return oid

    def _try_fill(self, o):
        q = self.quotes([o["inst"]]).get(str(o["inst"]["token"]))
        if q is None:
            return
        if o["side"] == "BUY":
            ask = q.ask or q.ltp
            if o["price"] >= ask:
                self._fill(o, ask)
        else:
            bid = q.bid or q.ltp
            if o["price"] <= bid:
                self._fill(o, bid)

    def _fill(self, o, px):
        o["status"], o["filled"], o["avg"] = "complete", o["qty"], round(px, 2)
        ts = o["inst"]["tradingsymbol"]
        signed = o["qty"] if o["side"] == "BUY" else -o["qty"]
        book = "holdings" if o["product"] == "DELIVERY" else "positions"
        self.state[book][ts] = self.state[book].get(ts, 0) + signed
        if self.state[book][ts] == 0:
            del self.state[book][ts]

    def order_status(self, order_id: str):
        o = self.state["orders"].get(order_id)
        if o is None:
            return ("rejected", 0, 0.0, "unknown order")
        if o["status"] == "open":
            self._try_fill(o)
            self._save()
        return (o["status"], o["filled"], o["avg"], o["text"])

    def modify(self, order_id, inst, side, qty, price, product):
        o = self.state["orders"][order_id]
        o["price"] = float(price)
        self._try_fill(o)
        self._save()

    def cancel(self, order_id):
        o = self.state["orders"].get(order_id)
        if o and o["status"] == "open":
            o["status"] = "cancelled"
            self._save()
