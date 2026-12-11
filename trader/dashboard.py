"""Self-contained HTML dashboard + snapshot.json (output/trader/)."""
from __future__ import annotations

import html
import json
from datetime import date, datetime
from pathlib import Path

from .tracker import projection_at, projection_curve, start_info


def _rs(v: float) -> str:
    """Indian digit grouping: 12,34,567."""
    neg = v < 0
    s = f"{abs(v):.0f}"
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts) + "," + tail
    return ("-" if neg else "") + "₹" + s


def _lakh(v: float) -> str:
    return f"₹{v / 1e5:,.2f} L"


def _chart(snaps: list[dict], curve: list[dict]) -> str:
    W, H, L, R, T, B = 680, 260, 60, 34, 14, 30
    pts = [(date.fromisoformat(s["date"]), s["value"]) for s in snaps]
    xs = [date.fromisoformat(c["date"]) for c in curve] + [p[0] for p in pts]
    ys = [c[k] for c in curve for k in ("p10", "p90")] + [p[1] for p in pts]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys) * 0.97, max(ys) * 1.03
    fx = lambda d: L + (d - x0).days / max((x1 - x0).days, 1) * (W - L - R)
    fy = lambda v: T + (1 - (v - y0) / max(y1 - y0, 1)) * (H - T - B)
    band = " ".join(f"{fx(date.fromisoformat(c['date'])):.1f},{fy(c['p90']):.1f}" for c in curve) + " " + \
           " ".join(f"{fx(date.fromisoformat(c['date'])):.1f},{fy(c['p10']):.1f}" for c in reversed(curve))
    med = " ".join(f"{fx(date.fromisoformat(c['date'])):.1f},{fy(c['p50']):.1f}" for c in curve)
    act = " ".join(f"{fx(d):.1f},{fy(v):.1f}" for d, v in pts)
    grid = ""
    for k in range(5):
        v = y0 + (y1 - y0) * k / 4
        grid += (f'<line x1="{L}" x2="{W - R}" y1="{fy(v):.1f}" y2="{fy(v):.1f}" class="g"/>'
                 f'<text x="{L - 6}" y="{fy(v) + 4:.1f}" text-anchor="end">{v / 1e5:.1f}L</text>')
    for c in curve[::6]:
        d = date.fromisoformat(c["date"])
        grid += f'<text x="{fx(d):.1f}" y="{H - 8}" text-anchor="middle">{d:%b %y}</text>'
    dots = "".join(f'<circle cx="{fx(d):.1f}" cy="{fy(v):.1f}" r="2.6" class="a"/>' for d, v in pts[-60:])
    return (f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Portfolio value against projection">{grid}'
            f'<polygon points="{band}" class="band"/><polyline points="{med}" class="med"/>'
            + (f'<polyline points="{act}" class="act"/>' if len(pts) > 1 else "") + dots + "</svg>")


