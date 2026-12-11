"""Cash-and-carry maths.

For each stock future on a given day:

    gross carry  = (F - S) + dividend received before expiry (after tax)
    costs        = full round trip (see costs.py)
    net carry    = gross - costs                                   (Rs)
    capital      = shares bought + entry charges + cash margin on the short future
    net yield    = net carry / capital * 365 / days                (annualised, simple)
    excess       = net yield - risk-free rate                      (the number to rank on)

The position is locked once both legs are on: at expiry the future settles at the
stock's closing price, so the price moves cancel and you keep F - S. What you don't
know at entry is exactly where both legs close, which only shifts the charges slightly.
"""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from . import costs
from .config import Config


def dividend_per_share(fut: pd.DataFrame, divs: pd.DataFrame, trade_date: pd.Timestamp,
                       spot: pd.Series, threshold: float) -> tuple[pd.Series, pd.Series]:
    """Dividends that a buyer on trade_date receives before each contract expires.

    India settles T+1 and ex-date = record date, so a buy on trade_date qualifies for
    any ex-date strictly after trade_date.
    Returns (ordinary dividends per share counted in carry, flag text).
    """
    amount = pd.Series(0.0, index=fut.index)
    note = pd.Series("", index=fut.index)
    if divs is None or divs.empty:
        return amount, note
    d = divs[divs["ex_date"] > trade_date]
    if d.empty:
        return amount, note
    for idx, row in fut[fut["symbol"].isin(set(d["symbol"]))].iterrows():
        hits = d[(d["symbol"] == row["symbol"]) & (d["ex_date"] <= row["expiry"])]
        total, notes = 0.0, []
        for _, h in hits.iterrows():
            s = spot.loc[idx]
            if s > 0 and h["amount"] / s >= threshold:
                notes.append(f"Rs{h['amount']:g} ex {h['ex_date']:%d-%b} (big: NSE adjusts the future, not counted)")
            else:
                total += h["amount"]
                notes.append(f"Rs{h['amount']:g} ex {h['ex_date']:%d-%b}")
        amount.loc[idx] = total
        note.loc[idx] = "; ".join(notes)
    return amount, note


