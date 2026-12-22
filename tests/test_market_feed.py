"""Offline tests for the real-market feed and the world's live anchoring.

No network: the pure functions in :mod:`algohns.modules.market_feed` take
plain dicts of prices, so a few hand-made prices exercise the whole mapping
(US yields, local bond ETFs, risk-driven spreads, currencies) and the way the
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
    for ladder in mf.ETF_LADDER.values():
        for tk, _ in ladder.values():
            ref[tk] = 100.0
    for tk, *_ in mf.SINGLE_ETF.values():
        ref[tk] = 100.0
    for tk, *_ in mf.EM_FX.values():
        ref[tk] = 10.0
    return ref


# --------------------------------------------------------------- seed data
def test_every_desk_country_has_a_seed_curve_and_a_live_mapping():
    mapped = ({"US"} | set(mf.ETF_LADDER) | set(mf.SINGLE_ETF)
              | set(mf.EURO_SPREAD_BETA) | set(mf.EM_FX))
    codes = {spec.code for spec in rw.UNIVERSE}
    assert codes == set(SEED.curves) == mapped
    for spec in rw.UNIVERSE:
        assert SEED.curves[spec.code] == pytest.approx(spec.base_curve()), spec.code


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
    assert src["US"] == "LIVE" and src["FR"] == "ETF+RISK" and src["MX"] == "FX"
    assert {src[c] for c in ("DE", "IT", "GB", "CA", "CH", "BR", "ZA")} == {"ETF"}
    for code, curve in SEED.curves.items():
        assert levels[code] == pytest.approx(curve), code


def test_us_curve_moves_by_the_change_of_the_index_not_its_level():
    # The CBOE index and the benchmark bond are different instruments: only the
    # move is taken, or every reading would add the gap between the two.
    ref = _ref_prices()
    levels, _ = mf.compute_levels(dict(ref, **{"^TNX": 5.176}), ref, SEED, years=0.0)
    assert levels["US"][10] - SEED.curves["US"][10] == pytest.approx(0.10)
    assert levels["US"][5] == pytest.approx(SEED.curves["US"][5])


def test_bund_rally_and_risk_off_move_the_right_way():
    ref = _ref_prices()
    px = dict(ref)
    px["EXHD.DE"] = 101.0            # Bund 10y bucket rallies
    px["^STOXX50E"] = 6200.0 * 0.97  # equities -3%
    px["^VIX"] = 24.0                # vol +6 pts
    levels, _ = mf.compute_levels(px, ref, SEED, years=0.0)
    de_move = levels["DE"][10] - SEED.curves["DE"][10]
    es_move = levels["ES"][10] - SEED.curves["ES"][10]
    assert de_move < -0.10                       # Bund yield down >10bp
    assert es_move > de_move                     # Bono-Bund spread widens
    nl_spread = (levels["NL"][10] - levels["DE"][10]) - (
        SEED.curves["NL"][10] - SEED.curves["DE"][10])
    assert 0 < nl_spread < es_move - de_move     # core widens far less


def test_italy_follows_its_own_etfs_and_extends_them_to_30y():
    ref = _ref_prices()
    px = dict(ref, **{"BTP10.MI": 99.0, "EXHE.DE": 101.0})
    levels, src = mf.compute_levels(px, ref, SEED, years=0.0)
    move = {t: levels["IT"][t] - SEED.curves["IT"][t] for t in (2, 5, 10, 30)}
    assert src["IT"] == "ETF"
    assert move[2] == pytest.approx(0.0) and move[10] > 0.10
    assert move[2] < move[5] < move[10]          # interpolated in between
    # 30y = Bund 30y move (down) + the BTP-Bund widening seen at 10y (up).
    de30 = levels["DE"][30] - SEED.curves["DE"][30]
    assert move[30] == pytest.approx(de30 + move[10])


def test_currency_surprise_lifts_mexican_yields_but_carry_does_not():
    ref = _ref_prices()
    levels, _ = mf.compute_levels(dict(ref, **{"MXN=X": 10.2}), ref, SEED, years=0.0)
    assert levels["MX"][10] - SEED.curves["MX"][10] == pytest.approx(
        2.0 * mf.EM_FX["MX"][1] / 100.0 * mf.EM_TENOR_W[10])
    # Over a year the lira is expected to lose the yield gap: no rate signal.
    gap = SEED.curves["TR"][2] - SEED.curves["US"][2]
    px = dict(ref, **{"TRY=X": 10.0 * (1 + gap / 100.0)})
    levels, _ = mf.compute_levels(px, ref, SEED, years=1.0)
    assert levels["TR"][10] == pytest.approx(SEED.curves["TR"][10], abs=1e-6)


def test_late_daily_bars_are_completed_from_intraday():
    # Yahoo posts European ETF daily bars days late: the last session must come
    # from the intraday bars, without touching the days already there.
    import pandas as pd
    daily = pd.DataFrame({"EXHD.DE": [100.0, 101.0]},
                         index=pd.to_datetime(["2026-12-16", "2026-12-17"]))
    intra = pd.DataFrame(
        {"EXHD.DE": [999.0, 102.0, 103.0]},
        index=pd.to_datetime(["2026-12-17 15:00", "2026-12-18 10:00",
                              "2026-12-18 16:00"], utc=True))
    out = mf._fill_missing_days(daily, intra)["EXHD.DE"]
    assert out.tolist() == [100.0, 101.0, 103.0]


def test_missing_prices_fall_back_to_seed_without_crashing():
    levels, src = mf.compute_levels({}, {}, SEED, years=0.0)
    assert set(levels) == set(SEED.curves)
    assert set(src.values()) == {"SEED"}
    assert levels["IT"] == pytest.approx(SEED.curves["IT"])


def test_build_snapshot_separates_now_and_previous_close():
    ref = _ref_prices()
    prev = dict(ref)
    last = dict(ref, **{"^TNX": 5.176, "^VIX": 19.0, "EURUSD=X": 1.07})
    snap = mf.build_snapshot(version=3, last=last, prev=prev, ref=ref,
                             seed=SEED, today=SEED.as_of + timedelta(days=1),
                             data_time=1.0)
    assert snap.version == 3
    assert (snap.now["US"][10] - snap.prev_close["US"][10]) * 100 == pytest.approx(10.0)
    assert snap.quotes["^VIX"] == 19.0
    assert snap.fx == {"EUR": 1.0, "USD": 1.07}


# --------------------------------------------------------------- world anchoring
class _FakeFeed:
    def __init__(self, snap):
        self.snap = snap

    def latest(self):
        return self.snap


def test_source_label_before_any_data_is_the_archive_not_simulation():
    w = rw.RateWorld(seed=5)
    assert w.instrument("IT", 10)["src"] == "SIM"
    w.set_live(True)
    assert w.instrument("IT", 10)["src"] == "SEED"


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
