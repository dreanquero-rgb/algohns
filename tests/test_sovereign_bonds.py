"""The real-bond registry: terms must be right, because everything prices off it.

The strongest check available offline: the source publishes both a price and a
yield for every bond, so recomputing one from the other catches a wrong coupon,
frequency or maturity.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from algohns.modules import sovereign_bonds as sb
from algohns.modules.bond_engine import Bond, BondEngine

BONDS = sb.registry()


def _luhn_ok(isin: str) -> bool:
    digits = "".join(str(int(c, 36)) for c in isin)
    total = 0
    for i, d in enumerate(reversed(digits)):
        n = int(d) * (2 if i % 2 else 1)
        total += n // 10 + n % 10
    return total % 10 == 0


def test_isins_are_unique_and_valid():
    assert len({b.isin for b in BONDS}) == len(BONDS) >= 150
    assert [b.isin for b in BONDS if not _luhn_ok(b.isin)] == []


@pytest.mark.parametrize("bond", BONDS, ids=lambda b: b.isin)
def test_price_and_yield_agree(bond):
    # Turkish bonds use a local day count at 35% yields: allow them more room.
    tol_bp = 6.0 if bond.country == "TR" else 2.0
    y = bond.yield_at(bond.price, bond.as_of)
    assert abs(y - bond.yield_pct) * 100 < tol_bp, bond.name


def test_fast_formula_matches_the_full_engine():
    engine = BondEngine()
    for b in BONDS[::7]:
        full = engine.analyse(Bond(100, b.coupon / 100, b.freq, date(1990, 1, 1),
                                   b.maturity, b.as_of, b.price))
        assert b.yield_at(b.price, b.as_of) == pytest.approx(
            full.ytm_gross * 100, abs=0.005), b.name


def test_benchmarks_cover_the_curve_in_order():
    for code in {b.country for b in BONDS}:
        bm = sb.benchmarks(code)
        assert {2, 5, 10} <= set(bm), code
        years = [bm[t].years(sb.registry_date()) for t in bm]
        assert years == sorted(years)
    assert 30 not in sb.benchmarks("BR") and 30 not in sb.benchmarks("TR")


def test_yield_solver_round_trip_and_bad_input():
    b = sb.get_bond("DE0001135275")
    on = b.as_of + timedelta(days=45)
    assert b.yield_at(b.price_at(3.7, on), on) == pytest.approx(3.7, abs=1e-6)
    assert sb.yield_from_price(0.04, 10, 0.0) is None
    assert sb.yield_from_price(0.04, 10, 5000.0) is None
    assert sb.get_bond("XX0000000000") is None


def test_coupon_years_counts_real_coupon_dates():
    b = sb.get_bond("IT0005729931")               # semi-annual, 1 Oct 2036
    assert b.coupon_years(date(2026, 10, 1)) == pytest.approx(10.0)
    assert b.coupon_years(date(2027, 4, 1)) == pytest.approx(9.5)
    eom = sb.get_bond("ES0000012I32")             # annual, 31 Oct 2031
    assert eom.coupon_years(date(2030, 10, 31)) == pytest.approx(1.0)


def test_marks_without_market_are_the_archived_closes():
    marks = sb.mark_registry()
    assert len(marks) == len(BONDS)
    assert all(m.price == m.bond.price and m.source == "SEED" for m in marks)


def test_marks_follow_the_curve_and_direct_quotes_win():
    seed = sb.benchmark_curve("IT")
    up = {"IT": {t: y + 0.10 for t, y in seed.items()}}
    isin = "IT0005668238"
    marks = {m.bond.isin: m for m in sb.mark_registry(
        up, {"IT": "ETF"}, {isin: 5.0}, on=sb.registry_date(), codes=["IT"])}
    other = marks["IT0005584849"]
    assert other.source == "ETF"
    assert other.yield_pct - other.bond.yield_pct == pytest.approx(0.10)
    assert other.price < other.bond.price
    assert marks[isin].source == "IBKR" and marks[isin].yield_pct == 5.0