def _table(cols: list[str], rows: list[list], empty: str) -> str:
    if not rows:
        return f'<p class="muted">{html.escape(empty)}</p>'
    head = "".join(f"<th>{html.escape(c)}</th>" for c in cols)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="tw"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def build(settings, ledger, valuation: dict, trend: dict | None, pending: dict, scores=None,
          extra_notes: list[str] | None = None) -> tuple[Path, Path]:
    out_dir = settings.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    start, start_value, sv = start_info(ledger)
    today = date.today()
    v = valuation["values"]
    proj = projection_at(start, today, start_value)
    snaps = [{"date": s["date"], "value": s["value"]} for s in ledger.snapshots() if s["sleeve"] == "total"]
    curve = projection_curve(start, start_value, 24)
    mode = settings.trading.mode.upper()
    pnl = v["total"] - start_value

    sleeves_rows = []
    for k in ("carry", "momentum", "buffer", "intraday"):
        a = float(sv.get(k, 0))
        sleeves_rows.append([k.capitalize(), _rs(a), _rs(v[k]), _rs(v[k] - a),
                             f"{(v[k] / a - 1) * 100:+.2f}%" if a else ""])

    carry_rows = []
    for p in valuation["detail"]["carry"]:
        days = (date.fromisoformat(p["expiry"]) - today).days if p.get("expiry") else ""
        carry_rows.append([p["symbol"], "Shares" if p["kind"] == "EQ" else f"Future {p['expiry']}",
                           f"{p['qty']:,}", f"{p['avg_price']:,.2f}", f"{p['last']:,.2f}",
                           _rs(p["unrealised"]), days])
    if scores is not None and not scores.empty:
        rank = {k: (None if v != v else int(v)) for k, v in zip(scores["symbol"], scores["rank"])}
    else:
        rank = json.loads(ledger.get_state("ranks_json", "{}") or "{}")
    mom_rows = [[p["symbol"], f"{p['qty']:,}", f"{p['avg_price']:,.2f}", f"{p['last']:,.2f}", _rs(p["unrealised"]),
                 "" if rank.get(p["symbol"]) is None else rank[p["symbol"]]]
                for p in valuation["detail"]["momentum"]]
    pend_rows = [[o["sleeve"], o["side"], f"{o['qty']:,}", html.escape(o["inst"]["tradingsymbol"]),
                  html.escape(o.get("note", ""))] for o in pending.get("orders", [])]
    ev = ledger.recent_events(25)
    ev_rows = [[e["ts"].replace("T", " ")[:16], f'<span class="lv {e["level"].lower()}">{e["level"]}</span>',
                html.escape(e["text"])] for e in ev]
    tr_rows = [[t["ts"].replace("T", " ")[:16], t["mode"], t["sleeve"], t["side"], f"{t['qty']:,}",
                html.escape(t["tradingsymbol"]), f"{t['price']:,.2f}", _rs(t["charges"])] for t in ledger.trades(25)]
    urgent = [e for e in ev if e["level"] == "URGENT"]
    notes = (pending.get("notes") or []) + (extra_notes or [])

    if trend:
        tr_txt = (f"NIFTY {trend['close']:,.0f} vs 100-day average {trend['average']:,.0f}: "
                  + ("<b class='up'>ON</b> (momentum invested)" if trend["on"] else "<b class='dn'>OFF</b> (momentum in cash)"))
    else:
        tr_txt = "not checked yet"

    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Trading system</title>
