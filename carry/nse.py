"""Download, cache and normalise NSE end-of-day files.

Sources (all free, published by NSE after market close, usually 6-8 pm IST):
  * Cash bhavcopy (UDiFF):  content/cm/BhavCopy_NSE_CM_0_0_0_YYYYMMDD_F_0000.csv.zip
  * F&O bhavcopy (UDiFF):   content/fo/BhavCopy_NSE_FO_0_0_0_YYYYMMDD_F_0000.csv.zip
  * F&O ban list:           archives/fo/sec_ban/fo_secban_DDMMYYYY.csv
  * Corporate actions:      www.nseindia.com/api/corporates-corporateActions (JSON)

Everything downloaded is cached under data/raw so a date is only fetched once.
"""
from __future__ import annotations

import io
import json
import re
import time
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ARCHIVES = "https://nsearchives.nseindia.com"
HOME = "https://www.nseindia.com"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
    "Connection": "keep-alive",
}

# NSE's own report API, used as a fallback when the archive URL answers 403.
_REPORT_API = ("https://www.nseindia.com/api/reports?archives="
               "%5B%7B%22name%22%3A%22{name}%22%2C%22type%22%3A%22archives%22%2C%22category%22"
               "%3A%22{category}%22%2C%22section%22%3A%22equity%22%7D%5D&date={date}&type=equity&mode=single")


class NSEUnavailable(Exception):
    """File not published for that date (holiday, weekend, or not out yet)."""


class NSEClient:
    def __init__(self, cache_dir: Path, offline: bool = False, verbose: bool = True):
        self.cache_dir = Path(cache_dir)
        self.offline = offline
        self.verbose = verbose
        self._session = None

    # ------------------------------------------------------------------ http
    def _sess(self):
        if self._session is None:
            import requests
            s = requests.Session()
            s.headers.update(HEADERS)
            try:  # NSE wants cookies from the home page before it serves the API
                s.get(HOME, timeout=10)
            except Exception:
                pass
            self._session = s
        return self._session

    def _get(self, url: str, retries: int = 3) -> bytes | None:
        """Return the body, or None if NSE says the file doesn't exist."""
        last = None
        for attempt in range(retries):
            try:
                r = self._sess().get(url, timeout=20)
            except Exception as exc:  # network blip
                last = exc
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code == 200 and r.content:
                return r.content
            if r.status_code == 404:
                return None
            last = f"HTTP {r.status_code}"
            if r.status_code == 403 and attempt == 0:
                self._session = None  # refresh cookies once
            time.sleep(1.5 * (attempt + 1))
        if self.verbose:
            print(f"  ! could not fetch {url} ({last})")
        return None

    def _cached(self, rel: str, urls: list[str]) -> bytes:
        path = self.cache_dir / rel
        if path.exists() and path.stat().st_size > 0:
            return path.read_bytes()
        if self.offline:
            raise NSEUnavailable(f"{rel} not in cache (offline mode)")
        for url in urls:
            body = self._get(url)
            if body:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(body)
                time.sleep(0.4)  # be gentle with NSE's servers on long history runs
                return body
        raise NSEUnavailable(rel)

    # --------------------------------------------------------------- files
    def cash_bhavcopy(self, d: date) -> pd.DataFrame:
        name = f"BhavCopy_NSE_CM_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"
        body = self._cached(f"cm/{name}", [
            f"{ARCHIVES}/content/cm/{name}",
            _REPORT_API.format(name="CM-UDiFF%20Common%20Bhavcopy%20Final%20(zip)",
                               category="capital-market", date=f"{d:%d-%b-%Y}"),
        ])
        return normalise_cash(_read_zip_csv(body))

    def fo_bhavcopy(self, d: date) -> pd.DataFrame:
        name = f"BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"
        body = self._cached(f"fo/{name}", [
            f"{ARCHIVES}/content/fo/{name}",
            _REPORT_API.format(name="F%26O%20-%20UDiFF%20Common%20Bhavcopy%20Final%20(zip)",
                               category="derivatives", date=f"{d:%d-%b-%Y}"),
        ])
        return normalise_fo(_read_zip_csv(body))

    def ban_list(self, d: date) -> set[str]:
        name = f"fo_secban_{d:%d%m%Y}.csv"
        try:
            body = self._cached(f"ban/{name}", [f"{ARCHIVES}/archives/fo/sec_ban/{name}"])
        except NSEUnavailable:
            if self.verbose:
                print(f"  ! ban list for {d} unavailable; not filtering on it")
            return set()
        return parse_ban_list(body.decode("utf-8", "ignore"))

    def dividends(self, start: date, end: date) -> pd.DataFrame:
        """Cash dividends with ex-dates in [start, end] from NSE corporate actions."""
        rel = f"corp/corp_actions_{start:%Y%m%d}_{end:%Y%m%d}.json"
        url = (f"{HOME}/api/corporates-corporateActions?index=equities"
               f"&from_date={start:%d-%m-%Y}&to_date={end:%d-%m-%Y}")
        try:
            body = self._cached(rel, [url])
            records = json.loads(body.decode("utf-8", "ignore"))
        except (NSEUnavailable, ValueError):
            if self.verbose:
                print("  ! corporate actions unavailable; carry ignores dividends "
                      "except those in your manual dividends file")
            return empty_dividends()
        return parse_corporate_actions(records)

    def latest_trading_day(self, on_or_before: date, max_back: int = 10) -> date:
        d = on_or_before
        for _ in range(max_back):
            if d.weekday() < 5:
                try:
                    self.fo_bhavcopy(d)
                    self.cash_bhavcopy(d)
                    return d
                except NSEUnavailable:
                    pass
            d -= timedelta(days=1)
        raise NSEUnavailable(f"no bhavcopy found in the {max_back} days up to {on_or_before}")


