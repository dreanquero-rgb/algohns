"""Algorithmic stock selection for the HFT section: which stocks to trade.

Instead of entering tickers by hand, an HFT strategy screens the measured
universe (S&P 500 and large ADRs, see :mod:`.fundamentals`) by **sector**, ranks
it by one variable and keeps the top N. The variable is either a short-term
statistic computed from fresh prices (momentum, mean reversion, volatility) or a
fundamental one (P/E, dividend yield, beta). The intraday engine
(hft_strategies) then decides *when* to trade them.
"""
from __future__ import annotations

import pandas as pd

from . import fundamentals

__all__ = ["METRICS", "FUNDAMENTAL", "sectors", "candidate_symbols", "select", "rank"]

# Ranking variables available for picking the universe.
METRICS = {
    "momentum": "Momentum: return più alto nel periodo (titoli forti)",
    "mean_reversion": "Mean reversion: return più basso (ipervenduti)",
    "high_volatility": "Alta volatilità: più movimento intraday",
    "low_volatility": "Bassa volatilità: più stabili",
    "low_pe": "P/E più basso (utili positivi)",
    "high_dividend": "Dividendo più alto",
    "high_beta": "Beta più alto: amplificano il mercato",
}
# Metrics read from the fundamentals table: (column, ascending).
FUNDAMENTAL = {"low_pe": ("pe", True), "high_dividend": ("dividend_yield", False),
               "high_beta": ("beta", False)}


def _candidates(sectors: list[str] | None) -> pd.DataFrame:
    df = fundamentals.universe()
    return df[df["sector"].isin(sectors)] if sectors and not df.empty else df


def sectors() -> list[str]:
    """The GICS sectors of the universe."""
    df = _candidates(None)
    return [] if df.empty else sorted(df["sector"].unique())


def candidate_symbols(sectors: list[str] | None = None) -> list[str]:
    """Tickers of the universe, optionally restricted to the given sectors."""
    df = _candidates(sectors)
    return [] if df.empty else df["ticker"].tolist()


def rank(prices: pd.DataFrame, metric: str, lookback: int, n: int) -> list[str]:
    """Rank a daily-close price frame (columns = tickers) and return the top N.

    Pure function — testable without the network.
    """
    if prices is None or prices.empty:
        return []
    px = prices.copy()
    if isinstance(px, pd.Series):
        px = px.to_frame()
    px = px.apply(pd.to_numeric, errors="coerce").dropna(how="all", axis=1)
    if px.empty:
        return []
    tail = px.tail(max(int(lookback) + 1, 2))
    if metric in ("momentum", "mean_reversion"):
        score = tail.iloc[-1] / tail.iloc[0] - 1.0            # return over window
        ascending = metric == "mean_reversion"
    else:
        score = tail.pct_change().std()                       # realized volatility
        ascending = metric == "low_volatility"
    ranked = score.replace([float("inf"), float("-inf")], pd.NA).dropna()
    ranked = ranked.sort_values(ascending=ascending)
    return [str(t) for t in ranked.head(int(n)).index]


def select(sectors: list[str] | None, metric: str, lookback_days: int = 21,
           n: int = 10) -> list[str]:
    """Resolve the HFT universe: filter by sector, rank by ``metric``, pick N."""
    if metric in FUNDAMENTAL:
        column, ascending = FUNDAMENTAL[metric]
        df = _candidates(sectors)
        if df.empty:
            return []
        ranked = df.dropna(subset=[column]).sort_values(column, ascending=ascending)
        return ranked["ticker"].head(int(n)).tolist()
    syms = candidate_symbols(sectors)
    if not syms:
        return []
    # Lazy import so this module stays importable without the data stack.
    from ..core.data_providers import get_market_data
    # 120 trading days, the longest lookback offered, do not fit in 3 months.
    period = "3mo" if lookback_days <= 55 else "1y"
    prices = get_market_data().history(syms, period=period, interval="1d")
    return rank(prices, metric, lookback_days, n)