def compute_carry(cash: pd.DataFrame, fo: pd.DataFrame, trade_date: date, cfg: Config,
                  ban: set[str] | None = None, divs: pd.DataFrame | None = None,
                  apply_filters: bool = True) -> pd.DataFrame:
    """One row per stock future with the full carry calculation."""
    m, cap, ch, br = cfg.market, cfg.capital, cfg.charges, cfg.broker
    t = pd.Timestamp(trade_date)
    df = fo.merge(cash[["symbol", "spot", "cash_turnover_cr"]], on="symbol", how="left")
    # fall back to the underlying price printed in the F&O file if the stock is missing
    df["spot"] = df["spot"].fillna(df["underlying"])
    df = df.dropna(subset=["spot"])
    df = df[df["spot"] > 0].copy()

    df["trade_date"] = t
    df["days"] = (df["expiry"] - t).dt.days
    df = df[df["days"] > 0].copy()

    lots = max(int(m.lots_per_trade), 1)
    qty = df["lot"] * lots
    S, F = df["spot"], df["fut"]

    div_ps, div_note = dividend_per_share(df, divs, t, S, cfg.dividends.adjustment_threshold)
    df["dividend_ps"] = div_ps
    df["dividend_note"] = div_note
    div_after_tax = div_ps * (1 - cfg.dividends.tax_rate)

    c = costs.round_trip(S.to_numpy() * qty.to_numpy(), F.to_numpy() * qty.to_numpy(),
                         F.to_numpy() * qty.to_numpy(), ch, br, cfg.exit.mode)

    df["qty"] = qty
    df["basis"] = F - S
    df["basis_pct"] = (F - S) / S
    df["implied_repo"] = df["basis_pct"] * 365 / df["days"]  # gross, before costs and dividends
    df["costs"] = c["total"]
    df["costs_pct"] = c["total"] / (S * qty)
    df["cost_stt"] = c["by_stt"]
    df["gross_pnl"] = (F - S) * qty + div_after_tax * qty
    df["net_pnl"] = df["gross_pnl"] - df["costs"]
    margin_cash = F * qty * cap.futures_margin_pct * cap.cash_margin_fraction
    df["capital"] = S * qty + c["entry_total"] + margin_cash
    df["net_return"] = df["net_pnl"] / df["capital"]
    df["net_yield"] = df["net_return"] * 365 / df["days"]
    df["excess_yield"] = df["net_yield"] - m.risk_free_rate
    df["rf_pnl"] = df["capital"] * m.risk_free_rate * df["days"] / 365
    df["excess_pnl"] = df["net_pnl"] - df["rf_pnl"]
    # futures premium (as % of spot) needed just to match the risk-free rate after costs
    df["breakeven_basis_pct"] = (df["costs"] + df["rf_pnl"] - div_after_tax * qty) / (S * qty)

    df["in_ban"] = df["symbol"].isin(ban or set())
    reasons = pd.Series("", index=df.index)

    def flag(mask, text):
        nonlocal reasons
        reasons = reasons.where(~mask, reasons + "; " + text)

    flag(df["days"] < m.min_days_to_expiry, "too close to expiry")
    flag(df["days"] > m.max_days_to_expiry, "too far out")
    flag(~df["fut_traded"], "future not traded today")
    flag(df["oi_lots"].fillna(0) < m.min_oi_lots, "low OI")
    flag(df["fut_turnover_cr"].fillna(0) < m.min_futures_turnover_cr, "thin futures")
    flag(df["cash_turnover_cr"].fillna(0) < m.min_cash_turnover_cr, "thin cash")
    if m.exclude_ban_list:
        flag(df["in_ban"], "in F&O ban")
    df["excluded"] = reasons.str.lstrip("; ")
    df["eligible"] = df["excluded"] == ""

    # near / next / far month label
    order = df.groupby("symbol")["expiry"].rank(method="dense").astype(int)
    df["series"] = order.map({1: "near", 2: "next", 3: "far"}).fillna("far")

    df = df.sort_values("excess_yield", ascending=False).reset_index(drop=True)
    if apply_filters:
        df = df[df["eligible"]].reset_index(drop=True)
    return df