# ---------------------------------------------------------------- parsing
def _read_zip_csv(body: bytes) -> pd.DataFrame:
    if body[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(body)) as zf:
            names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
            if not names:
                raise ValueError("zip has no csv inside")
            with zf.open(names[0]) as fh:
                return pd.read_csv(fh, low_memory=False)
    return pd.read_csv(io.BytesIO(body), low_memory=False)


def _need(df: pd.DataFrame, cols: list[str], what: str):
    missing = [c for c in cols if c not in df.columns]
    if missing:
        raise ValueError(f"{what}: columns {missing} not found. NSE may have changed the "
                         f"format. Columns present: {list(df.columns)}")


def _to_date(s: pd.Series) -> pd.Series:
    out = pd.to_datetime(s.astype(str).str.strip(), format="%Y-%m-%d", errors="coerce")
    bad = out.isna() & s.notna()
    if bad.any():  # fall back to day-first formats like 29-Dec-2026
        out[bad] = pd.to_datetime(s[bad].astype(str).str.strip(), dayfirst=True, errors="coerce")
    return out.dt.normalize()


def normalise_cash(raw: pd.DataFrame) -> pd.DataFrame:
    raw.columns = [c.strip() for c in raw.columns]
    _need(raw, ["TradDt", "TckrSymb", "SctySrs", "ClsPric", "TtlTradgVol", "TtlTrfVal"], "cash bhavcopy")
    df = raw[raw["SctySrs"].astype(str).str.strip() == "EQ"]
    out = pd.DataFrame({
        "date": _to_date(df["TradDt"]),
        "symbol": df["TckrSymb"].astype(str).str.strip(),
        "spot": pd.to_numeric(df["ClsPric"], errors="coerce"),
        "cash_volume": pd.to_numeric(df["TtlTradgVol"], errors="coerce"),
        "cash_turnover": pd.to_numeric(df["TtlTrfVal"], errors="coerce"),
    })
    out["cash_turnover_cr"] = _turnover_cr(out["cash_turnover"], out["cash_volume"], out["spot"])
    return out.drop(columns=["cash_turnover"]).dropna(subset=["spot"]).reset_index(drop=True)


def normalise_fo(raw: pd.DataFrame) -> pd.DataFrame:
    """Stock futures only (FinInstrmTp == STF)."""
    raw.columns = [c.strip() for c in raw.columns]
    _need(raw, ["TradDt", "FinInstrmTp", "TckrSymb", "XpryDt", "ClsPric", "SttlmPric",
                "OpnIntrst", "TtlTradgVol", "TtlTrfVal", "NewBrdLotQty"], "F&O bhavcopy")
    df = raw[raw["FinInstrmTp"].astype(str).str.strip() == "STF"]
    out = pd.DataFrame({
        "date": _to_date(df["TradDt"]),
        "symbol": df["TckrSymb"].astype(str).str.strip(),
        "expiry": _to_date(df["XpryDt"]),
        "fut": pd.to_numeric(df["ClsPric"], errors="coerce"),
        "fut_settle": pd.to_numeric(df["SttlmPric"], errors="coerce"),
        "lot": pd.to_numeric(df["NewBrdLotQty"], errors="coerce"),
        "oi_raw": pd.to_numeric(df["OpnIntrst"], errors="coerce"),
        "fut_volume_raw": pd.to_numeric(df["TtlTradgVol"], errors="coerce"),
        "fut_turnover_raw": pd.to_numeric(df["TtlTrfVal"], errors="coerce"),
        "underlying": pd.to_numeric(df.get("UndrlygPric"), errors="coerce") if "UndrlygPric" in df else np.nan,
    })
    # Volume / OI might be reported in shares or in contracts; detect from turnover.
    vol_in_contracts = _volume_is_contracts(out)
    mult = out["lot"] if vol_in_contracts else 1.0
    out["fut_volume_sh"] = out["fut_volume_raw"] * mult
    out["oi_sh"] = out["oi_raw"] * (out["lot"] if _oi_is_contracts(out, vol_in_contracts) else 1.0)
    out["oi_lots"] = out["oi_sh"] / out["lot"]
    out["fut_turnover_cr"] = _turnover_cr(out["fut_turnover_raw"], out["fut_volume_sh"], out["fut"])
    out["fut_traded"] = out["fut_volume_sh"].fillna(0) > 0
    keep = ["date", "symbol", "expiry", "fut", "fut_settle", "lot", "oi_lots", "fut_volume_sh",
            "fut_turnover_cr", "fut_traded", "underlying"]
    return out[keep].dropna(subset=["fut", "expiry", "lot"]).reset_index(drop=True)


