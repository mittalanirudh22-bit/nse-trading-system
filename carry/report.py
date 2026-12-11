"""CSV + self-contained HTML output."""
from __future__ import annotations

import html
from datetime import date
from pathlib import Path

import pandas as pd

SCREEN_COLS = [
    ("symbol", "Symbol", "text"),
    ("series", "Series", "text"),
    ("expiry", "Expiry", "date"),
    ("days", "Days", "int"),
    ("spot", "Spot", "price"),
    ("fut", "Future", "price"),
    ("basis_pct", "Premium", "pct"),
    ("implied_repo", "Gross yield", "pct"),
    ("costs_pct", "Costs", "pct"),
    ("net_yield", "Net yield", "pct"),
    ("excess_yield", "Over risk-free", "pct"),
    ("curve_gap", "Curve gap", "pct"),
    ("curve_excess_yield", "Over rf (curve)", "pct"),
    ("net_pnl", "Net Rs", "rs"),
    ("excess_pnl", "Excess Rs", "rs"),
    ("capital", "Capital Rs", "rs"),
    ("qty", "Qty", "int"),
    ("oi_lots", "OI lots", "int"),
    ("fut_turnover_cr", "Fut Rs cr", "num1"),
    ("dividend_note", "Dividend", "text"),
    ("excluded", "Excluded because", "text"),
]


def _fmt(v, kind):
    if v is None or (isinstance(v, float) and pd.isna(v)) or (not isinstance(v, str) and pd.isna(v)):
        return ""
    if kind == "pct":
        return f"{v * 100:.2f}%"
    if kind == "price":
        return f"{v:,.2f}"
    if kind == "rs":
        return f"{v:,.0f}"
    if kind == "int":
        return f"{v:,.0f}"
    if kind == "num1":
        return f"{v:,.1f}"
    if kind == "date":
        return pd.Timestamp(v).strftime("%d-%b-%Y")
    return html.escape(str(v))


