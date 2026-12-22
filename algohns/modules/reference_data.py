"""Bundled real reference datasets (work fully offline).

Shipped with the repo so the platform always has genuine data to show, even
where live market APIs are unreachable:

* ``sp500_constituents.csv`` — the real S&P 500 index members with GICS sector,
  sub-industry, headquarters, date added and **SEC CIK**.
* ``spx_monthly_1871.csv``  — S&P 500 index monthly since 1871 with dividends,
  earnings, CPI, long interest rate and PE10.
* ``us10y_monthly.csv``     — US 10-year Treasury yield, monthly since 1953.

Source: the public `datasets/` open-data collection on GitHub. Both monthly
series are averages of daily closes; the months after the end of the files are
computed the same way from Yahoo Finance when a page asks for ``live`` data.
"""
from __future__ import annotations

from functools import lru_cache

import pandas as pd

from ..config import get_settings

_DATA = get_settings().data_dir


@lru_cache(maxsize=1)
def sp500_constituents() -> pd.DataFrame:
    """Real S&P 500 members: Symbol, Security, GICS Sector/Sub-Industry, CIK."""
    path = _DATA / "sp500_constituents.csv"
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path)
    df.columns = [c.strip() for c in df.columns]
    if "CIK" in df.columns:
        df["CIK"] = df["CIK"].astype("Int64")
    return df


def _later_months(last: pd.Timestamp, symbol: str) -> pd.Series:
    """Monthly averages of ``symbol`` for the months after ``last``.

    The current month is the average so far. Empty when Yahoo does not answer.
    """
    from ..core.data_providers import get_market_data

    try:
        first = last + pd.offsets.MonthBegin(1)
        daily = get_market_data().history(symbol, start=first.date().isoformat())
        if daily.empty:
            return pd.Series(dtype=float)
        close = daily.iloc[:, 0]
        close.index = pd.DatetimeIndex(close.index).tz_localize(None)
        monthly = close.resample("MS").mean().round(2)
        return monthly[monthly.index > last]
    except Exception:  # noqa: BLE001 - the bundled months still stand
        return pd.Series(dtype=float)


def spx_history(live: bool = False) -> pd.DataFrame:
    """S&P 500 monthly since 1871 (price, dividend, earnings, CPI, rates, PE10).

    ``live`` adds the months after the end of the file (price only).
    """
    df = _bundled_spx()
    if live and not df.empty:
        extra = _later_months(df.index[-1], "^GSPC").rename("SP500").to_frame()
        df = pd.concat([df, extra.reindex(columns=df.columns)]) if len(extra) else df
    return df


@lru_cache(maxsize=1)
def _bundled_spx() -> pd.DataFrame:
    path = _DATA / "spx_monthly_1871.csv"
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path, parse_dates=["Date"]).set_index("Date").sort_index()
    df = df.apply(pd.to_numeric, errors="coerce")
    # Rows past the last real observation carry zeros in the derived columns.
    return df[df["SP500"] > 0]


def us10y(live: bool = False) -> pd.Series:
    """US 10-year Treasury yield, monthly since 1953 (percent).

    ``live`` adds the months after the end of the file.
    """
    s = _bundled_us10y()
    if live and not s.empty:
        extra = _later_months(s.index[-1], "^TNX")
        s = pd.concat([s, extra]).rename(s.name) if len(extra) else s
    return s


@lru_cache(maxsize=1)
def _bundled_us10y() -> pd.Series:
    path = _DATA / "us10y_monthly.csv"
    if not path.exists():
        return pd.Series(dtype=float)
    df = pd.read_csv(path, parse_dates=["Date"]).set_index("Date").sort_index()
    return pd.to_numeric(df["Rate"], errors="coerce").dropna().rename("US 10Y yield %")


def available() -> dict[str, str]:
    """What the repository ships, as (label, size) for the home page."""
    from . import fundamentals, sovereign_bonds

    spx, y10 = spx_history(), us10y()
    companies = fundamentals.universe()
    return {
        "Government bonds": f"{len(sovereign_bonds.registry()):,}",
        "Companies": f"{len(companies):,}",
        "S&P 500 history": f"{len(spx):,} months" if len(spx) else "missing",
        "US 10-year yield": f"{len(y10):,} months" if len(y10) else "missing",
    }