def _volume_is_contracts(df: pd.DataFrame) -> bool:
    m = (df["fut_volume_raw"] > 0) & (df["fut_turnover_raw"] > 0)
    if not m.any():
        return False
    implied_price = df.loc[m, "fut_turnover_raw"] / df.loc[m, "fut_volume_raw"]
    ratio = (implied_price / df.loc[m, "fut"]).median()
    lot_med = df.loc[m, "lot"].median()
    # turnover/volume ~ price -> volume in shares; ~ price*lot -> contracts
    return abs(np.log(ratio / lot_med)) < abs(np.log(ratio)) if ratio > 0 else False


def _oi_is_contracts(df: pd.DataFrame, vol_in_contracts: bool) -> bool:
    # Bhavcopy OI and volume share the same unit; if OI values are not multiples of
    # the lot size they cannot be share counts.
    m = df["oi_raw"] > 0
    if not m.any():
        return vol_in_contracts
    not_multiple = ((df.loc[m, "oi_raw"] % df.loc[m, "lot"]) != 0).mean()
    return bool(not_multiple > 0.5)


def _turnover_cr(turnover, volume_sh, price) -> pd.Series:
    """Express traded value in Rs crore whatever unit NSE used (rupees or lakhs)."""
    m = (volume_sh > 0) & (turnover > 0) & (price > 0)
    if m.any():
        ratio = (turnover[m] / (volume_sh[m] * price[m])).median()
        if ratio < 0.01:  # reported in lakhs
            return turnover / 100.0
    return turnover / 1e7


def parse_ban_list(text: str) -> set[str]:
    syms = set()
    for i, line in enumerate(text.strip().splitlines()):
        parts = [p.strip() for p in line.split(",")]
        if i == 0 and not parts[0].isdigit():
            continue  # header line
        if len(parts) >= 2 and parts[1]:
            syms.add(parts[1])
    return syms


_AMT = re.compile(r"(?:rs|re|inr|₹)\s*\.?\s*-?\s*([0-9]+(?:\.[0-9]+)?)", re.I)


def parse_corporate_actions(records) -> pd.DataFrame:
    if isinstance(records, dict):
        records = records.get("data", [])
    rows = []
    for r in records or []:
        subject = str(r.get("subject", ""))
        if "dividend" not in subject.lower():
            continue
        if str(r.get("series", "EQ")).strip() not in ("EQ", ""):
            continue
        amounts = [float(a) for a in _AMT.findall(subject)]
        if not amounts:
            continue
        ex = pd.to_datetime(str(r.get("exDate", "")), format="%d-%b-%Y", errors="coerce")
        if pd.isna(ex):
            continue
        rows.append({"symbol": str(r.get("symbol", "")).strip(), "ex_date": ex.normalize(),
                     "amount": sum(amounts), "source": "nse"})
    if not rows:
        return empty_dividends()
    return pd.DataFrame(rows).drop_duplicates(["symbol", "ex_date", "amount"])


def empty_dividends() -> pd.DataFrame:
    return pd.DataFrame({"symbol": pd.Series(dtype=str), "ex_date": pd.Series(dtype="datetime64[ns]"),
                         "amount": pd.Series(dtype=float), "source": pd.Series(dtype=str)})


def load_manual_dividends(path: Path) -> pd.DataFrame:
    if not path.exists():
        return empty_dividends()
    df = pd.read_csv(path, comment="#")
    df.columns = [c.strip().lower() for c in df.columns]
    _need(df, ["symbol", "ex_date", "amount"], f"{path.name}")
    df["symbol"] = df["symbol"].astype(str).str.strip().str.upper()
    df["ex_date"] = _to_date(df["ex_date"])
    df["amount"] = pd.to_numeric(df["amount"], errors="coerce")
    df["source"] = "manual"
    return df.dropna(subset=["ex_date", "amount"])[["symbol", "ex_date", "amount", "source"]]


def merge_dividends(auto: pd.DataFrame, manual: pd.DataFrame) -> pd.DataFrame:
    """Manual entries replace NSE entries for the same symbol + ex-date."""
    if manual.empty:
        return auto
    if auto.empty:
        return manual
    key = set(zip(manual["symbol"], manual["ex_date"]))
    keep = [(s, d) not in key for s, d in zip(auto["symbol"], auto["ex_date"])]
    return pd.concat([auto[keep], manual], ignore_index=True)


def parse_date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def load_positions(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame(columns=["symbol", "shares", "short_lots"])
    df = pd.read_csv(path, comment="#")
    df.columns = [c.strip().lower() for c in df.columns]
    _need(df, ["symbol", "shares", "short_lots"], path.name)
    df["symbol"] = df["symbol"].astype(str).str.strip().str.upper().replace({"PBFINTECH": "POLICYBZR"})
    df["shares"] = pd.to_numeric(df["shares"], errors="coerce").fillna(0).astype(int)
    df["short_lots"] = pd.to_numeric(df["short_lots"], errors="coerce").fillna(0).astype(int)
    return df
