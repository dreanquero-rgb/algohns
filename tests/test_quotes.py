"""Quote layer: IBKR first, then Yahoo, then archive, always labelled.

IBKR is exercised with a fake gateway: no network, no account, no real library
session. What a fake cannot prove is that a real Gateway answers the same way.
"""
from __future__ import annotations

import ast
import asyncio
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from algohns.config.settings import DEFAULT_PASSCODE, Settings
from algohns.core import data_providers as dp
from algohns.modules import ibkr_feed as ib
from algohns.modules import market_feed as mf
from algohns.modules import quotes as qt
from algohns.modules import sovereign_bonds as sb

BUND = sb.benchmarks("DE")[10]


def _q(key, bid=None, ask=None, last=None, close=None):
    return ib.IbkrQuote(key, bid, ask, last, close, ts=time.time(), delayed=False)


def _snap(version=1):
    seed = mf.load_seed_curves().curves
    return mf.FeedSnapshot(
        version=version, fetched_at=0.0, data_time=1.0, now=seed,
        prev_close=seed, source={c: "ETF" for c in seed})


# ------------------------------------------------------------- safety
def test_adapter_is_read_only_market_data():
    """No order, account or position call may appear in the IBKR adapter."""
    tree = ast.parse(Path(ib.__file__).read_text(encoding="utf-8"))
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    bad = [n for n in names if any(w in n.lower() for w in (
        "order", "trade", "account", "position", "execution", "portfolio", "pnl"))]
    assert bad == []


def test_ibkr_stays_off_with_the_public_default_passcode(monkeypatch):
    monkeypatch.setenv("IBKR_HOST", "127.0.0.1")
    for code in ("", DEFAULT_PASSCODE):
        monkeypatch.setenv("ALGO_APP_PASSCODE", code)
        assert not Settings().ibkr_configured
        assert "ALGO_APP_PASSCODE" in Settings().ibkr_blocked_reason
    monkeypatch.setenv("ALGO_APP_PASSCODE", "my own long code")
    assert Settings().ibkr_configured and not Settings().ibkr_blocked_reason
    monkeypatch.setenv("IBKR_HOST", "")
    assert not Settings().ibkr_configured


# ------------------------------------------------------------- fake gateway
@dataclass
class _FakeTicker:
    bid: float = float("nan")
    ask: float = float("nan")
    last: float = float("nan")
    close: float = float("nan")
    marketDataType: int = 1
    time: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class _FakeIB:
    """Knows one Bund by ISIN and one stock; everything else is unknown."""

    log: list = []

    def __init__(self):
        self.up = False

    async def connectAsync(self, host, port, clientId, **kw):
        self.log.append(("connect", host, port, clientId, kw))
        self.up = True

    def isConnected(self):
        return self.up

    def disconnect(self):
        self.up = False

    def reqMarketDataType(self, kind):
        self.log.append(("type", kind))

    async def reqContractDetailsAsync(self, c):
        known = c.secId == BUND.isin and c.exchange == "" or c.symbol == "AAPL"
        await asyncio.sleep(0)
        return [type("D", (), {"contract": c})] if known else []

    def reqMktData(self, contract, *_):
        if contract.secType == "STK":
            return _FakeTicker(bid=-1, ask=-1, last=340.0, close=338.0,
                               marketDataType=3)
        return _FakeTicker(bid=106.40, ask=106.60, close=106.00)


def test_feed_subscribes_by_isin_and_publishes_quotes():
    pytest.importorskip("ib_async")
    _FakeIB.log = []
    feed = ib.IbkrFeed("gw", 4002, 5, bonds=[BUND.isin, "FR0000000000"],
                       ib_factory=_FakeIB)
    feed.want(["AAPL", "^VIX"])
    feed.start()
    deadline = time.time() + 10
    while len(feed.quotes()) < 2 and time.time() < deadline:
        time.sleep(0.05)
    got, status = feed.quotes(), feed.status()
    feed.stop()
    assert got[BUND.isin].price == pytest.approx(106.5)
    assert got["AAPL"].price == 340.0 and got["AAPL"].bid is None
    assert got["AAPL"].delayed and not got[BUND.isin].delayed
    assert status["connected"] and status["unknown"] == ["FR0000000000", "^VIX"]
    assert _FakeIB.log[0][-1]["readonly"] is True


