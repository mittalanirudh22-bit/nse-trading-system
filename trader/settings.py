"""Settings for the trading system: trader.toml for the knobs, .env for Angel One credentials.

Credentials never go in trader.toml and are never printed or logged.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib


@dataclass
class Sleeves:
    carry: float = 800_000            # hedged cash + short futures
    momentum: float = 800_000         # monthly momentum, delivery shares
    buffer: float = 240_000           # liquid fund, kept outside the system; value set by hand
    intraday: float = 160_000         # not traded by the system; value set by hand


@dataclass
class Trading:
    mode: str = "paper"               # "paper" or "live"
    auto_confirm_live: bool = False   # True lets the scheduled morning run place live orders unattended
    max_order_value: float = 1_200_000
    max_orders_per_run: int = 40
    max_turnover_per_run: float = 3_000_000
    price_collar_pct: float = 0.01    # never pay more than LTP +1% / sell below LTP -1%
    max_spread_pct: float = 0.005     # skip an order if bid-ask spread is wider than this
    limit_buffer_pct: float = 0.001   # marketable limit: ask +0.1% to buy, bid -0.1% to sell
    fill_wait_seconds: int = 45
    max_reprices: int = 3
    orders_per_second: float = 2.0
    start_date: str = ""              # set by `init`


@dataclass
class Momentum:
    holdings: int = 20
    keep_rank: int = 40               # hold a stock until it drops out of the top 40
    lookbacks: list = field(default_factory=lambda: [126, 252])  # ~6 and 12 months
    min_history_days: int = 260
    min_turnover_cr: float = 25.0     # 20-day average traded value, Rs crore
    min_price: float = 50.0
    trend_ma_days: int = 100          # hold momentum only while NIFTY closes above its 100-day average
    filter_band: float = 0.0          # e.g. 0.005 = needs 0.5% above/below the average to switch


@dataclass
class Carry:
    carry_config: str = "config.toml"     # the nse-carry screener config (costs, hurdle, filters)
    max_positions: int = 3
    min_excess_entry: float = 0.02        # enter only if net yield beats the T-bill by 2%+ a year
    min_days_entry: int = 15              # no fresh entries in the last two weeks of a contract
    min_excess_roll: float = 0.0          # roll if the roll still beats the T-bill
    roll_window_days: int = 4             # roll/exit when the near contract is this many calendar days from expiry
    use_live_quotes: bool = True          # re-check entries with live bid/ask before placing


@dataclass
class Paths:
    data_dir: str = "data/trader"
    output_dir: str = "output/trader"


@dataclass
class Settings:
    sleeves: Sleeves
    trading: Trading
    momentum: Momentum
    carry: Carry
    paths: Paths
    base_dir: Path

    @property
    def data_dir(self) -> Path:
        return self.base_dir / self.paths.data_dir

    @property
    def output_dir(self) -> Path:
        return self.base_dir / self.paths.output_dir

    @property
    def ledger_path(self) -> Path:
        return self.data_dir / "ledger.db"

    @property
    def pending_path(self) -> Path:
        return self.data_dir / "pending_orders.json"

    @property
    def stop_file(self) -> Path:
        return self.base_dir / "STOP"


def _build(cls, raw: dict):
    known = {f.name for f in fields(cls)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"Unknown keys in [{cls.__name__.lower()}] of trader.toml: {sorted(unknown)}")
    return cls(**raw)


def load_settings(path: str | Path = "trader.toml") -> Settings:
    path = Path(path)
    raw = {}
    if path.exists():
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    s = Settings(
        sleeves=_build(Sleeves, raw.get("sleeves", {})),
        trading=_build(Trading, raw.get("trading", {})),
        momentum=_build(Momentum, raw.get("momentum", {})),
        carry=_build(Carry, raw.get("carry", {})),
        paths=_build(Paths, raw.get("paths", {})),
        base_dir=path.resolve().parent,
    )
    if s.trading.mode not in ("paper", "live"):
        raise ValueError('trading.mode must be "paper" or "live"')
    return s


# ------------------------------------------------------------------ credentials
CRED_KEYS = ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET")


def load_env(base_dir: Path) -> dict:
    """Read KEY=VALUE lines from .env (if present), overridden by real environment variables."""
    out = {}
    env_file = Path(base_dir) / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    for k in CRED_KEYS + ("ANGEL_PUBLIC_IP", "ANGEL_LOCAL_IP", "ANGEL_MAC"):
        if os.environ.get(k):
            out[k] = os.environ[k]
    return out


def have_credentials(env: dict) -> bool:
    return all(env.get(k) for k in CRED_KEYS)