<style>
:root{{--bg:#f7f6f3;--card:#fff;--ink:#1d1d1f;--mut:#6b6b70;--line:#e5e3de;--acc:#2f5d8a;--up:#1f7a4d;--dn:#b3261e;--band:#dfe8f2}}
@media (prefers-color-scheme:dark){{:root{{--bg:#141416;--card:#1d1d20;--ink:#ececef;--mut:#9a9aa2;--line:#2e2e33;--acc:#7fb0e0;--up:#5cc28d;--dn:#ef7b72;--band:#22303f}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
main{{max-width:980px;margin:0 auto;padding:20px 16px 48px}}h1{{font-size:22px;margin:0 0 2px}}h2{{font-size:16px;margin:28px 0 10px}}
.muted{{color:var(--mut)}}.mode{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;font-weight:600;background:{'#fde7e5' if mode == 'LIVE' else '#e7eef7'};color:{'#b3261e' if mode == 'LIVE' else '#2f5d8a'}}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin-top:16px}}
.k{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px}}.k .l{{font-size:12px;color:var(--mut)}}.k .v{{font-size:20px;font-weight:650;margin-top:2px}}
.up{{color:var(--up)}}.dn{{color:var(--dn)}}.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px}}
svg{{width:100%;height:auto}}svg text{{font-size:11px;fill:var(--mut)}}.g{{stroke:var(--line)}}.band{{fill:var(--band)}}.med{{fill:none;stroke:var(--acc);stroke-dasharray:4 3;stroke-width:1.6}}.act{{fill:none;stroke:var(--ink);stroke-width:2}}.a{{fill:var(--ink)}}
.tw{{overflow-x:auto}}table{{border-collapse:collapse;width:100%;font-size:14px}}th,td{{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);white-space:nowrap}}th{{font-size:12px;color:var(--mut);font-weight:600}}
.lv{{font-size:11px;font-weight:700;padding:1px 6px;border-radius:6px}}.lv.urgent{{background:#fde7e5;color:#b3261e}}.lv.warn{{background:#fdf1dc;color:#8a5a00}}.lv.info{{background:#eef1f5;color:#4b5563}}
.alert{{background:#fde7e5;color:#7f1d1d;border-radius:10px;padding:10px 12px;margin-top:14px}}ul{{margin:6px 0 0;padding-left:20px}}
</style></head><body><main>
<h1>Trading system <span class="mode">{mode}</span></h1>
<div class="muted">Updated {datetime.now():%d %b %Y, %H:%M} · started {start:%d %b %Y} with {_lakh(start_value)}</div>
{''.join(f'<div class="alert"><b>Needs attention:</b> {html.escape(e["text"])}</div>' for e in urgent[:3])}
<div class="kpis">
<div class="k"><div class="l">Total value</div><div class="v">{_lakh(v['total'])}</div></div>
<div class="k"><div class="l">Profit since start</div><div class="v {'up' if pnl >= 0 else 'dn'}">{_rs(pnl)}</div></div>
<div class="k"><div class="l">Projection today (typical)</div><div class="v">{_lakh(proj['p50'])}</div></div>
<div class="k"><div class="l">Projection range today</div><div class="v" style="font-size:16px">{_lakh(proj['p10'])} – {_lakh(proj['p90'])}</div></div>
</div>
<h2>Trend filter</h2><div class="card">{tr_txt}</div>
<h2>Value against the projection</h2><div class="card">{_chart(snaps, curve)}
<div class="muted" style="font-size:12px">Shaded: bad-to-good range (1 in 10 paths below / above). Dashed: typical path. Line: your actual value.</div></div>
<h2>Sleeves</h2>{_table(['Sleeve', 'Allocated', 'Value now', 'Profit', 'Return'], sleeves_rows, '')}
<h2>Carry positions</h2>{_table(['Stock', 'Leg', 'Qty', 'Entry', 'Last', 'Unrealised', 'Days left'], carry_rows, 'No carry positions yet.')}
<h2>Momentum holdings</h2>{_table(['Stock', 'Qty', 'Entry', 'Last', 'Unrealised', 'Rank'], mom_rows, 'No momentum holdings (sleeve in cash).')}
<h2>Orders planned for the next morning</h2>{_table(['Sleeve', 'Side', 'Qty', 'Instrument', 'Why'], pend_rows, 'Nothing to trade.')}
{('<div class="card" style="margin-top:10px"><b>Notes</b><ul>' + ''.join(f'<li>{html.escape(n)}</li>' for n in notes) + '</ul></div>') if notes else ''}
<h2>Recent events</h2>{_table(['Time', 'Level', 'Event'], ev_rows, 'No events yet.')}
<h2>Recent trades</h2>{_table(['Time', 'Mode', 'Sleeve', 'Side', 'Qty', 'Instrument', 'Price', 'Charges'], tr_rows, 'No trades yet.')}
<p class="muted" style="font-size:12px;margin-top:28px">Projections are simulations from past data, not promises. Not financial advice.</p>
</main></body></html>"""
    html_path = out_dir / "dashboard.html"
    html_path.write_text(page, encoding="utf-8")
    snap = {"updated": datetime.now().isoformat(timespec="seconds"), "mode": mode, "start_date": start.isoformat(),
            "start_value": start_value, "values": v, "projection_today": proj, "trend": trend,
            "snapshots": snaps, "carry": valuation["detail"]["carry"], "momentum": valuation["detail"]["momentum"],
            "pending": [{k: o[k] for k in ("sleeve", "side", "qty", "note")} | {"instrument": o["inst"]["tradingsymbol"]}
                        for o in pending.get("orders", [])],
            "notes": notes, "events": ev[:15], "trades": ledger.trades(15)}
    snap_path = out_dir / "snapshot.json"
    snap_path.write_text(json.dumps(snap, indent=1, default=str), encoding="utf-8")
    return html_path, snap_path
