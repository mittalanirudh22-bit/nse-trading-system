"""Valuation of each sleeve and the projection bands it is compared against."""
from __future__ import annotations

import json
from datetime import date

import numpy as np

# Projection for a 40 / 40 / 12 / 8 split (carry / momentum / buffer / intraday):
# 20,000 simulated paths replaying NIFTY Oct 2007 - Nov 2026 in 12-month blocks,
# carry 8% +/- 1.5%, momentum = 1.2 x NIFTY + 3.5% a year with the 100-day filter,
# buffer 6%, intraday 0%. Value at the end of each year as a multiple of the starting
# value, before tax.
PROJ_YEARS = list(range(11))
PROJ_P10 = [1.000, 1.016, 1.076, 1.144, 1.224, 1.312, 1.408, 1.520, 1.640, 1.772, 1.916]
PROJ_P50 = [1.000, 1.080, 1.180, 1.296, 1.424, 1.572, 1.732, 1.916, 2.112, 2.332, 2.576]
PROJ_P90 = [1.000, 1.232, 1.420, 1.620, 1.852, 2.116, 2.428, 2.784, 3.180, 3.640, 4.156]


def projection_at(start: date, on: date, start_value: float) -> dict:
    """Projection band values on a given date, scaled to the actual starting value."""
    yrs = max((on - start).days, 0) / 365.25

    def interp(series):
        logv = np.log(np.array(series))
        return float(np.exp(np.interp(yrs, PROJ_YEARS, logv))) * start_value

    return {"p10": interp(PROJ_P10), "p50": interp(PROJ_P50), "p90": interp(PROJ_P90)}


def projection_curve(start: date, start_value: float, months: int = 24) -> list[dict]:
    out = []
    for m in range(months + 1):
        y, mo = start.year + (start.month - 1 + m) // 12, (start.month - 1 + m) % 12 + 1
        d = date(y, mo, min(start.day, 28))
        out.append({"date": d.isoformat(), **projection_at(start, d, start_value)})
    return out


def value_sleeves(ledger, prices: dict[str, float]) -> dict:
    """prices: token -> last price. Missing prices fall back to the entry price."""
    out = {}
    detail = {"carry": [], "momentum": []}
    for sleeve in ("carry", "momentum"):
        total = ledger.cash(sleeve)
        for p in ledger.positions(sleeve):
            px = prices.get(str(p["token"])) or p["avg_price"]
            if p["kind"] == "EQ":
                mv = p["qty"] * px
                pnl = (px - p["avg_price"]) * p["qty"]
                total += mv
            else:
                mv = 0.0
                pnl = (px - p["avg_price"]) * p["qty"]   # qty < 0 for a short
                total += pnl
            detail[sleeve].append({**p, "last": px, "market_value": mv, "unrealised": pnl})
        out[sleeve] = total
    out["buffer"] = ledger.manual_value("buffer")
    out["intraday"] = ledger.manual_value("intraday")
    out["total"] = sum(out[k] for k in ("carry", "momentum", "buffer", "intraday"))
    return {"values": out, "detail": detail}


def start_info(ledger) -> tuple[date, float, dict]:
    sv = json.loads(ledger.get_state("start_value", "{}") or "{}")
    start = date.fromisoformat(ledger.get_state("start_date"))
    return start, float(sum(sv.values())), sv
