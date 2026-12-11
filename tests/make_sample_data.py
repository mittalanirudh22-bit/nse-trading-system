"""Generate SYNTHETIC bhavcopy files in NSE's UDiFF layout so the tool can be tried offline.

Prices are made up. Run:   python tests/make_sample_data.py
Then:                      python -m carry --config sample/config.toml --offline screen --date 2026-12-01
"""
from __future__ import annotations

import io
import shutil
import zipfile
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "sample"

UDIFF_COLS = ["TradDt", "BizDt", "Sgmt", "Src", "FinInstrmTp", "FinInstrmId", "ISIN", "TckrSymb", "SctySrs",
              "XpryDt", "FininstrmActlXpryDt", "StrkPric", "OptnTp", "FinInstrmNm", "OpnPric", "HghPric",
              "LwPric", "ClsPric", "LastPric", "PrvsClsgPric", "UndrlygPric", "SttlmPric", "OpnIntrst",
              "ChngInOpnIntrst", "TtlTradgVol", "TtlTrfVal", "TtlNbOfTxsExctd", "SsnId", "NewBrdLotQty",
              "Rmks", "Rsvd1", "Rsvd2", "Rsvd3", "Rsvd4"]

# symbol, start price, lot, annual carry priced into futures, OI lots, daily futures turnover (Rs cr)
STOCKS = [
    ("TCS", 3150.0, 175, 0.075, 9000, 900),
    ("COALINDIA", 385.0, 1350, 0.066, 7000, 300),
    ("POLICYBZR", 1780.0, 350, 0.110, 3000, 250),
    ("VOLTAS", 1420.0, 375, 0.092, 2500, 150),
    ("RELIANCE", 1480.0, 500, 0.072, 20000, 2500),
    ("HDFCBANK", 990.0, 550, 0.068, 15000, 1800),
    ("INFY", 1560.0, 400, 0.071, 12000, 1100),
    ("SBIN", 870.0, 750, 0.079, 14000, 1300),
    ("THINSTOCK", 640.0, 900, 0.150, 60, 1),   # illiquid: should be filtered out
]
EXPIRIES = [date(2026, 11, 24), date(2026, 12, 29), date(2027, 1, 25)]
DIVIDENDS = [("COALINDIA", date(2026, 12, 10), 5.50)]
BAN = {"POLICYBZR": (date(2026, 11, 27), date(2026, 12, 1))}


def business_days(a: date, b: date):
    d = a
    while d <= b:
        if d.weekday() < 5:
            yield d
        d += timedelta(days=1)


