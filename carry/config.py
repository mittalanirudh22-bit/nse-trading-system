"""Load config.toml into plain dataclasses."""
from __future__ import annotations

from dataclasses import dataclass, fields
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - older Pythons
    import tomli as tomllib


@dataclass
class Market:
    risk_free_rate: float = 0.055
    min_days_to_expiry: int = 3
    max_days_to_expiry: int = 70
    min_oi_lots: float = 200
    min_futures_turnover_cr: float = 5.0
    min_cash_turnover_cr: float = 5.0
    exclude_ban_list: bool = True
    lots_per_trade: int = 1


@dataclass
class Capital:
    futures_margin_pct: float = 0.20
    cash_margin_fraction: float = 0.50


@dataclass
class Exit:
    mode: str = "square_off"


@dataclass
class Charges:
    stt_delivery: float = 0.001
    stt_futures_sell: float = 0.0005
    stt_physical_settlement: float = 0.001
    exchange_cash: float = 0.0000307
    exchange_futures: float = 0.0000183
    sebi_fee: float = 0.000001
    stamp_delivery_buy: float = 0.00015
    stamp_futures_buy: float = 0.00002
    gst: float = 0.18


@dataclass
class Broker:
    delivery_brokerage_pct: float = 0.0
    delivery_brokerage_cap: float = 20.0
    futures_brokerage_pct: float = 0.0003
    futures_brokerage_cap: float = 20.0
    dp_charge_per_sell: float = 16.0
    physical_settlement_fee: float = 0.0


@dataclass
class Dividends:
    auto_fetch: bool = True
    manual_file: str = "dividends.csv"
    tax_rate: float = 0.30
    adjustment_threshold: float = 0.05


@dataclass
class Positions:
    file: str = "positions.csv"
    target_extra_pct: float = 0.20


@dataclass
class Config:
    market: Market
    capital: Capital
    exit: Exit
    charges: Charges
    broker: Broker
    dividends: Dividends
    base_dir: Path
    positions: Positions = None


def _build(cls, raw: dict):
    known = {f.name for f in fields(cls)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"Unknown keys in [{cls.__name__.lower()}]: {sorted(unknown)}")
    return cls(**raw)


def load_config(path: str | Path = "config.toml") -> Config:
    path = Path(path)
    raw = {}
    if path.exists():
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    cfg = Config(
        market=_build(Market, raw.get("market", {})),
        capital=_build(Capital, raw.get("capital", {})),
        exit=_build(Exit, raw.get("exit", {})),
        charges=_build(Charges, raw.get("charges", {})),
        broker=_build(Broker, raw.get("broker", {})),
        dividends=_build(Dividends, raw.get("dividends", {})),
        base_dir=path.resolve().parent,
        positions=_build(Positions, raw.get("positions", {})),
    )
    if cfg.exit.mode not in ("square_off", "physical"):
        raise ValueError('exit.mode must be "square_off" or "physical"')
    return cfg
