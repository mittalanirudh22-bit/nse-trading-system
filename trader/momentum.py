"""Monthly momentum on F&O stocks, with a NIFTY 100-day trend filter.

Score = average of (6-month return / 6-month volatility) and (12-month return / 12-month
volatility), so steady risers rank above wild ones. Hold the top 20 at equal rupee size;
keep a holding while it stays in the top 40. Rebalance once a month. Whenever NIFTY closes
below its 100-day average, sell everything and sit in cash until it closes back above.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from .settings import Momentum


def score_table(closes: pd.DataFrame, values: pd.DataFrame, cfg: Momentum) -> pd.DataFrame:
    rows = []
    for sym in closes.columns:
        s = closes[sym].dropna()
        reason = ""
        if len(s) < cfg.min_history_days:
            reason = f"only {len(s)} days of history"
        price = float(s.iloc[-1]) if len(s) else float("nan")
        turn = values[sym].dropna().tail(20).mean() if sym in values else float("nan")
        if not reason and price < cfg.min_price:
            reason = f"price below Rs {cfg.min_price:g}"
        if not reason and not (turn >= cfg.min_turnover_cr):
            reason = f"traded value Rs {turn:.0f} cr/day, below Rs {cfg.min_turnover_cr:g} cr"
        parts, info = [], {}
        if not reason:
            r = s.pct_change().dropna()
            for lb in cfg.lookbacks:
                ret = s.iloc[-1] / s.iloc[-lb - 1] - 1
                vol = r.tail(lb).std() * math.sqrt(252)
                info[f"ret_{lb}"], info[f"vol_{lb}"] = ret, vol
                parts.append(ret / vol if vol > 0 else np.nan)
        score = float(np.mean(parts)) if parts and not any(pd.isna(parts)) else float("nan")
        rows.append({"symbol": sym, "price": price, "turnover_cr": turn, "score": score,
                     "eligible": reason == "" and not math.isnan(score), "reason": reason, **info})
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = df.sort_values("score", ascending=False, na_position="last").reset_index(drop=True)
    df["rank"] = np.where(df["eligible"], df["eligible"].cumsum(), np.nan)
    return df


@dataclass
class TrendState:
    on: bool
    close: float
    average: float
    date: str


def trend_state(nifty: pd.Series, cfg: Momentum, previous_on: bool | None) -> TrendState:
    s = nifty.dropna()
    if len(s) < cfg.trend_ma_days:
        raise ValueError(f"need {cfg.trend_ma_days} days of NIFTY history, have {len(s)}")
    avg = float(s.tail(cfg.trend_ma_days).mean())
    close = float(s.iloc[-1])
    band = cfg.filter_band
    if previous_on is None or band <= 0:
        on = close > avg
    elif previous_on:
        on = close > avg * (1 - band)
    else:
        on = close > avg * (1 + band)
    last = s.index[-1]
    return TrendState(on=on, close=close, average=avg,
                      date=last.strftime("%Y-%m-%d") if hasattr(last, "strftime") else str(last))


def plan(scores: pd.DataFrame, held: dict[str, int], sleeve_value: float, cfg: Momentum,
         trend_on: bool, rebalance: bool) -> dict:
    """Return {'sell': {sym: qty}, 'buy': {sym: qty}, 'keep': [...], 'why': text}."""
    held = {k: v for k, v in held.items() if v > 0}
    if not trend_on:
        return {"sell": dict(held), "buy": {}, "keep": [],
                "why": "NIFTY is below its trend average: move the momentum sleeve to cash"}
    if not rebalance and held:
        return {"sell": {}, "buy": {}, "keep": sorted(held), "why": "no rebalance due"}
    rank = scores.set_index("symbol")["rank"] if not scores.empty else pd.Series(dtype=float)
    keep = [s for s in held if s in rank.index and pd.notna(rank[s]) and rank[s] <= cfg.keep_rank]
    sell = {s: q for s, q in held.items() if s not in keep}
    slots = max(cfg.holdings - len(keep), 0)
    pick = [r.symbol for r in scores.itertuples() if r.eligible and r.symbol not in keep][:slots]
    per = sleeve_value / cfg.holdings
    px = scores.set_index("symbol")["price"]
    buy = {s: int(per // px[s]) for s in pick if px[s] > 0 and int(per // px[s]) > 0}
    why = ("monthly rebalance" if held else "starting the momentum sleeve") + \
          f": keep {len(keep)}, sell {len(sell)}, buy {len(buy)}"
    return {"sell": sell, "buy": buy, "keep": sorted(keep), "why": why}
