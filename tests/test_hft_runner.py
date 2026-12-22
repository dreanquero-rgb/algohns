"""The 24/7 runner and the risk limits of the HFT account. No network."""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from algohns.modules import hft_risk
from algohns.modules.hft_risk import Holding, RiskProfile, signal_orders, stop_orders
from algohns.workers import runner

LOOSE = RiskProfile(vol_target=1000.0, max_positions=50, stop_pct=5.0, max_gross=100.0)


class TestLimits:
    def test_buys_when_flat_and_sells_what_is_held(self):
        held = {"B": Holding(3, 300.0, 0.0), "C": Holding(2, 200.0, 0.0)}
        orders, refused = signal_orders({"A": 1, "B": -1, "C": 1, "D": -1, "E": 0},
                                        held, 500.0, LOOSE, 10_000.0, {})
        assert [(o.symbol, o.side, o.notional, o.qty) for o in orders] == [
            ("A", "buy", 500.0, None), ("B", "sell", None, 3)]
        assert not refused

    def test_position_count_is_capped(self):
        risk = RiskProfile(vol_target=1000, max_positions=2, max_gross=100)
        orders, refused = signal_orders({"A": 1, "B": 1, "C": 1},
                                        {"X": Holding(1, 100.0, 0.0)},
                                        100.0, risk, 10_000.0, {})
        assert [o.symbol for o in orders] == ["A"] and set(refused) == {"B", "C"}

    def test_gross_exposure_is_capped_and_the_last_order_shrunk(self):
        risk = RiskProfile(vol_target=1000, max_positions=50, max_gross=50)
        orders, refused = signal_orders({"A": 1, "B": 1, "C": 1}, {}, 300.0, risk,
                                        1_000.0, {})
        assert [o.notional for o in orders] == [300.0, 200.0]
        assert "C" in refused

    def test_volatile_stock_gets_a_smaller_position(self):
        risk = RiskProfile(vol_target=20, max_positions=50, max_gross=100)
        orders, _ = signal_orders({"CALM": 1, "WILD": 1}, {}, 1_000.0, risk,
                                  1e6, {"CALM": 10.0, "WILD": 40.0})
        assert [o.notional for o in orders] == [1_000.0, 500.0]

    def test_selling_is_never_blocked_by_the_limits(self):
        risk = RiskProfile(max_positions=1, max_gross=1)
        held = {"A": Holding(1, 5_000.0, 0.0), "B": Holding(1, 5_000.0, 0.0)}
        orders, _ = signal_orders({"A": -1, "B": -1}, held, 1_000.0, risk, 1_000.0, {})
        assert [o.side for o in orders] == ["sell", "sell"]

    def test_stop_closes_only_the_losers(self):
        held = {"A": Holding(1, 90.0, -6.0), "B": Holding(1, 97.0, -3.0),
                "C": Holding(1, 90.0, None)}
        assert [(o.symbol, o.side) for o in stop_orders(held, LOOSE)] == [("A", "sell")]

    def test_annual_volatility_of_minute_bars(self):
        rng = np.random.default_rng(3)
        per_minute = 0.30 / np.sqrt(hft_risk.MINUTES_PER_YEAR)
        close = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, per_minute, 5_000))))
        assert hft_risk.annual_vol_pct(close) == pytest.approx(30.0, rel=0.05)
        assert hft_risk.annual_vol_pct(close[:10]) is None

    def test_saved_profile_is_read_with_defaults(self, monkeypatch):
        monkeypatch.setattr(hft_risk, "load_state", lambda name: {"max_positions": 3})
        assert hft_risk.load_profile() == RiskProfile(max_positions=3)


class FakeEngine:
    positions_: list[dict] = []
    open_: set = set()
    sent: list = []

    def clock(self):
        return {"is_open": True}

    def account(self):
        return {"equity": "10000"}

    def positions(self):
        return self.positions_

    def open_order_keys(self):
        return self.open_

    def submit_order(self, ticket):
        self.sent.append((ticket.symbol, ticket.side))


@pytest.fixture
def desk(monkeypatch):
    """A runner whose broker, prices and strategies are all local."""
    downloads: list[list[str]] = []
    signals = {"A": 1, "B": 1, "C": -1}

    class Data:
        def history(self, symbols, period, interval):
            downloads.append(list(symbols))
            assert interval == "1m"
            return pd.DataFrame({s: np.linspace(100, 101, 60) + i
                                 for i, s in enumerate(symbols) if s != "NODATA"})

    def strategy(name, symbols, enabled=True):
        return SimpleNamespace(name=name, enabled=enabled, params={
            "builtin": name, "symbols": symbols, "notional": 100})

    env = SimpleNamespace(
        downloads=downloads, signals=signals, strategy=strategy,
        strategies=[strategy("one", ["A", "NODATA"]), strategy("two", ["A", "B", "C"])])
    engine = type("Engine", (FakeEngine,), {"positions_": [], "open_": set(), "sent": []})
    env.engine = engine
    monkeypatch.setattr(runner, "get_settings",
                        lambda: SimpleNamespace(alpaca_configured=True))
    monkeypatch.setattr(runner, "AlpacaExecutionEngine", engine)
    monkeypatch.setattr(runner, "get_market_data", Data)
    monkeypatch.setattr(runner.store, "list_strategies", lambda section: env.strategies)
    monkeypatch.setattr(runner.hft_risk, "load_profile", lambda: LOOSE)
    monkeypatch.setattr(
        runner.hft, "latest_signal",
        lambda kind, close, params: signals[
            {100: "A", 101: "B", 102: "C"}[int(close.iloc[0])]])
    return env


class TestRunner:
    def test_one_download_for_all_strategies(self, desk):
        out = runner.run_hft_cycle(dry=False)
        assert desk.downloads == [["A", "B", "C", "NODATA"]]
        assert [r["strategy"] for r in out["hft"]] == ["one", "two"]

    def test_two_strategies_do_not_buy_the_same_stock_twice(self, desk):
        runner.run_hft_cycle(dry=False)
        assert desk.engine.sent == [("A", "buy"), ("B", "buy")]

    def test_dry_run_sends_nothing(self, desk):
        out = runner.run_hft_cycle(dry=True)
        assert desk.engine.sent == [] and sum(r["orders"] for r in out["hft"]) == 2

    def test_stock_with_a_working_order_is_left_alone(self, desk):
        desk.engine.open_ = {("A", "buy")}
        runner.run_hft_cycle(dry=False)
        assert desk.engine.sent == [("B", "buy")]

    def test_stopped_stock_is_not_bought_back_the_same_day(self, desk):
        desk.engine.positions_ = [{"symbol": "A", "qty": "2", "market_value": "180",
                                   "unrealized_plpc": "-0.10"}]
        state: dict = {}
        runner.run_hft_cycle(dry=False, state=state)
        assert ("A", "sell") in desk.engine.sent and ("A", "buy") not in desk.engine.sent
        desk.engine.positions_ = []
        desk.engine.sent.clear()
        runner.run_hft_cycle(dry=False, state=state)
        assert ("A", "buy") not in desk.engine.sent

    def test_disabled_strategies_cost_no_request(self, desk):
        desk.strategies = [desk.strategy("off", ["A"], enabled=False)]
        assert runner.run_hft_cycle(dry=False) == {"hft": "no enabled HFT strategies"}
        assert desk.downloads == []
