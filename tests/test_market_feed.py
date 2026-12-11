"""Offline tests for the real-market feed and the world's live anchoring.

No network: the pure functions in :mod:`algohns.modules.market_feed` take
plain dicts of prices, so a few hand-made prices exercise the whole mapping
(US yields, Bund ETFs, risk-driven spreads, EM currencies) and the way the
world snaps onto real levels.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from algohns.modules import market_feed as mf
from algohns.modules import rate_world as rw

SEED = mf.load_seed_curves()


def _ref_prices() -> dict[str, float]:
    """Prices at the seed date (values only need to be self-consistent)."""
    ref = {"^IRX": 4.215, "^FVX": 4.919, "^TNX": 5.076, "^TYX": 5.425,
           "^STOXX50E": 6200.0, "^VIX": 18.0}
    for tk, _ in mf.BUND_ETF.values():
        ref[tk] = 100.0
    for tk, _ in mf.SINGLE_ETF.values():
        ref[tk] = 100.0
    for tk, *_ in mf.EM_FX.values():
        ref[tk] = 10.0
    return ref


# --------------------------------------------------------------- seed data
def test_seed_csv_matches_world_universe():
    # The world's base curves and the documented seed file must not drift apart.
    for spec in rw.UNIVERSE:
        assert SEED.curves[spec.code] == pytest.approx(spec.base_curve()), spec.code
        assert set(SEED.refs[spec.code]) == set(rw.TENORS)
    assert SEED.as_of.isoformat() == "2026-12-02"


# --------------------------------------------------------------- pure maths
def test_ns_2y_interpolates_between_bill_and_5y():
    y2 = mf.ns_2y({0.25: 4.2, 5.0: 4.9, 10.0: 5.1, 30.0: 5.4})
    assert 4.2 < y2 < 4.95
    assert mf.ns_2y({5.0: 4.9, 10.0: 5.1}) is None      # too few points


def test_etf_move_maps_to_yield_with_sign_and_carry():
    # Price up 1% on duration 7.4 -> yields down ~13.4bp (0.134 pct points).
    dy = mf.etf_dy_pct(101.0, 100.0, 7.4, 3.3, 0.0)
    assert dy == pytest.approx(-0.1345, abs=2e-3)
    # A flat total-return price after a year is a yield RISE of carry / D:
    # holding the bonds should have earned the coupon.
    assert mf.etf_dy_pct(100.0, 100.0, 2.0, 3.0, 1.0) == pytest.approx(1.5)
    assert mf.etf_dy_pct(None, 100.0, 2.0, 3.0, 0.0) is None


# --------------------------------------------------------------- levels
def test_unchanged_prices_reproduce_seed_and_us_is_live():
    ref = _ref_prices()
    levels, src = mf.compute_levels(dict(ref), ref, SEED, years=0.0)
    assert src["US"] == "LIVE" and src["DE"] == "ETF"
    assert src["IT"] == "ETF+RISK" and src["BR"] == "FX" and src["GB"] == "ETF"
    # US 5/10/30 are read straight off the indices; the 2y keeps the official seed.
    assert levels["US"][10] == pytest.approx(5.076)
    assert levels["US"][2] == pytest.approx(SEED.curves["US"][2])
    for code in ("DE", "IT", "FR", "GB", "JP", "BR", "PL"):
        assert levels[code] == pytest.approx(SEED.curves[code]), code


def test_bund_rally_and_risk_off_move_the_right_way():
    ref = _ref_prices()
    px = dict(ref)
    px["EXHD.DE"] = 101.0            # Bund 10y bucket rallies
    px["^STOXX50E"] = 6200.0 * 0.97  # equities -3%
    px["^VIX"] = 24.0                # vol +6 pts
    levels, _ = mf.compute_levels(px, ref, SEED, years=0.0)
    de_move = levels["DE"][10] - SEED.curves["DE"][10]
    it_move = levels["IT"][10] - SEED.curves["IT"][10]
    assert de_move < -0.10                       # Bund yield down >10bp
    assert it_move > de_move                     # BTP-Bund spread widens
    nl_spread = (levels["NL"][10] - levels["DE"][10]) - (
        SEED.curves["NL"][10] - SEED.curves["DE"][10])
    it_spread = it_move - de_move
    assert 0 < nl_spread < it_spread             # core widens far less


def test_em_currency_selloff_lifts_local_yields():
    ref = _ref_prices()
    px = dict(ref)
    px["BRL=X"] = 10.2                           # USD/BRL +2%: real weaker
    levels, src = mf.compute_levels(px, ref, SEED, years=0.0)
    assert src["BR"] == "FX"
    assert levels["BR"][10] - SEED.curves["BR"][10] == pytest.approx(
        0.02 * 100 * 12.0 / 100.0 * mf.EM_TENOR_W[10])


def test_missing_prices_fall_back_to_seed_without_crashing():
    levels, src = mf.compute_levels({}, {}, SEED, years=0.0)
    assert set(levels) == set(SEED.curves)
    assert src["US"] == "SEED" and src["DE"] == "SEED" and src["GB"] == "SEED"
    assert levels["IT"] == pytest.approx(SEED.curves["IT"])


def test_build_snapshot_separates_now_and_previous_close():
    ref = _ref_prices()
    prev = dict(ref)
    last = dict(ref, **{"^TNX": 5.176, "^VIX": 19.0})
    snap = mf.build_snapshot(version=3, last=last, prev=prev, ref=ref,
                             seed=SEED, today=SEED.as_of + timedelta(days=1),
                             data_time=1.0)
    assert snap.version == 3
    assert (snap.now["US"][10] - snap.prev_close["US"][10]) * 100 == pytest.approx(10.0)
    assert snap.quotes["^VIX"] == 19.0


# --------------------------------------------------------------- world anchoring
class _FakeFeed:
    def __init__(self, snap):
        self.snap = snap

    def latest(self):
        return self.snap


def test_world_snaps_to_real_levels_and_rebases_session_change():
    w = rw.RateWorld(seed=5)
    now = {"IT": {2: 3.30, 5: 3.70, 10: 4.30, 30: 4.90}}
    prev = {"IT": {2: 3.28, 5: 3.69, 10: 4.25, 30: 4.88}}
    snap = mf.FeedSnapshot(version=1, fetched_at=0.0, data_time=0.0,
                           now=now, prev_close=prev, source={"IT": "ETF+RISK"})
    w.attach_feed(_FakeFeed(snap))
    w.set_live(True)
    w._sync_feed()
    row = {r["code"]: r for r in w.snapshot()["rows"]}["IT"]
    assert row["yield"] == pytest.approx(4.30)          # snapped, not drifting
    assert row["chg_session_bp"] == pytest.approx(5.0)  # vs real prev close
    assert row["src"] == "ETF+RISK"
    # Noise then plays around the real anchor instead of the seed.
    for _ in range(300):
        w.tick()
    assert abs(w.states["IT"].yld[10] - 4.30) < 0.25
    # Back to pure simulation: anchors return to the seed curve.
    w.set_live(False)
    assert w.states["IT"].base == pytest.approx(w.states["IT"].spec.base_curve())


def test_sim_shocks_can_be_switched_off():
    w = rw.RateWorld(seed=3, difficulty="Volatile")
    w.sim_events = False
    for _ in range(2000):
        w.tick()
    assert w.snapshot()["events"] == []
