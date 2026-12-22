"""Price history for every module, from Yahoo Finance.

Results are cached on disk to keep the dashboard snappy and avoid hammering the
providers. How long a cached result stays valid depends on the bar size: minute
bars go stale in under a minute, daily bars are fine for half an hour. For the
latest price of an instrument use :mod:`algohns.modules.quotes` instead.
"""
from __future__ import annotations

import hashlib
import re
import time
from functools import lru_cache
from pathlib import Path

import pandas as pd

from ..config import get_settings
from .utils import lazy_import, require

_yf = lazy_import("yfinance", pip_name="yfinance", reason="download market prices")

#: How long a cached download stays valid, by bar size (seconds).
_CACHE_TTL_SECONDS = {"1m": 45, "2m": 90, "5m": 120, "15m": 300, "30m": 300,
                      "60m": 600, "90m": 600, "1h": 600}
_DEFAULT_TTL_SECONDS = 60 * 30


def cache_ttl(interval: str) -> int:
    """Seconds a cached download at this bar size may be reused."""
    return _CACHE_TTL_SECONDS.get(interval, _DEFAULT_TTL_SECONDS)


def yahoo_symbol(ticker: str) -> str:
    """Yahoo's spelling: US share classes use a dash (BRK.B -> BRK-B).

    Only ``.A`` and ``.B`` are touched: other one-letter suffixes are exchanges
    (``VOD.L`` is London, ``AIR.F`` Frankfurt).
    """
    t = ticker.strip().upper()
    return t.replace(".", "-") if re.fullmatch(r"[A-Z]{1,5}\.[AB]", t) else t


def download_close(tickers: list[str], *, period: str, interval: str,
                   auto_adjust: bool = True, start: str | None = None) -> pd.DataFrame:
    """Close prices straight from Yahoo, columns spelled as in ``tickers``.

    ``start`` (YYYY-MM-DD) replaces ``period`` when given.
    """
    yf = require(_yf)
    names = {yahoo_symbol(t): t for t in tickers}
    raw = yf.download(
        tickers=list(names), interval=interval,
        **({"start": start} if start else {"period": period}),
        auto_adjust=auto_adjust, progress=False, group_by="column", threads=True,
    )
    return MarketData._extract_close(raw, list(names)).rename(columns=names)



def yahoo_quotes(tickers: list[str]) -> dict[str, dict]:
    """Yahoo's quote record (price, bid, ask, market cap, ...) per ticker.

    One request covers 200 symbols. Symbols Yahoo does not know are left out.
    """
    require(_yf)
    from yfinance.data import YfData       # carries the cookie and crumb

    names = {yahoo_symbol(t): t for t in tickers}
    symbols, out = list(names), {}
    for i in range(0, len(symbols), 200):
        resp = YfData().get("https://query1.finance.yahoo.com/v7/finance/quote",
                            params={"symbols": ",".join(symbols[i:i + 200])})
        resp.raise_for_status()
        for row in resp.json()["quoteResponse"]["result"]:
            if row.get("symbol") in names:
                out[names[row["symbol"]]] = row
    return out


class MarketData:
    """Price history with a simple parquet disk cache."""

    def __init__(self, cache_dir: Path | None = None) -> None:
        settings = get_settings()
        self.cache_dir = cache_dir or settings.cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        # Expired entries are never read again; drop them so that a machine
        # running for months does not fill its disk.
        for old in self.cache_dir.glob("px_*.parquet"):
            if time.time() - old.stat().st_mtime > 86_400:
                old.unlink(missing_ok=True)

    # ------------------------------------------------------------------ cache
    def _cache_path(self, key: str) -> Path:
        digest = hashlib.sha1(key.encode()).hexdigest()[:16]
        return self.cache_dir / f"px_{digest}.parquet"

    def _read_cache(self, path: Path, ttl: int = _DEFAULT_TTL_SECONDS) -> pd.DataFrame | None:
        if not path.exists():
            return None
        if time.time() - path.stat().st_mtime > ttl:
            return None
        try:
            return pd.read_parquet(path)
        except Exception:  # noqa: BLE001
            return None

    def _write_cache(self, path: Path, df: pd.DataFrame) -> None:
        if df.empty:                 # a failed download must be retried, not kept
            return
        try:
            df.to_parquet(path)
        except Exception:  # noqa: BLE001 - parquet engine may be missing; ignore
            pass

    # ----------------------------------------------------------------- prices
    @staticmethod
    def _normalize(tickers: str | list[str]) -> list[str]:
        if isinstance(tickers, str):
            return [t.strip().upper() for t in tickers.replace(",", " ").split() if t.strip()]
        return [str(t).strip().upper() for t in tickers if str(t).strip()]

    def history(
        self,
        tickers: str | list[str],
        period: str = "5y",
        interval: str = "1d",
        auto_adjust: bool = True,
        start: str | None = None,
    ) -> pd.DataFrame:
        """Return adjusted close prices as a DataFrame (columns = tickers).

        ``start`` (YYYY-MM-DD) asks for everything since that day instead of a
        ``period``; many US stocks go back to the 1980s.
        """
        tickers = self._normalize(tickers)
        key = f"{'|'.join(sorted(tickers))}:{start or period}:{interval}:{auto_adjust}"
        path = self._cache_path(key)
        cached = self._read_cache(path, cache_ttl(interval))
        if cached is not None:
            return cached

        prices = download_close(tickers, period=period, interval=interval,
                                auto_adjust=auto_adjust, start=start)
        prices = prices.dropna(how="all").ffill().dropna(how="all")
        self._write_cache(path, prices)
        return prices

    @staticmethod
    def _extract_close(raw: pd.DataFrame, tickers: list[str]) -> pd.DataFrame:
        if raw is None or raw.empty:
            return pd.DataFrame()
        if isinstance(raw.columns, pd.MultiIndex):
            field = "Close" if "Close" in raw.columns.get_level_values(0) else raw.columns.levels[0][0]
            close = raw[field]
        else:
            # Single ticker download -> flat columns.
            close = raw[["Close"]] if "Close" in raw.columns else raw
            if len(tickers) == 1:
                close.columns = tickers
        return close


@lru_cache(maxsize=1)
def get_market_data() -> MarketData:
    """Shared MarketData instance (cached)."""
    return MarketData()