def test_dead_gateway_reports_the_error_and_serves_nothing():
    class Down(_FakeIB):
        async def connectAsync(self, *a, **k):
            raise ConnectionRefusedError("gateway off")
    feed = ib.IbkrFeed("gw", ib_factory=Down).start()
    deadline = time.time() + 5
    while feed.last_error is None and time.time() < deadline:
        time.sleep(0.02)
    feed.stop()
    assert "gateway off" in feed.status()["last_error"]
    assert not feed.connected and feed.quotes() == {}


def test_line_limit_is_respected():
    feed = ib.IbkrFeed("gw", bonds=[])
    feed.want(f"SYM{i}" for i in range(500))
    assert feed.status()["lines"] == ib.MAX_LINES


@pytest.mark.parametrize("symbol,expected", [
    ("AAPL", ("AAPL", "SMART", "USD")), ("BRK.B", ("BRK B", "SMART", "USD")),
    ("BRK-B", ("BRK B", "SMART", "USD")), ("ENEL.MI", ("ENEL", "BVME", "EUR")),
    ("^VIX", None), ("EURUSD=X", None), ("7203.T", None),
])
def test_stock_symbols_map_to_ibkr(symbol, expected):
    assert ib.stock_spec(symbol) == expected


# ------------------------------------------------------------- bonds overlay
def test_direct_bond_quote_replaces_the_estimate():
    on = sb.registry_date() + timedelta(days=1)
    out = qt.overlay_ibkr(_snap(), {BUND.isin: _q(BUND.isin, 105.4, 105.6, close=106.0)}, on)
    assert out.source["DE"] == "IBKR" and out.source["FR"] == "ETF"
    assert out.now["DE"][10] == pytest.approx(BUND.yield_at(105.5, on))
    assert out.now["DE"][10] > out.prev_close["DE"][10]      # price fell today
    assert out.now["DE"][2] == _snap().now["DE"][2]           # others untouched
    assert out.bond_yields == {BUND.isin: out.now["DE"][10]}


def test_implausible_quote_is_ignored():
    # A Brazilian bond quoted per 1000 instead of per 100 must not reach the desk.
    ntnf = sb.benchmarks("BR")[10]
    snap = _snap()
    out = qt.overlay_ibkr(snap, {ntnf.isin: _q(ntnf.isin, last=ntnf.price * 10)},
                          sb.registry_date())
    assert out.now == snap.now and out.bond_yields == {}


class _Yahoo:
    def __init__(self, snap):
        self.snap, self.seed = snap, mf.load_seed_curves()

    def latest(self):
        return self.snap

    def status(self):
        return {"ok": self.snap is not None}


def test_live_market_prefers_ibkr_and_works_without_it():
    assert qt.LiveMarket(_Yahoo(None)).latest() is None
    plain = qt.LiveMarket(_Yahoo(_snap()))
    assert plain.latest().source["DE"] == "ETF" and plain.status()["ibkr"] is None

    feed = ib.IbkrFeed("gw", bonds=[])
    both = qt.LiveMarket(_Yahoo(_snap()), feed)
    first = both.latest()
    assert first.source["DE"] == "ETF"
    feed._quotes = {BUND.isin: _q(BUND.isin, last=BUND.price)}
    feed.version += 1
    second = both.latest()
    assert second.source["DE"] == "IBKR" and second.version != first.version
    assert both.latest() is second                            # cached until news
    marks = {m.bond.isin: m for m in both.bond_marks(["DE"])}
    assert marks[BUND.isin].source == "IBKR"

    only_ibkr = qt.LiveMarket(_Yahoo(None), feed).latest()    # Yahoo still down
    assert only_ibkr.source["DE"] == "IBKR" and only_ibkr.source["IT"] == "SEED"


