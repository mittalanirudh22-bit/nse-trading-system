"""Angel One instrument master: tokens, trading symbols, lot sizes and tick sizes.

The master is a large JSON file Angel One publishes daily. It is cached once per day
under data/trader/instruments/.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pandas as pd

MASTER_URLS = [
    "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json",
    "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json",
]

# NIFTY 50 index on SmartAPI (used only for historical candles, never traded)
NIFTY_INDEX = {"exchange": "NSE", "token": "99926000", "tradingsymbol": "Nifty 50", "symbol": "NIFTY"}


class InstrumentError(Exception):
    pass


def _tick(raw) -> float:
    try:
        t = float(raw)
    except (TypeError, ValueError):
        return 0.05
    # the master gives tick size in paise (5.0 = Rs 0.05)
    return t / 100.0 if t >= 1 else (t if t > 0 else 0.05)


class Instruments:
    def __init__(self, df: pd.DataFrame):
        df = df.copy()
        for c in ("token", "symbol", "name", "expiry", "instrumenttype", "exch_seg"):
            if c not in df.columns:
                raise InstrumentError(f"instrument master has no '{c}' column")
            df[c] = df[c].astype(str).str.strip()
        df["lotsize"] = pd.to_numeric(df.get("lotsize"), errors="coerce").fillna(1).astype(int)
        df["tick"] = df.get("tick_size", pd.Series(5.0, index=df.index)).map(_tick)
        df["expiry_date"] = pd.to_datetime(df["expiry"], format="%d%b%Y", errors="coerce")
        self.df = df
        self._eq = df[(df["exch_seg"] == "NSE") & df["symbol"].str.endswith("-EQ")].set_index("name")
        self._eq = self._eq[~self._eq.index.duplicated(keep="first")]
        self._fut = df[(df["exch_seg"] == "NFO") & (df["instrumenttype"] == "FUTSTK")]

    # -------------------------------------------------------------- loading
    @classmethod
    def load(cls, cache_dir: Path, offline: bool = False, today: date | None = None) -> "Instruments":
        cache_dir = Path(cache_dir)
        cache_dir.mkdir(parents=True, exist_ok=True)
        today = today or date.today()
        path = cache_dir / f"scripmaster_{today:%Y%m%d}.json"
        if not path.exists():
            older = sorted(cache_dir.glob("scripmaster_*.json"))
            if offline:
                if not older:
                    raise InstrumentError("no cached instrument master (offline mode)")
                path = older[-1]
            else:
                body = None
                import requests
                for url in MASTER_URLS:
                    try:
                        r = requests.get(url, timeout=180)
                        if r.status_code == 200 and r.content and r.content[:1] == b"[":
                            body = r.content
                            break
                    except Exception:
                        continue
                if body is None:
                    if not older:
                        raise InstrumentError("could not download the Angel One instrument master")
                    path = older[-1]  # fall back to the latest cached copy
                else:
                    path.write_bytes(body)
                    for old in older[:-2]:  # keep the cache small
                        old.unlink(missing_ok=True)
        records = json.loads(path.read_text(encoding="utf-8"))
        return cls(pd.DataFrame.from_records(records))

    @classmethod
    def from_records(cls, records: list[dict]) -> "Instruments":
        return cls(pd.DataFrame.from_records(records))

    # -------------------------------------------------------------- lookups
    def equity(self, symbol: str) -> dict:
        if symbol not in self._eq.index:
            raise InstrumentError(f"{symbol}: no NSE equity (-EQ) instrument")
        r = self._eq.loc[symbol]
        return {"exchange": "NSE", "tradingsymbol": r["symbol"], "token": r["token"], "symbol": symbol,
                "tick": float(r["tick"]), "lot": 1, "kind": "EQ", "expiry": None}

    def futures(self, symbol: str) -> list[dict]:
        f = self._fut[self._fut["name"] == symbol].sort_values("expiry_date")
        return [{"exchange": "NFO", "tradingsymbol": r.symbol, "token": r.token, "symbol": symbol,
                 "tick": float(r.tick), "lot": int(r.lotsize), "kind": "FUT",
                 "expiry": r.expiry_date.date().isoformat()} for r in f.itertuples() if pd.notna(r.expiry_date)]

    def future(self, symbol: str, expiry: str | date) -> dict:
        exp = expiry if isinstance(expiry, str) else expiry.isoformat()
        exp = exp[:10]
        for f in self.futures(symbol):
            if f["expiry"] == exp:
                return f
        raise InstrumentError(f"{symbol}: no future expiring {exp}")

    def fno_underlyings(self) -> list[str]:
        names = set(self._fut["name"])
        return sorted(n for n in names if n in self._eq.index)