def compute_roll(allrows: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    """Carry from ROLLING an existing position: keep the shares, buy back the near
    future and sell the next one.

    This is how carry is usually run for months at a stretch: the 0.1% delivery STT on
    buying and selling shares is paid once, and each month only costs the two futures
    legs. The roll earns the calendar spread (next - near) for the days between the two
    expiries. Capital stays the same: the shares plus cash margin on one short future.
    """
    m, cap, ch, br = cfg.market, cfg.capital, cfg.charges, cfg.broker
    liquid = allrows[
        allrows["fut_traded"]
        & (allrows["oi_lots"].fillna(0) >= m.min_oi_lots)
        & (allrows["fut_turnover_cr"].fillna(0) >= m.min_futures_turnover_cr)
    ]
    near = allrows[allrows["series"] == "near"].set_index("symbol")
    nxt = liquid[liquid["series"] == "next"].set_index("symbol")
    common = near.index.intersection(nxt.index)
    if common.empty:
        return pd.DataFrame()
    a, b = near.loc[common], nxt.loc[common]
    # you hold shares for the near-month lot; if NSE has changed the lot size for the next
    # month the roll can't be matched exactly, so price it on the quantity you hold and flag it
    qty = a["qty"]
    buy_back = costs.fut_buy(a["fut"].to_numpy() * qty.to_numpy(), ch, br)["total"]
    sell_next = costs.fut_sell(b["fut"].to_numpy() * qty.to_numpy(), ch, br)["total"]
    roll_days = (b["expiry"] - a["expiry"]).dt.days
    out = pd.DataFrame({
        "symbol": common,
        "near_expiry": a["expiry"].to_numpy(), "next_expiry": b["expiry"].to_numpy(),
        "days_to_near": a["days"].to_numpy(), "roll_days": roll_days.to_numpy(),
        "spot": b["spot"].to_numpy(), "near_fut": a["fut"].to_numpy(), "next_fut": b["fut"].to_numpy(),
        "qty": qty.to_numpy(),
    })
    out["spread"] = out["next_fut"] - out["near_fut"]
    out["spread_pct"] = out["spread"] / out["near_fut"]
    out["roll_costs"] = buy_back + sell_next
    # dividends with ex-dates after the near expiry and on/before the next expiry
    div_next = (b["dividend_ps"].to_numpy() - a["dividend_ps"].to_numpy()).clip(min=0)
    out["dividend_ps"] = div_next
    out["net_roll_pnl"] = (out["spread"] + div_next * (1 - cfg.dividends.tax_rate)) * out["qty"] - out["roll_costs"]
    out["capital"] = (out["spot"] + out["next_fut"] * cap.futures_margin_pct * cap.cash_margin_fraction) * out["qty"]
    out["roll_yield"] = out["net_roll_pnl"] / out["capital"] * 365 / out["roll_days"]
    out["excess_yield"] = out["roll_yield"] - m.risk_free_rate
    out["in_ban"] = np.where(b["in_ban"].to_numpy(), "BAN", "")
    lot_change = (a["lot"].to_numpy() != b["lot"].to_numpy())
    out["note"] = np.where(lot_change, "lot " + a["lot"].astype(int).astype(str).to_numpy() + " -> "
                           + b["lot"].astype(int).astype(str).to_numpy() + " next month", "")
    return out.sort_values("roll_yield", ascending=False).reset_index(drop=True)


def curve_check(allrows: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    """Check whether the cash closing price lines up with the futures curve.

    The calendar spread (next - near) uses two futures prices measured the same way,
    so it's a clean read of the market's carry rate. If carry runs at roughly the same
    daily rate in both months, the near future's premium over spot should be about
    spread * days_near / days_between_expiries. A large positive gap means the cash close
    is low relative to futures. Since Aug 2026 F&O stocks' cash close comes from the
    closing auction, so this is a timing artefact rather than a premium you can trade.
    The fix is a curve-implied spot: the spot price that would put the near premium on
    the curve. Stocks with a dividend before the next expiry are skipped (the dividend
    bends the curve).
    """
    m = cfg.market
    liquid = allrows[allrows["fut_traded"] & (allrows["oi_lots"].fillna(0) >= m.min_oi_lots)]
    near = liquid[liquid["series"] == "near"].set_index("symbol")
    nxt = liquid[liquid["series"] == "next"].set_index("symbol")
    common = near.index.intersection(nxt.index)
    if common.empty:
        return pd.DataFrame(columns=["symbol", "curve_gap", "curve_spot"])
    a, b = near.loc[common], nxt.loc[common]
    roll_days = (b["expiry"] - a["expiry"]).dt.days.replace(0, np.nan)
    spread = b["fut"] / a["fut"] - 1
    implied_near = spread * a["days"] / roll_days
    out = pd.DataFrame({
        "symbol": common,
        "near_premium": a["basis_pct"].to_numpy(),
        "curve_implied_premium": implied_near.to_numpy(),
        "spot": a["spot"].to_numpy(),
        "underlying": a["underlying"].to_numpy(),
        "has_dividend": (b["dividend_ps"] > 0).to_numpy(),
    })
    out["curve_gap"] = out["near_premium"] - out["curve_implied_premium"]
    out["curve_spot"] = a["fut"].to_numpy() / (1 + out["curve_implied_premium"])
    out.loc[out["has_dividend"], ["curve_gap", "curve_spot"]] = np.nan
    out["spot_vs_underlying"] = out["underlying"] / out["spot"] - 1
    return out.reset_index(drop=True)


def positions_report(allrows: pd.DataFrame, roll: pd.DataFrame, positions: pd.DataFrame,
                     cfg: Config) -> pd.DataFrame:
    """One row per stock you hold hedged: is the hedge intact, what is it earning, and
    should you roll it this month."""
    extra = cfg.positions.target_extra_pct if cfg.positions else 0.20
    roll_by = roll.set_index("symbol") if roll is not None and not roll.empty else pd.DataFrame()
    rows = []
    for pos in positions.itertuples():
        sym, shares, short = pos.symbol, int(pos.shares), int(pos.short_lots)
        mine = allrows[allrows["symbol"] == sym]
        near = mine[mine["series"] == "near"]
        nxt = mine[mine["series"] == "next"]
        if near.empty:
            rows.append({"symbol": sym, "shares": shares, "short_lots": short,
                         "verdict": "No futures data for this symbol today: check the spelling (PB Fintech is POLICYBZR)"})
            continue
        n = near.iloc[0]
        x = nxt.iloc[0] if not nxt.empty else None
        lot_now = int(n["lot"])
        lot_next = int(x["lot"]) if x is not None else lot_now
        hedge_lots = max(short, 1)
        premium = n["basis_pct"] - (n["curve_gap"] if "curve_gap" in n and pd.notna(n.get("curve_gap")) else 0.0)
        per_day_one_lot = premium * n["spot"] * lot_now / n["days"]
        flip = (costs.fut_sell(n["fut"] * lot_now, cfg.charges, cfg.broker)["total"]
                + costs.fut_buy(n["fut"] * lot_now, cfg.charges, cfg.broker)["total"])
        target_next = int(np.ceil(lot_next * (1 + extra))) * hedge_lots
        r = roll_by.loc[sym] if sym in roll_by.index else None
        row = {
            "symbol": sym, "shares": shares, "short_lots": short,
            "near_expiry": n["expiry"], "days_to_expiry": int(n["days"]),
            "lot_now": lot_now, "lot_next": lot_next,
            "spare_shares_now": shares - short * lot_now,
            "short_after_roll": shares - hedge_lots * lot_next,
            "buy_to_cover_next": max(0, hedge_lots * lot_next - shares),
            "buy_to_target_next": max(0, target_next - shares),
            "carry_per_day": per_day_one_lot * short,
            "carry_per_day_if_short": per_day_one_lot,
            "flip_cost": flip,
            "flip_cost_days": flip / per_day_one_lot if per_day_one_lot > 0 else np.nan,
            "roll_yield": r["roll_yield"] if r is not None else np.nan,
            "roll_excess": r["excess_yield"] if r is not None else np.nan,
            "in_ban": bool(n["in_ban"]),
        }
        notes = []
        if row["spare_shares_now"] < 0:
            notes.append(f"UNHEDGED: short {-row['spare_shares_now']} more shares than you hold")
        if row["days_to_expiry"] <= 5:
            notes.append(f"Expiry in {row['days_to_expiry']} days: roll BEFORE expiry day or your shares get "
                         "delivered against the short")
        if row["buy_to_cover_next"] > 0:
            notes.append(f"Next month's lot is {lot_next}: buy at least {row['buy_to_cover_next']} shares "
                         f"({row['buy_to_target_next']} for lot +{extra:.0%}) before rolling")
        if row["in_ban"]:
            notes.append("In F&O ban: you can't open a new short until it's out")
        re = row["roll_excess"]
        if pd.isna(re):
            notes.append("Roll: next month too thin to judge")
        elif re > 0.01:
            notes.append(f"Roll: worth it ({row['roll_yield']:.1%} a year, {re:+.1%} vs T-bill)")
        elif re > 0:
            notes.append(f"Roll: marginal ({row['roll_yield']:.1%} a year, {re:+.1%} vs T-bill)")
        else:
            notes.append(f"Roll: below T-bill ({row['roll_yield']:.1%} a year): consider not rolling")
        if short == 0:
            notes.append(f"Short is booked: you're missing ~Rs{per_day_one_lot:,.0f}/day of carry")
        row["verdict"] = " | ".join(notes)
        rows.append(row)
    return pd.DataFrame(rows)


def what_if(symbol: str, spot: float, fut: float, lot: int, days: int, cfg: Config,
            dividend_ps: float = 0.0) -> dict:
    """Quick calculator for live quotes: use your actual buy (ask) and sell (bid) prices."""
    lots = max(int(cfg.market.lots_per_trade), 1)
    qty = lot * lots
    c = costs.round_trip(spot * qty, fut * qty, fut * qty, cfg.charges, cfg.broker, cfg.exit.mode)
    div_after_tax = dividend_ps * (1 - cfg.dividends.tax_rate)
    gross = (fut - spot) * qty + div_after_tax * qty
    net = gross - c["total"]
    margin_cash = fut * qty * cfg.capital.futures_margin_pct * cfg.capital.cash_margin_fraction
    capital = spot * qty + c["entry_total"] + margin_cash
    rf = cfg.market.risk_free_rate
    rf_pnl = capital * rf * days / 365
    return {
        "symbol": symbol, "qty": qty, "days": days, "spot": spot, "fut": fut,
        "basis": fut - spot, "basis_pct": (fut - spot) / spot,
        "implied_repo": (fut - spot) / spot * 365 / days,
        "gross_pnl": gross, "costs": c["total"], "net_pnl": net, "capital": capital,
        "net_yield": net / capital * 365 / days, "excess_yield": net / capital * 365 / days - rf,
        "excess_pnl": net - rf_pnl,
        "breakeven_fut": spot + (c["total"] + rf_pnl - div_after_tax * qty) / qty,
        "cost_breakdown": {k: float(v) for k, v in c.items() if k.startswith("by_")},
    }


# ------------------------------------------------------------------ history study
BUCKETS = [0, 5, 10, 15, 20, 30, 45, 70, 10_000]
BUCKET_LABELS = ["1-5", "6-10", "11-15", "16-20", "21-30", "31-45", "46-70", "70+"]


def add_unwind_metric(hist: pd.DataFrame) -> pd.DataFrame:
    """For each entry day, the deepest futures discount seen later in the same contract.

    If the basis turns negative before expiry you can close both legs early and earn
    (entry basis - exit basis) instead of just the entry basis. This measures, in
    hindsight, how much extra that would have paid, as % of the entry spot.
    """
    hist = hist.sort_values(["symbol", "expiry", "trade_date"]).copy()

    def later_min(s: pd.Series) -> pd.Series:
        return s.iloc[::-1].cummin().iloc[::-1].shift(-1)

    hist["later_min_basis"] = hist.groupby(["symbol", "expiry"])["basis"].transform(later_min)
    hist["early_exit_extra_pct"] = (-hist["later_min_basis"]).clip(lower=0) / hist["spot"]
    hist["early_exit_extra_pct"] = hist["early_exit_extra_pct"].fillna(0.0)
    return hist


def summarise_history(hist: pd.DataFrame, rf: float) -> dict[str, pd.DataFrame]:
    h = hist.copy()
    h["dte_bucket"] = pd.cut(h["days"], BUCKETS, labels=BUCKET_LABELS, right=True)
    h["beats_rf"] = h["excess_yield"] > 0

    by_dte = (h.groupby("dte_bucket", observed=True)
               .agg(rows=("symbol", "size"),
                    median_implied_repo=("implied_repo", "median"),
                    median_net_yield=("net_yield", "median"),
                    p75_net_yield=("net_yield", lambda x: x.quantile(0.75)),
                    share_beating_rf=("beats_rf", "mean"))
               .reset_index())

    near = h[h["series"] == "near"]
    by_symbol = (near.groupby("symbol")
                 .agg(days_seen=("trade_date", "nunique"),
                      median_net_yield=("net_yield", "median"),
                      best_net_yield=("net_yield", "max"),
                      share_beating_rf=("beats_rf", "mean"),
                      days_futures_at_discount=("basis", lambda x: int((x < 0).sum())),
                      median_early_exit_extra_pct=("early_exit_extra_pct", "median"))
                 .sort_values("median_net_yield", ascending=False)
                 .reset_index())

    daily = (h.groupby("trade_date")
              .agg(stocks=("symbol", "nunique"),
                   beating_rf=("beats_rf", "sum"),
                   median_net_yield=("net_yield", "median"),
                   best_net_yield=("net_yield", "max"))
              .reset_index())
    top = h.loc[h.groupby("trade_date")["excess_yield"].idxmax(), ["trade_date", "symbol", "expiry"]]
    top = top.rename(columns={"symbol": "best_symbol", "expiry": "best_expiry"})
    daily = daily.merge(top, on="trade_date", how="left")
    return {"by_days_to_expiry": by_dte, "by_symbol": by_symbol, "daily": daily}