# ------------------------------------------------------------- stocks
_ROW = {"regularMarketPrice": 102.0, "regularMarketPreviousClose": 100.0,
        "regularMarketTime": 1797886949, "bid": 101.9, "ask": 0.0}


def test_quote_from_a_yahoo_record():
    q = qt.quote_from_row("AAPL", _ROW)
    assert q.price == 102.0 and q.change_pct == pytest.approx(2.0)
    assert q.bid == 101.9 and q.ask is None          # Yahoo sends 0 for "none"
    assert qt.quote_from_row("NOPE", {"symbol": "NOPE"}) is None


def _bars():
    idx = pd.to_datetime(["2026-12-18 20:45", "2026-12-21 15:00",
                          "2026-12-21 15:15"], utc=True)
    return pd.DataFrame({"AAPL": [100.0, 101.0, 102.0],
                         "BRK.B": [50.0, 51.0, None]}, index=idx)


def test_quotes_from_bars_use_each_symbols_own_last_bar():
    got = qt.quotes_from_bars(_bars(), ["AAPL", "BRK.B", "NOPE"])
    assert set(got) == {"AAPL", "BRK.B"}
    assert got["AAPL"].price == 102.0 and got["AAPL"].prev_close == 100.0
    assert got["BRK.B"].ts == got["AAPL"].ts - 900


def test_bars_answer_when_the_quote_service_refuses(monkeypatch):
    def refuse(symbols):
        raise RuntimeError("429")
    monkeypatch.setattr(qt, "_yahoo_cache", {})
    monkeypatch.setattr(dp, "yahoo_quotes", refuse)
    monkeypatch.setattr(dp, "download_close", lambda t, **k: _bars())
    assert qt.stock_quotes(["AAPL"])["AAPL"].price == 102.0


def test_stock_quotes_batch_yahoo_and_remember(monkeypatch):
    calls = []
    monkeypatch.setattr(qt, "_yahoo_cache", {})
    monkeypatch.setattr(dp, "yahoo_quotes",
                        lambda t: calls.append(list(t)) or {s: _ROW for s in t})
    got = qt.stock_quotes([" aapl", "BRK.B", "AAPL"])
    assert got["AAPL"].source == "Yahoo" and calls == [["AAPL", "BRK.B"]]
    qt.stock_quotes(["AAPL"])
    assert len(calls) == 1


# ------------------------------------------------------------- price history
def test_minute_bars_expire_long_before_daily_ones():
    assert dp.cache_ttl("1m") < 60 <= dp.cache_ttl("5m") < dp.cache_ttl("1d")


@pytest.mark.parametrize("given,sent", [
    ("BRK.B", "BRK-B"), ("bf.b", "BF-B"), ("VOD.L", "VOD.L"),
    ("ENEL.MI", "ENEL.MI"), ("^GSPC", "^GSPC"),
])
def test_share_class_spelling(given, sent):
    assert dp.yahoo_symbol(given) == sent


def test_history_keeps_the_callers_spelling_and_never_caches_failures(
        monkeypatch, tmp_path):
    answers = [pd.DataFrame(), pd.DataFrame(
        {("Close", "BRK-B"): [1.0, 2.0]}, index=pd.date_range("2026-01-01", periods=2))]
    fake = type("YF", (), {"download": staticmethod(lambda **k: answers.pop(0))})
    monkeypatch.setattr(dp, "require", lambda _: fake)
    md = dp.MarketData(cache_dir=tmp_path)
    assert md.history("BRK.B", period="5d").empty
    assert list(md.history("BRK.B", period="5d").columns) == ["BRK.B"]
    assert date(2026, 1, 2) == md.history("BRK.B", period="5d").index[-1].date()
