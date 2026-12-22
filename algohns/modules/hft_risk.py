"""Risk limits of the HFT account and the orders they allow.

The profile saved on the HFT page (state ``risk_HFT``) is applied here, by the
24/7 runner and by the page alike. Closing a position is never blocked; opening
one passes four checks:

* **volatility target**: a stock that moves more than the target gets a
  proportionally smaller position;
* **maximum positions** held at the same time;
* **maximum gross exposure**, as a share of the account's equity;
* **stop**: a position down more than ``stop_pct`` from its entry is sold, and
  the stock is not bought again that day.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass

import numpy as np
import pandas as pd

from ..core.persistence import load_state
from .alpaca_execution import OrderTicket

STATE_KEY = "risk_HFT"
MIN_NOTIONAL = 1.0                    # Alpaca refuses smaller orders
MINUTES_PER_YEAR = 252 * 390


@dataclass(frozen=True)
class RiskProfile:
    vol_target: float = 15.0          # annual volatility target, percent
    max_positions: int = 5
    stop_pct: float = 1.0             # loss from entry that closes a position
    max_gross: float = 100.0          # gross exposure, percent of equity


def load_profile() -> RiskProfile:
    """The saved profile, with the defaults for anything never saved."""
    saved = load_state(STATE_KEY) or {}
    d = RiskProfile()
    return RiskProfile(
        vol_target=float(saved.get("vol_target", d.vol_target)),
        max_positions=int(saved.get("max_positions", d.max_positions)),
        stop_pct=float(saved.get("stop_pct", d.stop_pct)),
        max_gross=float(saved.get("max_gross", d.max_gross)),
    )


@dataclass(frozen=True)
class Holding:
    qty: float                        # 0 for an order sent but not filled yet
    market_value: float
    pnl_pct: float | None             # against the entry price


def holdings_from(positions: list[dict]) -> dict[str, Holding]:
    """Alpaca positions reduced to what the limits need."""
    def num(p: dict, key: str) -> float | None:
        try:
            return float(p[key])
        except (KeyError, TypeError, ValueError):
            return None

    out = {}
    for p in positions:
        qty = num(p, "qty")
        if not p.get("symbol") or not qty:
            continue
        plpc = num(p, "unrealized_plpc")
        out[str(p["symbol"])] = Holding(
            qty, num(p, "market_value") or 0.0,
            None if plpc is None else plpc * 100.0)
    return out


def annual_vol_pct(close_1m: pd.Series) -> float | None:
    """Annualised volatility (percent) of a series of 1-minute closes."""
    ret = close_1m.astype(float).pct_change().dropna()
    if len(ret) < 30:
        return None
    vol = float(ret.std() * np.sqrt(MINUTES_PER_YEAR) * 100.0)
    return vol if np.isfinite(vol) and vol > 0 else None


def stop_orders(held: Mapping[str, Holding], risk: RiskProfile) -> list[OrderTicket]:
    """Sell every long position that lost more than the stop."""
    return [OrderTicket(symbol=s, qty=h.qty, side="sell")
            for s, h in held.items()
            if h.qty > 0 and h.pnl_pct is not None and h.pnl_pct <= -risk.stop_pct]


def signal_orders(
    signals: Mapping[str, int], held: Mapping[str, Holding], notional: float,
    risk: RiskProfile, equity: float, vols: Mapping[str, float | None],
    blocked: Collection[str] = (),
) -> tuple[list[OrderTicket], dict[str, str]]:
    """Orders for one strategy's signals, and why any buy was held back.

    Long or flat only: +1 buys when flat, -1 sells what is held. ``blocked``
    symbols are left alone (already traded in this cycle, or stopped today).
    """
    orders: list[OrderTicket] = []
    refused: dict[str, str] = {}
    n_open = sum(1 for h in held.values() if h.qty or h.market_value)
    gross = sum(abs(h.market_value) for h in held.values())
    room = equity * risk.max_gross / 100.0 - gross
    for sym, sig in signals.items():
        qty = held[sym].qty if sym in held else 0.0
        if sym in blocked:
            continue
        if sig == -1 and qty > 0:
            orders.append(OrderTicket(symbol=sym, qty=qty, side="sell"))
        elif sig == 1 and qty <= 0:
            vol = vols.get(sym)
            size = notional * min(1.0, risk.vol_target / vol) if vol else notional
            if n_open >= risk.max_positions:
                refused[sym] = f"already {n_open} positions"
            elif min(size, room) < MIN_NOTIONAL:
                refused[sym] = "gross exposure limit"
            else:
                size = round(min(size, room), 2)
                orders.append(OrderTicket(symbol=sym, notional=size, side="buy"))
                n_open += 1
                room -= size
    return orders, refused


__all__ = [
    "STATE_KEY", "RiskProfile", "load_profile", "Holding", "holdings_from",
    "annual_vol_pct", "stop_orders", "signal_orders",
]
