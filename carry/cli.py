"""Command line entry point:  python -m carry <command> ...

  screen   rank today's (or a given day's) cash-and-carry trades
  history  run the screen over a date range and study how carry behaves
  quote    plug in live prices for one stock and see the net carry
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from . import engine, report
from .config import load_config
from .nse import (NSEClient, NSEUnavailable, empty_dividends, load_manual_dividends,
                  load_positions, merge_dividends, parse_date)

pd.set_option("display.width", 200)
pd.set_option("display.max_columns", 30)


def _client(args, cfg) -> NSEClient:
    return NSEClient(cfg.base_dir / "data" / "raw", offline=args.offline)


def _dividends(client: NSEClient, cfg, start: date, end: date) -> pd.DataFrame:
    auto = client.dividends(start, end) if cfg.dividends.auto_fetch else empty_dividends()
    if cfg.dividends.auto_fetch and (end - start).days > 30 and len(auto) < 15:
        print(f"  ! NSE's corporate-actions feed returned only {len(auto)} dividends for {start} to {end}; "
              "it looks incomplete. Add known ex-dates for your stocks to dividends.csv.")
    manual = load_manual_dividends(cfg.base_dir / cfg.dividends.manual_file)
    return merge_dividends(auto, manual)


def _symbols(arg: str | None) -> set[str] | None:
    return {s.strip().upper() for s in arg.split(",") if s.strip()} if arg else None


def _curve_adjust(allrows, cash, fo, d, cfg, ban, divs):
    """Add curve-implied yields and return (rows, warning text or "")."""
    curve = engine.curve_check(allrows, cfg)
    if curve.empty or curve["curve_gap"].notna().sum() < 5:
        return allrows, ""
    adj = curve.dropna(subset=["curve_spot"]).set_index("symbol")["curve_spot"]
    cash_adj = cash.copy()
    cash_adj["spot"] = cash_adj["symbol"].map(adj).fillna(cash_adj["spot"])
    alt = engine.compute_carry(cash_adj, fo, d, cfg, ban=ban, divs=divs, apply_filters=False)
    alt = alt[["symbol", "expiry", "net_yield", "excess_yield"]].rename(
        columns={"net_yield": "curve_net_yield", "excess_yield": "curve_excess_yield"})
    out = (allrows.merge(alt, on=["symbol", "expiry"], how="left")
                  .merge(curve[["symbol", "curve_gap"]], on="symbol", how="left"))
    no_curve = ~out["symbol"].isin(adj.index)
    out.loc[no_curve, ["curve_net_yield", "curve_excess_yield"]] = float("nan")
    # rank on the lower of the two reads, so a stock whose cash close happened to print
    # low can't float to the top on a premium nobody could trade
    # rows that can't be checked (next month too thin to compare) go after the checked ones
    out["rank_excess"] = out[["excess_yield", "curve_excess_yield"]].min(axis=1, skipna=False)
    out = out.sort_values(["rank_excess", "excess_yield"], ascending=False, na_position="last").reset_index(drop=True)

    gap = curve["curve_gap"].median()
    n = int(curve["curve_gap"].notna().sum())
    und = curve["spot_vs_underlying"].dropna()
    lines = [f"Price check: near-month premiums sit {gap:+.2%} (median of {n} stocks) above what the "
             f"futures curve implies."]
    if not und.empty:
        lines.append(f"  F&O file's underlying price vs cash close: median difference {und.median():+.3%}.")
    raw_top = allrows[allrows["eligible"]].nlargest(20, "excess_yield")["symbol"]
    top_gap = curve.set_index("symbol")["curve_gap"].reindex(raw_top).median()
    lines.append(f"  Spread of gaps across stocks: 10th-90th percentile "
                 f"{curve['curve_gap'].quantile(0.1):+.2%} to {curve['curve_gap'].quantile(0.9):+.2%}.")
    if gap > 0.0015:
        lines.append("  WARNING: cash closes look low against futures across the market today. The closing-auction "
                     "close and the futures close aren't measured at the same moment, so part of every premium "
                     "is a timing artefact.")
    if top_gap > 0.003:
        lines.append(f"  WARNING: the 20 highest closing-price yields have a median gap of {top_gap:+.2%}. They "
                     "rank high mostly because their cash close printed low, not because the carry is rich.")
    lines.append("  The list is sorted on the LOWER of the closing-price and curve readings. Confirm any entry "
                 "with live prices (python -m carry quote). The roll table compares two futures and isn't "
                 "affected.")
    return out, "\n".join(lines)


def _print_positions(p: pd.DataFrame):
    ok = p.dropna(subset=["lot_now"]) if "lot_now" in p else p.iloc[0:0]
    if not ok.empty:
        e = ok.iloc[0]
        print(f"\nYOUR POSITIONS  (near expiry {pd.Timestamp(e['near_expiry']):%d-%b}, "
              f"{int(e['days_to_expiry'])} days left)")
        t = pd.DataFrame({
            "symbol": ok["symbol"], "shares": ok["shares"], "short": ok["short_lots"],
            "lot": ok["lot_now"].astype(int), "next_lot": ok["lot_next"].astype(int),
            "carry/day": ok["carry_per_day"].round(0).astype(int),
            "flip_cost": ok["flip_cost"].round(0).astype(int),
            "roll": ok["roll_yield"].map(lambda v: "" if pd.isna(v) else f"{v * 100:.1f}%"),
        })
        print(t.to_string(index=False))
        print(f"  Carry earned by your open shorts: ~Rs{ok['carry_per_day'].sum():,.0f}/day")
    for r in p.itertuples():
        print(f"  {r.symbol}: {r.verdict}")


def _print_top(df: pd.DataFrame, n: int):
    if df.empty:
        print("No eligible trades.")
        return
    show = df.head(n).copy()
    out = pd.DataFrame({
        "symbol": show["symbol"], "expiry": show["expiry"].dt.strftime("%d-%b"),
        "days": show["days"], "spot": show["spot"].round(2), "fut": show["fut"].round(2),
        "premium": (show["basis_pct"] * 100).round(2).astype(str) + "%",
        "gross": (show["implied_repo"] * 100).round(2).astype(str) + "%",
        "net": (show["net_yield"] * 100).round(2).astype(str) + "%",
        "over_rf": (show["excess_yield"] * 100).round(2).astype(str) + "%",
        "net_rs": show["net_pnl"].round(0).astype(int),
        "capital": show["capital"].round(0).astype(int),
    })
    if "curve_excess_yield" in show:
        out.insert(9, "curve_rf", show["curve_excess_yield"].map(
            lambda v: "" if pd.isna(v) else f"{v * 100:.2f}%"))
        out.insert(10, "gap", show["curve_gap"].map(lambda v: "" if pd.isna(v) else f"{v * 100:+.2f}%"))
    print(out.to_string(index=False))


# ----------------------------------------------------------------- commands
def cmd_screen(args, cfg):
    client = _client(args, cfg)
    want = parse_date(args.date) if args.date else date.today()
    d = client.latest_trading_day(want)
    if d != want:
        print(f"No files for {want}; using the latest trading day, {d}.")
    cash, fo = client.cash_bhavcopy(d), client.fo_bhavcopy(d)
    ban = client.ban_list(d) if cfg.market.exclude_ban_list else set()
    divs = _dividends(client, cfg, d, d + timedelta(days=cfg.market.max_days_to_expiry + 5))

    # the curve check needs the whole market, so filter to --symbols only afterwards
    allrows = engine.compute_carry(cash, fo, d, cfg, ban=ban, divs=divs, apply_filters=False)
    allrows, warning = _curve_adjust(allrows, cash, fo, d, cfg, ban, divs)
    full_roll = engine.compute_roll(allrows, cfg)
    positions = load_positions(cfg.base_dir / (cfg.positions.file if cfg.positions else "positions.csv"))
    pos_report = engine.positions_report(allrows, full_roll, positions, cfg) if not positions.empty else None
    syms = _symbols(args.symbols)
    if syms:
        allrows = allrows[allrows["symbol"].isin(syms)].reset_index(drop=True)
    eligible = allrows[allrows["eligible"]].reset_index(drop=True)
    excluded = allrows[~allrows["eligible"]].reset_index(drop=True)

    print(f"\nCash-and-carry screen for {d:%d %b %Y}  (risk-free hurdle {cfg.market.risk_free_rate:.2%})")
    if pos_report is not None and not pos_report.empty:
        _print_positions(pos_report)
    print(f"{len(eligible)} eligible contracts, {len(excluded)} filtered out"
          + (f", ban list: {', '.join(sorted(ban))}" if ban else "") + "\n")
    if "rank_excess" in eligible:
        checked = eligible[eligible["rank_excess"].notna()]
        unchecked = eligible[eligible["rank_excess"].isna()]
        _print_top(checked, args.top)
        if not unchecked.empty:
            u = unchecked.head(8)
            print("\nNo curve check possible (next-month future too thin), so treat these closing-price yields with "
                  "suspicion:\n  " + ", ".join(f"{r.symbol} {r.expiry:%d-%b} {r.excess_yield:+.2%}"
                                             for r in u.itertuples()))
    else:
        _print_top(eligible, args.top)
    if warning:
        print("\n" + warning)

    roll = engine.compute_roll(allrows, cfg)
    if not roll.empty:
        print("\nRolling an existing position (keep shares, buy back near, sell next):")
        r = roll.head(args.top)
        print(pd.DataFrame({
            "symbol": r["symbol"], "near": r["near_expiry"].dt.strftime("%d-%b"),
            "next": r["next_expiry"].dt.strftime("%d-%b"),
            "spread": (r["spread_pct"] * 100).round(2).astype(str) + "%",
            "net_roll": (r["roll_yield"] * 100).round(2).astype(str) + "%",
            "over_rf": (r["excess_yield"] * 100).round(2).astype(str) + "%",
            "net_rs": r["net_roll_pnl"].round(0).astype(int),
            "ban": r["in_ban"],
            "note": r["note"],
        }).to_string(index=False))
    csv_path, html_path = report.write_screen(eligible, excluded, roll, d, cfg, cfg.base_dir / "output",
                                              warning=warning, positions=pos_report)
    print(f"\nSaved {csv_path}\n      {html_path}")


def cmd_history(args, cfg):
    client = _client(args, cfg)
    start, end = parse_date(args.start), parse_date(args.end)
    if end < start:
        sys.exit("--end is before --start")
    syms = _symbols(args.symbols)
    divs = _dividends(client, cfg, start, end + timedelta(days=cfg.market.max_days_to_expiry + 5))

    frames, d = [], start
    while d <= end:
        if d.weekday() < 5:
            try:
                cash, fo = client.cash_bhavcopy(d), client.fo_bhavcopy(d)
            except NSEUnavailable:
                d += timedelta(days=1)
                continue  # holiday
            if syms:
                fo = fo[fo["symbol"].isin(syms)]
            ban = client.ban_list(d) if cfg.market.exclude_ban_list else set()
            day = engine.compute_carry(cash, fo, d, cfg, ban=ban, divs=divs, apply_filters=False)
            frames.append(day)
            print(f"  {d}: {int(day['eligible'].sum())} eligible contracts")
        d += timedelta(days=1)
    if not frames:
        sys.exit("No trading data in that range.")

    allrows = pd.concat(frames, ignore_index=True)
    # early-exit chances are measured on every traded day, including the last days
    # before expiry that the entry filters drop; summaries use eligible entries only
    traded = engine.add_unwind_metric(allrows[allrows["fut_traded"]])
    hist = traded[traded["eligible"]].reset_index(drop=True)
    summary = engine.summarise_history(hist, cfg.market.risk_free_rate)
    paths = report.write_history(hist, summary, start, end, cfg, cfg.base_dir / "output")

    print("\nBy days to expiry:")
    s = summary["by_days_to_expiry"].copy()
    for c in ("median_implied_repo", "median_net_yield", "p75_net_yield", "share_beating_rf"):
        s[c] = (s[c] * 100).round(2).astype(str) + "%"
    print(s.to_string(index=False))
    print("\nTop stocks by median near-month net yield:")
    s = summary["by_symbol"].head(args.top).copy()
    for c in ("median_net_yield", "best_net_yield", "share_beating_rf", "median_early_exit_extra_pct"):
        s[c] = (s[c] * 100).round(2).astype(str) + "%"
    print(s.to_string(index=False))
    print("\nSaved:\n  " + "\n  ".join(str(p) for p in paths))


def cmd_quote(args, cfg):
    days = args.days
    if days is None:
        if not args.expiry:
            sys.exit("give --days or --expiry")
        days = (parse_date(args.expiry) - date.today()).days
    if days <= 0:
        sys.exit("expiry must be in the future")
    lot = args.lot
    if lot is None:
        client = _client(args, cfg)
        try:
            d = client.latest_trading_day(date.today())
            fo = client.fo_bhavcopy(d)
            hit = fo[fo["symbol"] == args.symbol.upper()]
            lot = int(hit["lot"].iloc[0])
        except (NSEUnavailable, IndexError):
            sys.exit("couldn't look up the lot size; pass --lot")
    r = engine.what_if(args.symbol.upper(), args.spot, args.fut, lot, days, cfg, args.dividend)
    print(f"\n{r['symbol']}: buy {r['qty']} @ {r['spot']:.2f}, sell future @ {r['fut']:.2f}, {days} days")
    print(f"  premium        {r['basis']:.2f}  ({r['basis_pct']:.3%}, gross {r['implied_repo']:.2%} a year)")
    print(f"  gross P&L      Rs {r['gross_pnl']:,.0f}")
    print(f"  all costs      Rs {r['costs']:,.0f}   " + ", ".join(
        f"{k[3:]} {v:,.0f}" for k, v in r["cost_breakdown"].items() if v))
    print(f"  net P&L        Rs {r['net_pnl']:,.0f}  on capital Rs {r['capital']:,.0f}")
    print(f"  net yield      {r['net_yield']:.2%} a year  ({r['excess_yield']:+.2%} vs risk-free)")
    print(f"  break-even     future must be above {r['breakeven_fut']:.2f} to beat risk-free")


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m carry", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default="config.toml")
    p.add_argument("--offline", action="store_true", help="use cached files only, no downloads")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("screen", help="rank cash-and-carry trades for one day")
    s.add_argument("--date", help="YYYY-MM-DD (default: latest available)")
    s.add_argument("--symbols", help="comma-separated, e.g. TCS,VOLTAS")
    s.add_argument("--top", type=int, default=20)

    h = sub.add_parser("history", help="study carry over a date range")
    h.add_argument("--start", required=True, help="YYYY-MM-DD")
    h.add_argument("--end", required=True, help="YYYY-MM-DD")
    h.add_argument("--symbols")
    h.add_argument("--top", type=int, default=20)

    q = sub.add_parser("quote", help="net carry for live prices")
    q.add_argument("--symbol", required=True)
    q.add_argument("--spot", type=float, required=True, help="price you can BUY shares at (ask)")
    q.add_argument("--fut", type=float, required=True, help="price you can SELL the future at (bid)")
    q.add_argument("--expiry", help="YYYY-MM-DD")
    q.add_argument("--days", type=int, help="days to expiry (instead of --expiry)")
    q.add_argument("--lot", type=int, help="lot size (looked up from the latest bhavcopy if omitted)")
    q.add_argument("--dividend", type=float, default=0.0, help="dividend per share due before expiry")

    args = p.parse_args(argv)
    cfg = load_config(args.config)
    try:
        {"screen": cmd_screen, "history": cmd_history, "quote": cmd_quote}[args.cmd](args, cfg)
    except NSEUnavailable as exc:
        msg = f"\nCouldn't get the NSE files: {exc}"
        if args.offline:
            msg += "\nYou're in --offline mode; drop the flag to download."
        else:
            msg += ("\nIf you're online, NSE may be refusing automated requests for a moment. Wait a minute and "
                    "retry. NSE publishes each day's files around 6-8 pm IST.")
        sys.exit(msg)


if __name__ == "__main__":
    main()
