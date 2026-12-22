"""One place to ask for a price: Interactive Brokers, then Yahoo, then archive.

Every page reads quotes from here, so the order of preference is decided once:

1. **IBKR** when a Gateway is configured and has a quote for the instrument;
2. **Yahoo Finance** otherwise (delayed about 15 minutes);
3. the **archived close** of the bond registry when neither answers.

Whatever is returned says which of the three it was. Bonds and stocks share the
same rule; bonds go through :class:`LiveMarket`, which has the same interface as
the Yahoo feed, so the Trading Simulation follows it without knowing about IBKR.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, timedelta

from ..config import get_settings
from . import sovereign_bonds as sb
from .ibkr_feed import IbkrFeed
from .market_feed import FeedSnapshot, YahooRatesFeed, shared_feed

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Bonds
# ---------------------------------------------------------------------------
def overlay_ibkr(snap: FeedSnapshot, quotes: dict, today: date) -> FeedSnapshot:
    """``snap`` with every benchmark IBKR quotes directly put on that quote.

    The yield is computed from the quoted price with the bond's own terms. A
    quote far from where the market already is (a price in another unit, a stale
    line) is ignored rather than trusted.
    """
    now = {c: dict(v) for c, v in snap.now.items()}
    prev = {c: dict(v) for c, v in snap.prev_close.items()}
    source, direct = dict(snap.source), {}
    newest = snap.data_time
    for key, q in quotes.items():
        bond = sb.get_bond(key)
        if bond is None or q.price is None:
            continue
        y = bond.yield_at(q.price, today)
        level = now.get(bond.country, {}).get(bond.tenor, bond.yield_pct)
        if y is None or abs(y - level) > max(1.0, 0.15 * abs(level)):
            continue
        direct[bond.isin] = y
        if bond.tenor:
            now.setdefault(bond.country, {})[bond.tenor] = y
            if q.close:
                before = bond.yield_at(q.close, today - timedelta(days=1))
                if before is not None:
                    prev.setdefault(bond.country, {})[bond.tenor] = before
            source[bond.country] = "IBKR"
            newest = max(newest or 0.0, q.ts)
    return replace(snap, now=now, prev_close=prev, source=source,
                   bond_yields=direct, data_time=newest)


class LiveMarket:
    """Yahoo levels with IBKR quotes on top, in the shape of the Yahoo feed."""

    def __init__(self, yahoo: YahooRatesFeed, ibkr: IbkrFeed | None = None) -> None:
        self.yahoo, self.ibkr = yahoo, ibkr
        self._key: tuple | None = None
        self._snap: FeedSnapshot | None = None
        self._lock = threading.Lock()

    def latest(self) -> FeedSnapshot | None:
        """The newest state of the market, or None before any data arrived."""
        base = self.yahoo.latest()
        if self.ibkr is None:
            return base
        key = (base.version if base else None, self.ibkr.version, date.today())
        with self._lock:
            if key != self._key:
                quotes = self.ibkr.quotes()
                if base is None and quotes:      # IBKR answered before Yahoo
                    seed = self.yahoo.seed.curves
                    base = FeedSnapshot(
                        version=0, fetched_at=time.time(), data_time=None,
                        now=seed, prev_close={},
                        source={c: "SEED" for c in seed})
                self._snap = None if base is None else replace(
                    overlay_ibkr(base, quotes, date.today()), version=key)
                self._key = key
            return self._snap

    def refresh_now(self) -> None:
        self.yahoo.refresh_now()

    def status(self) -> dict:
        """Yahoo's status, plus IBKR's under ``ibkr`` (None when not set up)."""
        return {**self.yahoo.status(),
                "ibkr": self.ibkr.status() if self.ibkr else None}

    def bond_marks(self, codes: list[str] | None = None) -> list[sb.BondMark]:
        """Every registry bond valued at the current market."""
        snap = self.latest()
        if snap is None:
            return sb.mark_registry(codes=codes)
        return sb.mark_registry(snap.now, snap.source, snap.bond_yields,
                                on=max(date.today(), sb.registry_date()),
                                codes=codes)


_market: LiveMarket | None = None
_market_lock = threading.Lock()


def live_market() -> LiveMarket:
    """The one live market of this server process, started on first use."""
    global _market
    with _market_lock:
        if _market is None:
            s = get_settings()
            ibkr = (IbkrFeed(s.ibkr_host, s.ibkr_port, s.ibkr_client_id).start()
                    if s.ibkr_configured else None)
            _market = LiveMarket(shared_feed(), ibkr)
        else:
            _market.yahoo.start()                # no-op while it is running
        return _market


# ---------------------------------------------------------------------------
# Stocks and ETFs
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class StockQuote:
    """Latest price of a stock or ETF and where it came from."""

    symbol: str
    price: float
    prev_close: float | None
    source: str                  # "IBKR" | "Yahoo"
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
    out: dict[str, StockQuote] = {}
    ibkr = live_market().ibkr if get_settings().ibkr_configured else None
    if ibkr is not None:
        ibkr.want(syms)
        got = ibkr.quotes()
        for s in syms:
            q = got.get(s)
            if q is not None and q.price is not None:
                out[s] = StockQuote(s, q.price, q.close, "IBKR", q.ts, q.bid, q.ask)
    rest = [s for s in syms if s not in out]
    if rest:
        out |= _yahoo_quotes(rest)
    return out


__all__ = [
    "LiveMarket", "live_market", "overlay_ibkr", "StockQuote", "stock_quotes",
    "quote_from_row", "quotes_from_bars",
]