def _zip_csv(df: pd.DataFrame, inner: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(inner, df.to_csv(index=False))
    return buf.getvalue()


def main():
    rng = np.random.default_rng(7)
    if OUT.exists():
        shutil.rmtree(OUT)
    for sub in ("cm", "fo", "ban"):
        (OUT / "data" / "raw" / sub).mkdir(parents=True)

    prices = {s[0]: s[1] for s in STOCKS}
    for d in business_days(date(2026, 10, 26), date(2026, 12, 1)):
        cm_rows, fo_rows = [], []
        iso = d.isoformat()
        for sym, _, lot, carry, oi_lots, fut_cr in STOCKS:
            prev = prices[sym]
            s = round(prev * float(np.exp(rng.normal(0, 0.012))), 2)
            prices[sym] = s
            cash_cr = fut_cr * 0.8
            vol = int(cash_cr * 1e7 / s)
            # on the last sample day the cash close (closing auction) prints 0.5% below where futures
            # traded, as happens on days with a late move: the curve check should catch it
            cs = round(s * 0.995, 2) if d == date(2026, 12, 1) else s
            cm_rows.append(dict(TradDt=iso, BizDt=iso, Sgmt="CM", Src="NSE", FinInstrmTp="STK",
                                TckrSymb=sym, SctySrs="EQ", FinInstrmNm=f"{sym} LTD", ClsPric=cs, LastPric=cs,
                                PrvsClsgPric=prev, OpnPric=prev, HghPric=max(s, prev), LwPric=min(s, prev),
                                TtlTradgVol=vol, TtlTrfVal=round(vol * s, 2), TtlNbOfTxsExctd=vol // 50,
                                SsnId="F1"))
            live = [e for e in EXPIRIES if e >= d][:3]
            for i, e in enumerate(live):
                days = (e - d).days
                div = sum(a for sy, ex, a in DIVIDENDS if sy == sym and d < ex <= e)
                noise = rng.normal(0, 0.0007) * s
                if days <= 4:           # near expiry the premium collapses and can go negative
                    noise -= abs(rng.normal(0, 0.0012)) * s
                f = round(s * (1 + carry * days / 365) - div + noise, 2)
                scale = [1.0, 0.25, 0.03][i]
                fvol_lots = max(int(fut_cr * scale * 1e7 / (f * lot)), 0)
                if sym == "THINSTOCK" and i > 0:
                    fvol_lots = 0
                fo_rows.append(dict(TradDt=iso, BizDt=iso, Sgmt="FO", Src="NSE", FinInstrmTp="STF",
                                    TckrSymb=sym, XpryDt=e.isoformat(), FininstrmActlXpryDt=e.isoformat(),
                                    FinInstrmNm=f"{sym}{e:%y%b}FUT".upper(), ClsPric=f, LastPric=f,
                                    SttlmPric=f, UndrlygPric=s, OpnIntrst=int(oi_lots * scale) * lot,
                                    TtlTradgVol=fvol_lots * lot, TtlTrfVal=round(fvol_lots * lot * f, 2),
                                    NewBrdLotQty=lot, SsnId="F1"))
                # an option row, which the tool must ignore
                fo_rows.append(dict(TradDt=iso, BizDt=iso, Sgmt="FO", Src="NSE", FinInstrmTp="STO",
                                    TckrSymb=sym, XpryDt=e.isoformat(), StrkPric=round(s, -1), OptnTp="CE",
                                    ClsPric=round(s * 0.02, 2), SttlmPric=round(s * 0.02, 2), UndrlygPric=s,
                                    OpnIntrst=1000 * lot, TtlTradgVol=500 * lot, TtlTrfVal=500 * lot * s * 0.02,
                                    NewBrdLotQty=lot))
        # an index future and a non-EQ cash row, also to be ignored
        fo_rows.append(dict(TradDt=iso, FinInstrmTp="IDF", TckrSymb="NIFTY", XpryDt=EXPIRIES[1].isoformat(),
                            ClsPric=26100, SttlmPric=26100, OpnIntrst=10_000_000, TtlTradgVol=5_000_000,
                            TtlTrfVal=5_000_000 * 26100, NewBrdLotQty=65))
        cm_rows.append(dict(TradDt=iso, TckrSymb="SOMEBE", SctySrs="BE", ClsPric=12.0, TtlTradgVol=1000,
                            TtlTrfVal=12000))

        cm = pd.DataFrame(cm_rows).reindex(columns=UDIFF_COLS)
        fo = pd.DataFrame(fo_rows).reindex(columns=UDIFF_COLS)
        cm_name = f"BhavCopy_NSE_CM_0_0_0_{d:%Y%m%d}_F_0000.csv"
        fo_name = f"BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv"
        (OUT / "data/raw/cm" / f"{cm_name}.zip").write_bytes(_zip_csv(cm, cm_name))
        (OUT / "data/raw/fo" / f"{fo_name}.zip").write_bytes(_zip_csv(fo, fo_name))

        banned = [s for s, (a, b) in BAN.items() if a <= d <= b]
        lines = [f"Securities in Ban For Trade Date {d:%d-%b-%Y}:".upper()]
        lines += [f"{i},{s}" for i, s in enumerate(banned, 1)] or ["NIL"]
        (OUT / "data/raw/ban" / f"fo_secban_{d:%d%m%Y}.csv").write_text("\n".join(lines) + "\n")

    cfg = (ROOT / "config.toml").read_text().replace("auto_fetch = true", "auto_fetch = false")
    (OUT / "config.toml").write_text(cfg)
    (OUT / "dividends.csv").write_text(
        "symbol,ex_date,amount\n" + "".join(f"{s},{d.isoformat()},{a}\n" for s, d, a in DIVIDENDS))
    print(f"Synthetic data written to {OUT}")


if __name__ == "__main__":
    main()
