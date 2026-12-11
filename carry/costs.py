"""Transaction cost model for a cash-and-carry trade on NSE.

The trade, per lot:
  entry:  BUY shares for delivery  +  SELL the stock future
  exit:   square_off -> SELL the shares + BUY back the future (at expiry close)
          physical   -> let the short future settle; the shares are delivered from your demat

Works on scalars or numpy arrays.
"""
from __future__ import annotations

import numpy as np

from .config import Broker, Charges


def _brokerage(value, pct, cap):
    return np.minimum(value * pct, cap)


def cash_buy(value, ch: Charges, br: Broker) -> dict:
    brk = _brokerage(value, br.delivery_brokerage_pct, br.delivery_brokerage_cap)
    exch = value * ch.exchange_cash
    sebi = value * ch.sebi_fee
    return _total(brokerage=brk, stt=value * ch.stt_delivery, exchange=exch, sebi=sebi,
                  stamp=value * ch.stamp_delivery_buy, gst=ch.gst * (brk + exch + sebi))


def cash_sell(value, ch: Charges, br: Broker) -> dict:
    brk = _brokerage(value, br.delivery_brokerage_pct, br.delivery_brokerage_cap)
    exch = value * ch.exchange_cash
    sebi = value * ch.sebi_fee
    return _total(brokerage=brk, stt=value * ch.stt_delivery, exchange=exch, sebi=sebi,
                  stamp=0 * value, gst=ch.gst * (brk + exch + sebi), dp=br.dp_charge_per_sell + 0 * value)


def fut_sell(value, ch: Charges, br: Broker) -> dict:
    brk = _brokerage(value, br.futures_brokerage_pct, br.futures_brokerage_cap)
    exch = value * ch.exchange_futures
    sebi = value * ch.sebi_fee
    return _total(brokerage=brk, stt=value * ch.stt_futures_sell, exchange=exch, sebi=sebi,
                  stamp=0 * value, gst=ch.gst * (brk + exch + sebi))


def fut_buy(value, ch: Charges, br: Broker) -> dict:
    brk = _brokerage(value, br.futures_brokerage_pct, br.futures_brokerage_cap)
    exch = value * ch.exchange_futures
    sebi = value * ch.sebi_fee
    return _total(brokerage=brk, stt=0 * value, exchange=exch, sebi=sebi,
                  stamp=value * ch.stamp_futures_buy, gst=ch.gst * (brk + exch + sebi))


def physical_delivery(value, ch: Charges, br: Broker) -> dict:
    """Short future settles physically: you deliver shares at the settlement price."""
    fee = br.physical_settlement_fee + 0 * value
    return _total(brokerage=fee, stt=value * ch.stt_physical_settlement, exchange=0 * value,
                  sebi=0 * value, stamp=0 * value, gst=ch.gst * fee, dp=br.dp_charge_per_sell + 0 * value)


def _total(**parts) -> dict:
    parts.setdefault("dp", 0.0)
    parts["total"] = sum(parts.values())
    return parts


def round_trip(spot_value, fut_value, exit_value, ch: Charges, br: Broker, mode: str = "square_off") -> dict:
    """All costs of one cash-and-carry position.

    spot_value  shares bought (spot * qty)
    fut_value   futures sold (fut * qty)
    exit_value  value at exit; at expiry the future converges to spot, so the
                futures price is the natural estimate of where both legs close.
    Fixed costs (brokerage caps, DP charge) are per order, so pass the full position
    (all lots), not one lot, to get them right.
    """
    legs = {
        "entry_cash_buy": cash_buy(spot_value, ch, br),
        "entry_fut_sell": fut_sell(fut_value, ch, br),
    }
    if mode == "physical":
        legs["exit_physical"] = physical_delivery(exit_value, ch, br)
    else:
        legs["exit_cash_sell"] = cash_sell(exit_value, ch, br)
        legs["exit_fut_buy"] = fut_buy(exit_value, ch, br)
    out = {k: v["total"] for k, v in legs.items()}
    out["entry_total"] = out["entry_cash_buy"] + out["entry_fut_sell"]
    out["total"] = sum(v["total"] for v in legs.values())
    # break the total down by charge type too (useful to see what eats the carry)
    for part in ("brokerage", "stt", "exchange", "sebi", "stamp", "gst", "dp"):
        out[f"by_{part}"] = sum(v[part] for v in legs.values())
    return out
