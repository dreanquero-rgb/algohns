"""US-listed companies with measured size, risk and value figures.

The universe is the S&P 500 plus a few large foreign companies listed in New
York, all tradable on Alpaca. For each one:

* ``market_cap`` (USD), ``pe`` and ``dividend_yield`` come from Yahoo's quote;
* ``volatility`` is the annualised deviation of daily returns over one year;
* ``beta`` is the slope of weekly returns on the S&P 500 over two years.

The figures ship in ``company_fundamentals.csv`` so screening works offline.
:func:`refresh` downloads them again (about half a minute) into the cache, and
the newer of the two files is used. ``python -m algohns.modules.fundamentals``
rewrites the bundled file.
"""
from __future__ import annotations

import logging
from datetime import date
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from ..config import get_settings
from ..core.data_providers import download_close, yahoo_quotes
from .reference_data import sp500_constituents

log = logging.getLogger(__name__)

BUNDLED = get_settings().data_dir / "company_fundamentals.csv"
CACHED = get_settings().cache_dir / "company_fundamentals.csv"
MARKET = "^GSPC"
COLUMNS = ["ticker", "name", "sector", "country", "market_cap", "beta",
           "volatility", "dividend_yield", "pe", "as_of"]

# Large companies listed in New York but outside the S&P 500: sector, country.
FOREIGN_LISTINGS = {
    "ASML": ("ASML Holding", "Information Technology", "NL"),
    "TSM": ("Taiwan Semiconductor", "Information Technology", "TW"),
    "TM": ("Toyota Motor", "Consumer Discretionary", "JP"),
    "SHEL": ("Shell", "Energy", "GB"),
    "EQNR": ("Equinor", "Energy", "NO"),
    "BHP": ("BHP Group", "Materials", "AU"),
    "RIO": ("Rio Tinto", "Materials", "GB"),
    "SQM": ("Sociedad Quimica y Minera", "Materials", "CL"),
    "NVO": ("Novo Nordisk", "Health Care", "DK"),
    "NVS": ("Novartis", "Health Care", "CH"),
    "SAP": ("SAP", "Information Technology", "DE"),
    "RACE": ("Ferrari", "Consumer Discretionary", "IT"),
}
_HQ_COUNTRY = {"Ireland": "IE", "United Kingdom": "GB", "Switzerland": "CH",
               "Bermuda": "BM", "Netherlands": "NL", "Canada": "CA"}


def members() -> pd.DataFrame:
    """ticker, name, sector, country of every company in the universe."""
    sp = sp500_constituents()
    rows = [
        (r["Symbol"], r["Security"], r["GICS Sector"],
         _HQ_COUNTRY.get(str(r["Headquarters Location"]).rsplit(",", 1)[-1].strip(), "US"))
        for _, r in sp.iterrows()
    ]
    rows += [(t, *v) for t, v in FOREIGN_LISTINGS.items() if t not in set(sp["Symbol"])]
    return pd.DataFrame(rows, columns=COLUMNS[:4])


def risk_table(close: pd.DataFrame, market: str = MARKET) -> pd.DataFrame:
    """Volatility (1y daily) and beta (2y weekly) of every column of ``close``.

    A stock with less than half of the window gets no figure: a short history
    would look calmer or wilder than it is.
    """
    daily = close.pct_change(fill_method=None).tail(252)
    vol = daily.std() * np.sqrt(252)
    vol[daily.count() < 126] = np.nan
    weekly = close.resample("W-FRI").last().pct_change(fill_method=None).tail(104)
    m = weekly[market]
    beta = weekly.apply(lambda s: s.cov(m)) / m.var()
    beta[weekly.count() < 52] = np.nan
    return pd.DataFrame({"volatility": vol, "beta": beta}).drop(index=market)


def download() -> pd.DataFrame:
    """The whole table from Yahoo. Raises when too much of it is missing."""
    base = members()
    tickers = base["ticker"].tolist()
    quotes = yahoo_quotes(tickers)
    risk = risk_table(download_close([*tickers, MARKET], period="2y", interval="1d"))

    def field(key: str, scale: float = 1.0) -> list[float]:
        return [scale * float(quotes.get(t, {}).get(key) or np.nan) for t in tickers]

    out = base.assign(
        market_cap=field("marketCap"), pe=field("trailingPE"),
        dividend_yield=np.nan_to_num(field("dividendYield", 0.01)),
        as_of=date.today().isoformat(),
    ).merge(risk, left_on="ticker", right_index=True, how="left")
    out = out.dropna(subset=["market_cap", "volatility", "beta"])
    if len(out) < 0.8 * len(base):
        raise RuntimeError(f"Yahoo returned only {len(out)} of {len(base)} companies")
    return (out[COLUMNS].sort_values("market_cap", ascending=False)
            .round({"beta": 3, "volatility": 4, "dividend_yield": 4, "pe": 2})
            .reset_index(drop=True))


def _read(path: Path) -> pd.DataFrame:
    try:
        # keep_default_na would read a ticker such as "NA" as missing.
        df = pd.read_csv(path, keep_default_na=False, na_values=[""])
        return df if set(COLUMNS) <= set(df.columns) else pd.DataFrame()
    except (OSError, ValueError):
        return pd.DataFrame()


def as_of(df: pd.DataFrame) -> date | None:
    return date.fromisoformat(str(df["as_of"].iloc[0])) if len(df) else None


@lru_cache(maxsize=1)
def universe() -> pd.DataFrame:
    """The table in use: the refreshed one when it is newer than the bundled."""
    bundled, cached = _read(BUNDLED), _read(CACHED)
    newer = (as_of(cached) or date.min) > (as_of(bundled) or date.min)
    return cached if newer else bundled


def refresh() -> pd.DataFrame:
    """Download the table again, keep it in the cache and use it from now on."""
    df = download()
    df.to_csv(CACHED, index=False)
    universe.cache_clear()
    return universe()


def refresh_if_older_than(days: int) -> pd.DataFrame:
    """:func:`refresh` when the table is stale; the old one if that fails."""
    current = universe()
    day = as_of(current)
    if day is None or (date.today() - day).days > days:
        try:
            return refresh()
        except Exception as exc:  # noqa: BLE001 - yesterday's figures still work
            log.warning("fundamentals not refreshed: %s", exc)
    return current


if __name__ == "__main__":
    table = download()
    table.to_csv(BUNDLED, index=False)
    print(f"{len(table)} companies written to {BUNDLED}")
