"""The system's own book: what it owns per sleeve, cash per sleeve, every fill, daily values.

The system only ever sells or buys back what this ledger says it owns, so holdings you
had before (or buy by hand) are never touched.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
  sleeve TEXT, kind TEXT, symbol TEXT, tradingsymbol TEXT, token TEXT, exchange TEXT,
  expiry TEXT, lot INTEGER, tick REAL, qty INTEGER, avg_price REAL, opened TEXT,
  PRIMARY KEY (sleeve, tradingsymbol));
CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, mode TEXT, sleeve TEXT, symbol TEXT,
  tradingsymbol TEXT, side TEXT, qty INTEGER, price REAL, charges REAL, order_id TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS cash (sleeve TEXT PRIMARY KEY, balance REAL);
CREATE TABLE IF NOT EXISTS manual_values (sleeve TEXT PRIMARY KEY, value REAL, updated TEXT);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS snapshots (date TEXT, sleeve TEXT, value REAL, PRIMARY KEY (date, sleeve));
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, level TEXT, text TEXT);
"""


class Ledger:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.commit()

    # -------------------------------------------------------------- setup
    def initialised(self) -> bool:
        return self.get_state("initialised") == "yes"

    def initialise(self, sleeves: dict[str, float], start_date: str):
        for name in ("carry", "momentum"):
            self.db.execute("INSERT OR REPLACE INTO cash VALUES (?, ?)", (name, float(sleeves[name])))
        for name in ("buffer", "intraday"):
            self.db.execute("INSERT OR REPLACE INTO manual_values VALUES (?, ?, ?)",
                            (name, float(sleeves[name]), start_date))
        self.set_state("initialised", "yes")
        self.set_state("start_date", start_date)
        self.set_state("start_value", json.dumps(sleeves))
        self.db.commit()

    # -------------------------------------------------------------- state
    def get_state(self, key: str, default=None):
        r = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def set_state(self, key: str, value):
        self.db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, str(value)))
        self.db.commit()

    def event(self, level: str, text: str):
        self.db.execute("INSERT INTO events (ts, level, text) VALUES (?, ?, ?)",
                        (datetime.now().isoformat(timespec="seconds"), level, text))
        self.db.commit()

    def recent_events(self, n: int = 30) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (n,))]

    # -------------------------------------------------------------- cash and values
    def cash(self, sleeve: str) -> float:
        r = self.db.execute("SELECT balance FROM cash WHERE sleeve=?", (sleeve,)).fetchone()
        return float(r["balance"]) if r else 0.0

    def manual_value(self, sleeve: str) -> float:
        r = self.db.execute("SELECT value FROM manual_values WHERE sleeve=?", (sleeve,)).fetchone()
        return float(r["value"]) if r else 0.0

    def set_manual_value(self, sleeve: str, value: float):
        self.db.execute("INSERT OR REPLACE INTO manual_values VALUES (?, ?, ?)",
                        (sleeve, float(value), datetime.now().isoformat(timespec="seconds")))
        self.db.commit()

    # -------------------------------------------------------------- positions
    def positions(self, sleeve: str | None = None) -> list[dict]:
        q = "SELECT * FROM positions" + (" WHERE sleeve=?" if sleeve else "") + " ORDER BY sleeve, symbol, expiry"
        return [dict(r) for r in self.db.execute(q, (sleeve,) if sleeve else ())]

    def owned_qty(self, sleeve: str, tradingsymbol: str) -> int:
        r = self.db.execute("SELECT qty FROM positions WHERE sleeve=? AND tradingsymbol=?",
                            (sleeve, tradingsymbol)).fetchone()
        return int(r["qty"]) if r else 0

    def record_fill(self, mode: str, sleeve: str, inst: dict, side: str, qty: int, price: float,
                    charges: float, order_id: str, note: str = ""):
        """Apply a fill to positions and sleeve cash.

        Shares: cash moves by the full value. Futures: only realised P&L moves cash
        (the margin is not spent), so a short future is stored with negative qty.
        """
        signed = qty if side == "BUY" else -qty
        cur = self.db.execute("SELECT * FROM positions WHERE sleeve=? AND tradingsymbol=?",
                              (sleeve, inst["tradingsymbol"])).fetchone()
        old_q = int(cur["qty"]) if cur else 0
        old_px = float(cur["avg_price"]) if cur else 0.0
        new_q = old_q + signed
        cash_delta = -charges
        if inst["kind"] == "EQ":
            cash_delta += -signed * price
        else:
            closing = old_q != 0 and (old_q > 0) != (signed > 0)
            if closing:
                closed = min(abs(signed), abs(old_q))
                direction = 1 if old_q > 0 else -1
                cash_delta += direction * (price - old_px) * closed
        if new_q == 0:
            self.db.execute("DELETE FROM positions WHERE sleeve=? AND tradingsymbol=?", (sleeve, inst["tradingsymbol"]))
        else:
            if old_q == 0 or (old_q > 0) != (new_q > 0):
                avg = price
            elif (old_q > 0) == (signed > 0):
                avg = (old_px * abs(old_q) + price * abs(signed)) / abs(new_q)
            else:
                avg = old_px  # partial close keeps the entry price
            self.db.execute("""INSERT OR REPLACE INTO positions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (sleeve, inst["kind"], inst["symbol"], inst["tradingsymbol"], str(inst["token"]),
                             inst["exchange"], inst.get("expiry"), int(inst.get("lot") or 1),
                             float(inst.get("tick") or 0.05), new_q, avg,
                             cur["opened"] if cur else datetime.now().isoformat(timespec="seconds")))
        self.db.execute("UPDATE cash SET balance = balance + ? WHERE sleeve=?", (cash_delta, sleeve))
        self.db.execute("""INSERT INTO trades (ts, mode, sleeve, symbol, tradingsymbol, side, qty, price, charges,
                           order_id, note) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (datetime.now().isoformat(timespec="seconds"), mode, sleeve, inst["symbol"],
                         inst["tradingsymbol"], side, int(qty), float(price), float(charges), order_id, note))
        self.db.commit()

    def trades(self, n: int = 50) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (n,))]

    # -------------------------------------------------------------- snapshots
    def snapshot(self, date: str, values: dict[str, float]):
        for k, v in values.items():
            self.db.execute("INSERT OR REPLACE INTO snapshots VALUES (?, ?, ?)", (date, k, float(v)))
        self.db.commit()

    def snapshots(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM snapshots ORDER BY date")]