def _table(df: pd.DataFrame, cols, table_id: str, highlight: str | None = None) -> str:
    cols = [c for c in cols if c[0] in df.columns]
    head = "".join(f'<th data-k="{k}">{html.escape(label)}</th>' for _, label, k in cols)
    rows = []
    for _, r in df.iterrows():
        cells = []
        for key, _, kind in cols:
            v = r[key]
            sort = "" if kind == "text" else f' data-v="{"" if pd.isna(v) else (pd.Timestamp(v).value if kind == "date" else v)}"'
            cls = ""
            if key == highlight and not pd.isna(v):
                cls = ' class="pos"' if v > 0 else ' class="neg"'
            cells.append(f"<td{sort}{cls}>{_fmt(v, kind)}</td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return (f'<table id="{table_id}" class="sortable"><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>')


CSS = """
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:24px;color:#1f2328;background:#fff}
h1{font-size:20px;margin:0 0 4px} h2{font-size:16px;margin:28px 0 8px}
p.meta{color:#59636e;margin:0 0 16px;font-size:13px}
table{border-collapse:collapse;font-size:13px;width:100%}
th,td{padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;white-space:nowrap}
#positions td:last-child{white-space:normal;min-width:320px;text-align:left}
th:first-child,td:first-child,th[data-k=text],td:not([data-v]){text-align:left}
th{background:#f6f8fa;cursor:pointer;position:sticky;top:0}
tr:hover td{background:#f9fafb}
td.pos{color:#1a7f37;font-weight:600} td.neg{color:#cf222e}
.note{font-size:12px;color:#59636e;max-width:900px;line-height:1.5}
@media (prefers-color-scheme:dark){body{background:#0d1117;color:#e6edf3}th{background:#161b22}
td,th{border-color:#30363d}tr:hover td{background:#161b22}p.meta,.note{color:#9198a1}
td.pos{color:#3fb950}td.neg{color:#f85149}}
"""

JS = """
document.querySelectorAll('table.sortable').forEach(t=>{
  t.querySelectorAll('th').forEach((th,i)=>{let asc=false;th.onclick=()=>{
    asc=!asc;const b=t.tBodies[0];const rows=[...b.rows];
    rows.sort((a,c)=>{const x=a.cells[i],y=c.cells[i];
      const xv=x.dataset.v,yv=y.dataset.v;
      if(xv!==undefined&&yv!==undefined){const p=parseFloat(xv),q=parseFloat(yv);
        const pn=isNaN(p)?-Infinity:p,qn=isNaN(q)?-Infinity:q;return asc?pn-qn:qn-pn;}
      return asc?x.textContent.localeCompare(y.textContent):y.textContent.localeCompare(x.textContent);});
    rows.forEach(r=>b.appendChild(r));};});});
"""


def _page(title: str, body: str) -> str:
    return (f"<!DOCTYPE html><html><head><meta charset='utf-8'><meta name='viewport' "
            f"content='width=device-width,initial-scale=1'><title>{html.escape(title)}</title>"
            f"<style>{CSS}</style></head><body>{body}<script>{JS}</script></body></html>")


def write_screen(df: pd.DataFrame, excluded: pd.DataFrame, roll: pd.DataFrame, trade_date: date, cfg,
                 out_dir: Path, warning: str = "", positions: pd.DataFrame | None = None) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / f"screen_{trade_date:%Y%m%d}.csv"
    html_path = out_dir / f"screen_{trade_date:%Y%m%d}.html"
    df.to_csv(csv_path, index=False)
    if roll is not None and not roll.empty:
        roll.to_csv(out_dir / f"roll_{trade_date:%Y%m%d}.csv", index=False)

    m = cfg.market
    meta = (f"Prices: NSE closing prices on {trade_date:%d %b %Y}. Risk-free hurdle {m.risk_free_rate:.2%}. "
            f"{m.lots_per_trade} lot(s) per trade, exit by {cfg.exit.mode.replace('_', ' ')}, "
            f"futures margin {cfg.capital.futures_margin_pct:.0%} of notional with "
            f"{cfg.capital.cash_margin_fraction:.0%} of it in cash.")
    note = ("<p class='note'>Closing prices are indicative: you will trade at bid/ask, so check the live "
            "premium before entering (<code>python -m carry quote</code>). Yields are simple annualised returns on "
            "the capital you lock up. <b>Over risk-free</b> is what the trade earns above parking the same money "
            "at the hurdle rate. Rows are locked-in returns only if both legs are held to expiry; early exit "
            "or a corporate action can change them.</p>")
    if warning:
        note += ("<p class='note' style='border-left:3px solid #d29922;padding-left:10px'>"
                 + "<br>".join(html.escape(line.strip()) for line in warning.splitlines()) + "</p>")
    note += ("<p class='note'>Sorted on the lower of <b>Over risk-free</b> and <b>Over rf (curve)</b>.</p>"
             "<p class='note'><b>Curve gap</b>: how far the near-month premium sits above what the calendar "
             "spread implies. <b>Over rf (curve)</b>: the excess yield if spot were where the futures curve "
             "puts it, which is a more conservative read when closing prices are out of sync.</p>")
    pos_html = ""
    if positions is not None and not positions.empty:
        positions.to_csv(out_dir / f"positions_{trade_date:%Y%m%d}.csv", index=False)
        total = positions["carry_per_day"].sum() if "carry_per_day" in positions else 0
        pos_html = ("<h2>Your positions</h2><p class='note'>From positions.csv. Carry Rs/day is what your open "
                    f"short futures earn as the premium shrinks: about <b>Rs{total:,.0f} a day</b> in total. "
                    "Book + re-sell cost is the charge for buying back a short and selling it again.</p>"
                    + _table(positions, [c for c in POS_COLS if c[0] in positions.columns], "positions",
                             highlight="roll_excess"))
    body = (f"<h1>Cash-and-carry screen</h1><p class='meta'>{html.escape(meta)}</p>{pos_html}{note}"
            f"<h2>Eligible trades ({len(df)})</h2>"
            + _table(df, SCREEN_COLS[:-1], "eligible", highlight="excess_yield"))
    if roll is not None and not roll.empty:
        body += ("<h2>Rolling a position you already hold</h2><p class='note'>Keep the shares, buy back the near "
                 "future and sell the next one. You skip the 0.1% STT on selling and re-buying shares, so a roll "
                 "usually beats a fresh entry. The yield covers the days between the two expiries. Stocks in ban "
                 "can't open the new short.</p>"
                 + _table(roll, ROLL_COLS, "roll", highlight="excess_yield"))
    if excluded is not None and not excluded.empty:
        top_ex = excluded.sort_values("excess_yield", ascending=False).head(40)
        body += ("<h2>Filtered out (top 40 by yield)</h2><p class='note'>High yields here are usually a warning "
                 "sign: thin trading, a stock in ban, or a contract about to expire.</p>"
                 + _table(top_ex, SCREEN_COLS, "excluded", highlight="excess_yield"))
    page = _page(f"Carry screen {trade_date}", body)
    html_path.write_text(page, encoding="utf-8")
    (out_dir / "latest.html").write_text(page, encoding="utf-8")  # fixed name to bookmark
    return csv_path, html_path


ROLL_COLS = [
    ("symbol", "Symbol", "text"),
    ("near_expiry", "Buy back", "date"),
    ("next_expiry", "Sell", "date"),
    ("days_to_near", "Days to near", "int"),
    ("near_fut", "Near fut", "price"),
    ("next_fut", "Next fut", "price"),
    ("spread_pct", "Spread", "pct"),
    ("roll_yield", "Net roll yield", "pct"),
    ("excess_yield", "Over risk-free", "pct"),
    ("net_roll_pnl", "Net Rs", "rs"),
    ("roll_costs", "Roll costs Rs", "rs"),
    ("capital", "Capital Rs", "rs"),
    ("in_ban", "In ban", "text"),
    ("note", "Note", "text"),
]


POS_COLS = [
    ("symbol", "Symbol", "text"),
    ("shares", "Shares", "int"),
    ("short_lots", "Short lots", "int"),
    ("lot_now", "Lot now", "int"),
    ("lot_next", "Lot next month", "int"),
    ("days_to_expiry", "Days to expiry", "int"),
    ("carry_per_day", "Carry Rs/day", "rs"),
    ("flip_cost", "Book + re-sell cost Rs", "rs"),
    ("roll_yield", "Roll yield", "pct"),
    ("roll_excess", "Roll vs T-bill", "pct"),
    ("verdict", "What to do", "text"),
]


SUMMARY_FMT = {
    "median_implied_repo": "pct", "median_net_yield": "pct", "p75_net_yield": "pct",
    "best_net_yield": "pct", "share_beating_rf": "pct", "median_early_exit_extra_pct": "pct",
    "rows": "int", "days_seen": "int", "days_futures_at_discount": "int", "stocks": "int",
    "beating_rf": "int", "trade_date": "date", "best_expiry": "date",
}


def _summary_cols(df):
    return [(c, c.replace("_", " ").capitalize(), SUMMARY_FMT.get(c, "text")) for c in df.columns]


def write_history(hist: pd.DataFrame, summary: dict, start: date, end: date, cfg, out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = f"{start:%Y%m%d}_{end:%Y%m%d}"
    paths = [out_dir / f"history_{tag}.csv"]
    hist.to_csv(paths[0], index=False)
    for name, df in summary.items():
        p = out_dir / f"history_{tag}_{name}.csv"
        df.to_csv(p, index=False)
        paths.append(p)

    meta = (f"{start:%d %b %Y} to {end:%d %b %Y}, {hist['trade_date'].nunique()} trading days, "
            f"{hist['symbol'].nunique()} stocks. Risk-free hurdle {cfg.market.risk_free_rate:.2%}. "
            f"Only liquid, non-banned contracts are included.")
    body = (f"<h1>Cash-and-carry history</h1><p class='meta'>{html.escape(meta)}</p>"
            "<h2>How carry behaves as expiry approaches</h2>"
            "<p class='note'>Net yield after all costs, grouped by days left to expiry. Costs are mostly fixed per "
            "trade, so very short holding periods annualise badly.</p>"
            + _table(summary["by_days_to_expiry"], _summary_cols(summary["by_days_to_expiry"]), "dte")
            + "<h2>Which stocks pay the most carry (near month)</h2>"
            "<p class='note'><b>Median early exit extra</b>: in hindsight, how much more (as % of spot) you'd have "
            "made by closing both legs on the day the future traded at its deepest discount before expiry.</p>"
            + _table(summary["by_symbol"], _summary_cols(summary["by_symbol"]), "sym", highlight="median_net_yield")
            + "<h2>Day by day</h2>"
            + _table(summary["daily"], _summary_cols(summary["daily"]), "daily"))
    hp = out_dir / f"history_{tag}.html"
    hp.write_text(_page(f"Carry history {tag}", body), encoding="utf-8")
    paths.append(hp)
    return paths
