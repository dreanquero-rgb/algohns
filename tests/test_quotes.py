"""Live prices: bonds marked to the Yahoo feed, stock quotes, histories."""
from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from algohns.config.settings import DEFAULT_PASSCODE, Settings
from algohns.core import data_providers as dp
from algohns.modules import market_feed as mf
from algohns.modules import quotes as qt


def test_default_passcode_is_recognised(monkeypatch):
    for code, public in (("", True), (DEFAULT_PASSCODE, True), ("my own code", False)):
        monkeypatch.setenv("ALGO_APP_PASSCODE", code)
        assert Settings().uses_default_passcode is public


# ------------------------------------------------------------- bonds
def test_bonds_follow_the_feed_and_start_from_the_archived_closes():
    feed = mf.YahooRatesFeed()                       # never started: no network
    assert {m.source for m in feed.bond_marks()} == {"SEED"}

    seed = feed.seed.curves
    up = {c: {t: y + 0.10 for t, y in ys.items()} for c, ys in seed.items()}
    feed._snap = mf.FeedSnapshot(
        version=1, fetched_at=0.0, data_time=1.0, now=up, prev_close=seed,
        source={c: "ETF" for c in seed})
    marks = feed.bond_marks(["DE"])
    assert marks and {m.bond.country for m in marks} == {"DE"}
    for m in marks:
        assert m.source == "ETF"
        assert m.yield_pct - m.bond.yield_pct == pytest.approx(0.10)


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
