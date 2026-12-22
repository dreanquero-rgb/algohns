"""Real sovereign bonds: the registry every page prices from.

``algohns/data/sovereign_bonds.csv`` holds real government bonds of 18
countries: ISIN, coupon, coupon frequency, maturity, currency, closing price
and yield. Prices are the closes of the date in ``as_of`` (source Bigdata.com).
The platform's own ICMA engine reproduces the source yield from the price to
about 0.1bp on average, which is the check that the terms are right (see
``tests/test_sovereign_bonds.py``).

``tenor`` marks the bond that stands for the 2 / 5 / 10 / 30 year point of its
country's curve. Brazil and Turkey have no fixed-rate bond near 30 years, so
they have no 30y point: the registry never invents an instrument.

One file, three users: the Trading Simulation trades these ISINs, the Global
government curves are fitted through them, and the bond screener lists them.
Live feeds (Yahoo Finance, Interactive Brokers) then move the levels from here.
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

REGISTRY_PATH = Path(__file__).resolve().parents[1] / "data" / "sovereign_bonds.csv"
SOURCE = "Bigdata.com"

#: Curve points, in years. A country may miss one (see the module docstring).
TENORS: tuple[int, ...] = (2, 5, 10, 30)


# ---------------------------------------------------------------------------
# Bond maths (closed form: the live desk reprices every bond several times a
# second, so no cash-flow loops here; the full engine is modules/bond_engine)
# ---------------------------------------------------------------------------
def price_from_yield(
    coupon_rate: float, ttm_years: float, ytm: float,
    freq: int = 1, face: float = 100.0,
) -> float:
    """Clean price per 100 face of a fixed-coupon bond at yield ``ytm``.

    ICMA convention: ``n`` coupons are left, the first one ``w`` periods away,
    discounted at ``ytm / freq`` per period; accrued interest is taken off.
    With a whole number of periods this is the textbook annuity formula.
    Handles negative yields and the zero-yield limit.
    """
    periods = max(ttm_years * freq, 1e-9)
    n = max(1, math.ceil(periods - 1e-9))
    w = periods - (n - 1)                     # periods to the next coupon
    cpn = face * coupon_rate / freq
    r = ytm / freq
    accrued = cpn * (1.0 - w)
    if abs(r) < 1e-12:
        return cpn * n + face - accrued
    disc = (1.0 + r) ** (-n)
    dirty = (cpn * (1.0 - disc) / r + face * disc) * (1.0 + r) ** (1.0 - w)
    return dirty - accrued


def price_dv01(
    coupon_rate: float, ttm_years: float, ytm: float,
    freq: int = 1, face: float = 100.0,
) -> float:
    """Price change (points per 100 face) for a **1bp fall** in yield."""
    up = price_from_yield(coupon_rate, ttm_years, ytm + 1e-4, freq, face)
    dn = price_from_yield(coupon_rate, ttm_years, ytm - 1e-4, freq, face)
    return (dn - up) / 2.0


def yield_from_price(
    coupon_rate: float, ttm_years: float, clean_price: float,
    freq: int = 1, face: float = 100.0,
) -> float | None:
    """Yield (decimal) at ``clean_price``, or ``None`` when there is no solution."""
    if not clean_price or clean_price <= 0 or ttm_years <= 0:
        return None
    lo, hi = -0.05, 2.0
    f_lo = price_from_yield(coupon_rate, ttm_years, lo, freq, face) - clean_price
    f_hi = price_from_yield(coupon_rate, ttm_years, hi, freq, face) - clean_price
    if f_lo < 0 or f_hi > 0:                  # price outside any sane yield
        return None
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if price_from_yield(coupon_rate, ttm_years, mid, freq, face) > clean_price:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-10:
            break
    return (lo + hi) / 2.0


def _month_back(d: date, months: int) -> date:
    """``d`` minus ``months``, keeping end-of-month dates sensible."""
    y, m = divmod(d.year * 12 + d.month - 1 - months, 12)
    m += 1
    last = [31, 29 if y % 4 == 0 and (y % 100 or y % 400 == 0) else 28,
            31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return date(y, m, min(d.day, last))


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SovereignBond:
    """One real government bond and its last archived close."""

    isin: str
    country: str
    name: str
    currency: str
    coupon: float            # annual, percent
    freq: int                # coupons per year
    maturity: date
    price: float             # clean close at ``as_of``, per 100 face
    yield_pct: float         # yield at ``as_of``, percent
    tenor: int | None        # curve point this bond stands for, if any
    as_of: date

    def years(self, on: date) -> float:
        """Calendar years to maturity (for charts and curve interpolation)."""
        return (self.maturity - on).days / 365.25

    def coupon_years(self, on: date) -> float:
        """Years to maturity measured in coupon periods (ICMA), for pricing."""
        step = 12 // self.freq
        n = 0
        while _month_back(self.maturity, step * (n + 1)) > on:
            n += 1
        nxt = _month_back(self.maturity, step * n)        # next coupon date
        prv = _month_back(self.maturity, step * (n + 1))  # previous one
        w = (nxt - on).days / max(1, (nxt - prv).days)
        return (n + w) / self.freq

    def price_at(self, yield_pct: float, on: date) -> float:
        """Clean price at ``yield_pct`` (percent) for settlement ``on``."""
        return price_from_yield(self.coupon / 100.0, self.coupon_years(on),
                                yield_pct / 100.0, self.freq)

    def yield_at(self, clean_price: float, on: date) -> float | None:
        """Yield in percent at ``clean_price`` for settlement ``on``."""
        y = yield_from_price(self.coupon / 100.0, self.coupon_years(on),
                             clean_price, self.freq)
        return None if y is None else y * 100.0


def read_registry(path: Path | str) -> tuple[SovereignBond, ...]:
    """Parse a registry CSV into bonds, sorted by country then maturity."""
    out: list[SovereignBond] = []
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            out.append(SovereignBond(
                isin=r["isin"].strip(), country=r["country"].strip(),
                name=r["name"].strip(), currency=r["currency"].strip(),
                coupon=float(r["coupon_pct"]), freq=int(r["freq"]),
                maturity=date.fromisoformat(r["maturity"]),
                price=float(r["price"]), yield_pct=float(r["yield_pct"]),
                tenor=int(r["tenor"]) if r["tenor"].strip() else None,
                as_of=date.fromisoformat(r["as_of"]),
            ))
    return tuple(sorted(out, key=lambda b: (b.country, b.maturity)))


@lru_cache(maxsize=1)
def registry() -> tuple[SovereignBond, ...]:
    """Every bond in the bundled registry."""
    return read_registry(REGISTRY_PATH)


@lru_cache(maxsize=1)
def _by_isin() -> dict[str, SovereignBond]:
    return {b.isin: b for b in registry()}


def get_bond(isin: str) -> SovereignBond | None:
    """The bond with this ISIN, or ``None``."""
    return _by_isin().get(isin)


def country_bonds(code: str) -> tuple[SovereignBond, ...]:
    """All bonds of one country, shortest first."""
    return tuple(b for b in registry() if b.country == code)


def benchmarks(code: str) -> dict[int, SovereignBond]:
    """The bond behind each curve point of one country."""
    return {b.tenor: b for b in sorted(
        (b for b in country_bonds(code) if b.tenor), key=lambda b: b.tenor)}


def benchmark_curve(code: str) -> dict[int, float]:
    """Archived yield (percent) at each curve point of one country."""
    return {t: b.yield_pct for t, b in benchmarks(code).items()}


@lru_cache(maxsize=1)
def registry_date() -> date:
    """The closing date most of the registry was quoted at."""
    days = [b.as_of for b in registry()]
    return max(set(days), key=days.count)


def curve_weights(code: str, bond: SovereignBond, on: date) -> dict[int, float]:
    """How much each curve point drives ``bond`` (linear in maturity).

    A benchmark loads 1.0 on its own point; a bond between two benchmarks loads
    on both; one outside the range follows the nearest end.
    """
    pts = [(b.years(on), t) for t, b in benchmarks(code).items()]
    pts.sort()
    x = bond.years(on)
    if not pts:
        return {}
    if x <= pts[0][0]:
        return {pts[0][1]: 1.0}
    if x >= pts[-1][0]:
        return {pts[-1][1]: 1.0}
    for (x0, t0), (x1, t1) in zip(pts, pts[1:]):
        if x0 <= x <= x1:
            w = (x - x0) / (x1 - x0) if x1 > x0 else 0.0
            return {t: v for t, v in ((t0, 1.0 - w), (t1, w)) if v > 1e-12}
    return {pts[-1][1]: 1.0}


# ---------------------------------------------------------------------------
# Marking the registry to a live curve
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BondMark:
    """A bond valued now: archived close moved by the live market."""

    bond: SovereignBond
    yield_pct: float
    price: float
    source: str              # "IBKR", "LIVE", "ETF", ... or "SEED"


def mark_registry(
    levels: dict[str, dict[int, float]] | None = None,
    sources: dict[str, str] | None = None,
    bond_yields: dict[str, float] | None = None,
    *, on: date | None = None, codes: list[str] | None = None,
) -> list[BondMark]:
    """Value every bond at live curve levels (percent).

    A direct quote for the ISIN (``bond_yields``, from IBKR) wins; otherwise the
    bond's archived yield moves by the live shift of its part of the curve.
    With no arguments this returns the archived closes, labelled ``SEED``.
    """
    levels, sources = levels or {}, sources or {}
    bond_yields = bond_yields or {}
    out: list[BondMark] = []
    for b in registry():
        if codes is not None and b.country not in codes:
            continue
        settle = on or b.as_of
        if b.maturity <= settle:
            continue
        direct = bond_yields.get(b.isin)
        if direct is not None and math.isfinite(direct):
            out.append(BondMark(b, direct, b.price_at(direct, settle), "IBKR"))
            continue
        now = levels.get(b.country)
        if not now:
            y, src = b.yield_pct, "SEED"
        else:
            seed = benchmark_curve(b.country)
            y = b.yield_pct + sum(
                w * (now[t] - seed[t])
                for t, w in curve_weights(b.country, b, b.as_of).items()
                if t in now)
            src = sources.get(b.country, "SEED")
        price = b.price if (settle == b.as_of and y == b.yield_pct) \
            else b.price_at(y, settle)
        out.append(BondMark(b, y, price, src))
    return out


__all__ = [
    "REGISTRY_PATH", "SOURCE", "TENORS", "price_from_yield", "price_dv01",
    "yield_from_price", "SovereignBond", "read_registry", "registry",
    "get_bond", "country_bonds", "benchmarks", "benchmark_curve",
    "registry_date", "curve_weights", "BondMark", "mark_registry",
]
