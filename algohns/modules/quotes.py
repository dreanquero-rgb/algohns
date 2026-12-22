"""Latest price of stocks and ETFs, from Yahoo Finance.

Every page that shows or trades a stock asks here. The quote carries bid, ask
and the time of the price; when Yahoo's quote service refuses, the last
15-minute bar answers instead (without bid and ask). Government bonds have their
own feed, :mod:`algohns.modules.market_feed`.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class StockQuote:
    """Latest price of a stock or ETF and where it came from."""

    symbol: str
    price: float
    prev_close: float | None
    source: str                  # "Yahoo"
    ts: float | None             # epoch seconds of the price
    bid: float | None = None
    ask: float | None = None

    @property
    def change_pct(self) -> float | None:
        if not self.prev_close:
            return None
        return (self.price / self.prev_close - 1.0) * 100.0


_YAHOO_TTL_S = 45.0
_yahoo_cache: dict[str, tuple[float, StockQuote | None]] = {}


def quote_from_row(symbol: str, row: dict) -> StockQuote | None:
    """A quote from one Yahoo record, or None when it carries no price."""
    price = row.get("regularMarketPrice")
    if not price:
        return None
    return StockQuote(
        symbol=symbol, price=float(price),
        prev_close=row.get("regularMarketPreviousClose") or None,
        source="Yahoo", ts=row.get("regularMarketTime"),
        bid=row.get("bid") or None, ask=row.get("ask") or None)


def quotes_from_bars(close, symbols: Iterable[str]) -> dict[str, StockQuote]:
    """Last price and previous-session close from a frame of intraday closes."""
    out: dict[str, StockQuote] = {}
    for sym in symbols:
        if sym not in close:
            continue
        s = close[sym].dropna()
        if s.empty:
            continue
        last_day = s.index[-1].date()
        before = s[[d.date() < last_day for d in s.index]]
        out[sym] = StockQuote(
            symbol=sym, price=float(s.iloc[-1]),
            prev_close=float(before.iloc[-1]) if len(before) else None,
            source="Yahoo", ts=s.index[-1].timestamp())
    return out


def _fetch_yahoo(symbols: list[str]) -> dict[str, StockQuote | None]:
    """Yahoo's quote records (with bid and ask), or its 15-minute bars.

    The quote service needs a session token that Yahoo hands out sparingly; the
    chart service does not, so it answers when the first one refuses.
    """
    from ..core.data_providers import download_close, yahoo_quotes

    try:
        rows = yahoo_quotes(symbols)
    except Exception as exc:  # noqa: BLE001 - rate limited or offline
        log.info("Yahoo quotes refused, using bars: %s", exc)
        return quotes_from_bars(
            download_close(symbols, period="5d", interval="15m"), symbols)
    return {s: quote_from_row(s, row) for s, row in rows.items()}


def _yahoo_quotes(symbols: list[str]) -> dict[str, StockQuote]:
    """Batched Yahoo quotes, remembered for a few seconds."""

    now = time.time()
    missing = [s for s in symbols
               if s not in _yahoo_cache or now - _yahoo_cache[s][0] > _YAHOO_TTL_S]
    if missing:
        try:
            got = _fetch_yahoo(missing)
        except Exception:  # noqa: BLE001 - network is best effort
            got = {}
        for s in missing:
            _yahoo_cache[s] = (now, got.get(s))
    return {s: q for s in symbols if (q := _yahoo_cache[s][1]) is not None}


def stock_quotes(symbols: Iterable[str]) -> dict[str, StockQuote]:
    """Latest quote for each symbol; symbols nobody prices are left out."""
    syms = list(dict.fromkeys(s.strip().upper() for s in symbols if s and s.strip()))
    return _yahoo_quotes(syms)


__all__ = ["StockQuote", "stock_quotes", "quote_from_row", "quotes_from_bars"]
