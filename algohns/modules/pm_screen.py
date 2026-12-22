"""Portfolio Management screening, shared by the page and the 24/7 runner.

A saved strategy is a set of rules, not a list of stocks: both sides rebuild its
target weights here, from the same universe and with the same code.
"""
from __future__ import annotations

from dataclasses import asdict
from functools import lru_cache

import pandas as pd

from . import fundamentals
from . import strategy_lab as sl

__all__ = ["CAP_ORDER", "measured_universe", "full_universe", "by_cap_band",
           "criteria_to_dict", "criteria_from_dict", "picks_from_params",
           "weights_from_params"]

# FinanceDatabase market-cap bands, biggest first.
CAP_ORDER = ["Mega Cap", "Large Cap", "Mid Cap", "Small Cap", "Micro Cap", "Nano Cap"]

# US listing venues (FinanceDatabase `exchange`); Alpaca trades US equities only.
_US_EXCHANGES = {"NMS", "NYQ", "NGM", "NCM", "ASE", "PCX", "BATS", "NYS",
                 "NASDAQ", "NYSE"}


def measured_universe() -> pd.DataFrame:
    """S&P 500 and large ADRs with measured cap, beta, volatility and yield."""
    return fundamentals.universe()


@lru_cache(maxsize=1)
def full_universe() -> pd.DataFrame:
    """FinanceDatabase equities restricted to Alpaca-tradable US listings."""
    from . import universe as un
    if not un.available():
        return pd.DataFrame()
    df = un.search("Equities", limit=1_000_000)
    if df.empty:
        return df
    sym = df["symbol"].astype(str)
    df = df[df["exchange"].isin(_US_EXCHANGES) & sym.str.fullmatch(r"[A-Z]{1,5}")]
    return df.rename(columns={"symbol": "ticker", "market_cap": "cap_category"})


def by_cap_band(universe: pd.DataFrame, bands=None) -> pd.DataFrame:
    """Keep the chosen market-cap bands, biggest first.

    The full database has bands instead of numbers, so this order is what makes
    the position limit keep the largest companies.
    """
    if "cap_category" not in universe.columns:
        return universe
    if bands:
        universe = universe[universe["cap_category"].isin(bands)]
    rank = {c: i for i, c in enumerate(CAP_ORDER)}
    order = universe["cap_category"].map(rank).fillna(99).sort_values(kind="stable")
    return universe.loc[order.index]


def criteria_to_dict(c: sl.ScreenCriteria) -> dict:
    """The rules as plain JSON values, for the strategy store."""
    return {k: list(v) if isinstance(v, tuple) else v for k, v in asdict(c).items()}


def criteria_from_dict(d: dict | None) -> sl.ScreenCriteria:
    d = d or {}
    return sl.ScreenCriteria(
        beta_min=d.get("beta_min"), beta_max=d.get("beta_max"),
        market_cap_min=d.get("market_cap_min"), market_cap_max=d.get("market_cap_max"),
        max_volatility=d.get("max_volatility"),
        min_dividend_yield=d.get("min_dividend_yield"),
        sectors=tuple(d.get("sectors") or ()),
        exclude_sectors=tuple(d.get("exclude_sectors") or ()),
        countries=tuple(d.get("countries") or ()),
        max_positions=int(d.get("max_positions") or 20),
        expression=d.get("expression") or "",
    )


def picks_from_params(params: dict) -> tuple[pd.DataFrame, dict]:
    """(selected companies, target weights) of a saved strategy, as of now.

    Raises ``ValueError`` when the saved rules are not valid any more.
    """
    params = params or {}
    universe = full_universe() if params.get("full_db") else measured_universe()
    if universe.empty:
        return universe, {}
    picks = sl.screen_universe(by_cap_band(universe, params.get("cap_sel")),
                               criteria_from_dict(params.get("criteria")))
    if picks.empty:
        return picks, {}
    return picks, sl.build_weights(picks, params.get("weighting", "equal"))


def weights_from_params(params: dict) -> dict:
    """Target weights of a saved strategy; empty when nothing passes."""
    return picks_from_params(params)[1]
