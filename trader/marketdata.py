"""Daily price history with a local cache, split/bonus adjustment, and a NIFTY 50 series.

History comes from SmartAPI candles (read-only, also in paper mode if credentials are set).
NIFTY falls back to Yahoo Finance's public chart API if SmartAPI can't serve the index.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

# one-day price ratios that mean a split or bonus, not a real move
# (F&O stocks trade inside price bands, so a genuine -50% day doesn't happen)
_SPLIT_RATIOS = [1 / 2, 1 / 3, 1 / 4, 1 / 5, 1 / 10, 2 / 3, 3 / 4, 4 / 5, 5 / 6, 2 / 5]


def adjust_splits(df: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """Back-adjust prices before splits/bonuses so returns are continuous."""
    if df.empty or len(df) < 2:
        return df, []
    df = df.sort_values("date").reset_index(drop=True).copy()
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce").astype(float)
    c = df["close"].to_numpy(dtype=float)
    notes = []
    for i in range(1, len(df)):
        if c[i - 1] <= 0:
            continue
        r = c[i] / c[i - 1]
        if 0.7 <= r <= 1.4:
            continue
        hit = next((k for k in _SPLIT_RATIOS if abs(r / k - 1) < 0.06), None)
        if hit is None:
            continue
        for col in ("open", "high", "low", "close"):
            df.loc[: i - 1, col] = df.loc[: i - 1, col] * hit
        df.loc[: i - 1, "volume"] = df.loc[: i - 1, "volume"] / hit
        c = df["close"].to_numpy(dtype=float)
        notes.append(f"{df.loc[i, 'date']:%d-%b-%Y}: adjusted for a split/bonus (x{hit:.3f})")
    return df, notes


class History:
    def __init__(self, cache_dir: Path, feed=None, offline: bool = False):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.feed = feed
        self.offline = offline
        self.notes: list[str] = []

    def _path(self, inst: dict) -> Path:
        return self.cache_dir / f"{inst['exchange']}_{inst['token']}.csv"

    def daily(self, inst: dict, days: int = 420, today: date | None = None) -> pd.DataFrame:
        today = today or date.today()
        path = self._path(inst)
        cached = pd.read_csv(path, parse_dates=["date"]) if path.exists() else pd.DataFrame()
        start = datetime.combine(today - timedelta(days=int(days * 1.5) + 10), datetime.min.time())
        if not cached.empty:
            start = max(start, cached["date"].max().to_pydatetime() + timedelta(days=1))
        need = (cached.empty or cached["date"].max().date() < today) and not self.offline and self.feed is not None
        if need and start.date() <= today:
            try:
                new = self.feed.candles(inst["exchange"], inst["token"], start,
                                        datetime.combine(today, datetime.min.time()))
            except Exception:
                new = pd.DataFrame()
            if not new.empty:
                cached = pd.concat([cached, new], ignore_index=True) if not cached.empty else new
                cached = cached.drop_duplicates("date", keep="last").sort_values("date")
                cached.to_csv(path, index=False)
        if cached.empty:
            return cached
        cutoff = pd.Timestamp(today - timedelta(days=int(days * 1.5) + 10))
        return cached[cached["date"] >= cutoff].reset_index(drop=True)

    def matrix(self, insts: list[dict], days: int = 420, today: date | None = None):
        """(closes, daily traded value in Rs crore), indexed by date, one column per symbol."""
        closes, values = {}, {}
        for inst in insts:
            df = self.daily(inst, days, today)
            if df.empty:
                continue
            df, notes = adjust_splits(df)
            self.notes += [f"{inst['symbol']} {n}" for n in notes]
            s = df.set_index("date")
            closes[inst["symbol"]] = s["close"].astype(float)
            values[inst["symbol"]] = (s["close"] * s["volume"]).astype(float) / 1e7
        return pd.DataFrame(closes).sort_index(), pd.DataFrame(values).sort_index()


def yahoo_nifty(days: int = 420) -> pd.Series:
    """NIFTY 50 daily closes from Yahoo Finance (fallback when SmartAPI history isn't available)."""
    import requests
    end = int(datetime.now().timestamp())
    start = end - int(days * 1.6) * 86400
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/%5ENSEI?interval=1d"
           f"&period1={start}&period2={end}")
    r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    ts = pd.to_datetime(np.array(res["timestamp"]) + 19800, unit="s").normalize()
    close = res["indicators"]["quote"][0]["close"]
    s = pd.Series(close, index=ts, dtype=float).dropna()
    return s[~s.index.duplicated(keep="last")]
