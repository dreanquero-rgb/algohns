"""Real-market feed for the whole platform (Yahoo Finance).

The archived closes of the bond registry (:mod:`algohns.modules.sovereign_bonds`,
real ISINs) are the starting levels. This module keeps them real afterwards: a
background thread polls Yahoo Finance about once a minute and turns what Yahoo
actually publishes into a live level for every curve point.

Yahoo has no non-US government bond yields, so each market uses the best real
signal it does have, and every point is labelled with where it came from:

* ``LIVE``  US Treasuries: the real change of the CBOE yield indices
  ^FVX / ^TNX / ^TYX; the 2y moves with a Nelson-Siegel fit through them and
  ^IRX (Yahoo has no clean 2y yield).
* ``ETF``   government-bond ETFs of that same country, by maturity bucket where
  they exist: Germany, Italy, UK, Canada, Switzerland; one broad ETF for Japan,
  Australia, Brazil, South Africa and Poland. A price move becomes a yield move
  through the ETF's duration: ``dy = -(ln(P/P0) - carry) / D``.
* ``ETF+RISK``  Netherlands, France, Spain, Portugal, Greece: the real Bund
  move plus a spread move driven by real risk appetite (Euro Stoxx 50, VIX).
* ``FX``    Mexico and Turkey, which have no local bond ETF on Yahoo: a share of
  the US move plus the part of the currency move not explained by carry. This
  is the weakest mapping and the label says so.

Levels are therefore ``archived close + real move since``. Yahoo data is
delayed (about 15 minutes) and the ETF / FX mapping is an approximation, so
this is a realistic anchor, not a dealer screen.

Layers, as elsewhere in the platform:

* **Pure**: :func:`load_seed_curves`, :func:`ns_2y`, :func:`compute_levels` and
  :func:`build_snapshot` work on plain dicts of prices, so they are unit-tested
  offline without the network.
* **Live**: :class:`YahooRatesFeed` does the downloads on a daemon thread and
  publishes immutable :class:`FeedSnapshot` objects the pages pick up.
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

import numpy as np

from . import sovereign_bonds as sb
from .sovereign_bonds import TENORS

# ---------------------------------------------------------------------------
# What to download and how to read it
# ---------------------------------------------------------------------------
#: US CBOE yield indices (quoted in percent), keyed by maturity in years.
US_YIELDS: dict[str, float] = {"^IRX": 0.25, "^FVX": 5.0, "^TNX": 10.0, "^TYX": 30.0}

#: Government-bond ETFs by curve point: tenor -> (ticker, approximate modified
#: duration in years). Points without their own ETF are interpolated between the
#: ones that have it.
ETF_LADDER: dict[str, dict[int, tuple[str, float]]] = {
    "DE": {2: ("EXHB.DE", 1.9), 5: ("EXHC.DE", 3.9),
           10: ("EXHD.DE", 7.4), 30: ("EXHE.DE", 15.0)},
    "IT": {2: ("BTP13.MI", 1.9), 10: ("BTP10.MI", 7.7)},
    "GB": {2: ("IGLS.L", 2.2), 10: ("IGLT.L", 8.5), 30: ("GLTL.L", 14.5)},
    "CA": {2: ("ZFS.TO", 2.6), 10: ("ZFM.TO", 6.4), 30: ("ZFL.TO", 16.5)},
    "CH": {2: ("CSBGC3.SW", 1.7), 5: ("CSBGC7.SW", 4.8), 10: ("CSBGC0.SW", 9.0)},
}

#: Markets read from one broad government-bond ETF (ticker, duration, how the
#: move spreads along the curve).
SINGLE_ETF: dict[str, tuple[str, float, dict[int, float]]] = {
    "JP": ("2561.T", 9.0, {2: 0.55, 5: 0.80, 10: 1.00, 30: 1.10}),
    "AU": ("VGB.AX", 5.2, {2: 0.90, 5: 1.00, 10: 0.95, 30: 0.85}),
    "BR": ("IRFM11.SA", 2.6, {2: 1.00, 5: 1.00, 10: 0.95}),
    "ZA": ("STXGVI.JO", 6.5, {2: 0.85, 5: 1.00, 10: 1.00, 30: 0.90}),
    "PL": ("ETFBTBSP.WA", 4.3, {2: 0.95, 5: 1.00, 10: 0.90, 30: 0.80}),
}

#: Euro spread loading on the real risk factor (bp of spread per bp of risk).
EURO_SPREAD_BETA: dict[str, float] = {
    "NL": 0.10, "FR": 0.60, "ES": 0.70, "PT": 0.70, "GR": 1.10,
}
EURO_SPREAD_TENOR_W: dict[int, float] = {2: 0.60, 5: 0.85, 10: 1.00, 30: 1.10}
RISK_EQUITY, RISK_VOL = "^STOXX50E", "^VIX"

#: Markets with no local bond ETF on Yahoo: (USD/LCY ticker, bp per +1% of
#: *unexpected* USD/LCY move, share of the US 10y move). Kept small on purpose:
#: checked against real closes, local yields often do not follow the currency.
EM_FX: dict[str, tuple[str, float, float]] = {
    "MX": ("MXN=X", 4.0, 0.6),
    "TR": ("TRY=X", 3.0, 0.2),
}
EM_TENOR_W: dict[int, float] = {2: 1.00, 5: 1.00, 10: 0.95, 30: 0.90}

#: Exchange rates (units per 1 EUR), to size trades in local currency.
FX_TICKERS: dict[str, str] = {
    f"EUR{c}=X": c for c in ("USD", "GBP", "JPY", "CHF", "CAD", "AUD",
                             "BRL", "MXN", "ZAR", "TRY", "PLN")
}

#: Extra real quotes shown on the pages (not used for levels).
DISPLAY: dict[str, str] = {
    "^GSPC": "S&P 500", "^STOXX50E": "Euro Stoxx 50", "FTSEMIB.MI": "FTSE MIB",
    "^VIX": "VIX", "^TNX": "UST 10y", "EURUSD=X": "EUR/USD", "BZ=F": "Brent",
    "GC=F": "Oro",
}

NEWS_QUERIES: tuple[str, ...] = ("bond yields", "central bank rates")


def all_tickers() -> list[str]:
    """Every Yahoo symbol the feed downloads, deduplicated, stable order."""
    out: list[str] = list(US_YIELDS)
    for ladder in ETF_LADDER.values():
        out += [t for t, _ in ladder.values()]
    out += [v[0] for v in SINGLE_ETF.values()]
    out += [RISK_EQUITY, RISK_VOL]
    out += [v[0] for v in EM_FX.values()]
    out += list(FX_TICKERS)
    out += list(DISPLAY)
    return list(dict.fromkeys(out))


# ---------------------------------------------------------------------------
# Seed curves (real levels at the registry date)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SeedCurves:
    """Real yield curves at the registry date, plus the bond behind each point."""

    curves: dict[str, dict[int, float]]          # code -> tenor -> yield %
    as_of: date                                  # reference date for "move since"


def load_seed_curves() -> SeedCurves:
    """The benchmark yields of every country in the bond registry."""
    codes = list(dict.fromkeys(b.country for b in sb.registry()))
    return SeedCurves(curves={c: sb.benchmark_curve(c) for c in codes},
                      as_of=sb.registry_date())


# ---------------------------------------------------------------------------
# Pure maths
# ---------------------------------------------------------------------------
def ns_2y(points: dict[float, float], tau: float = 1.5) -> float | None:
    """2y yield from a 3-factor Nelson-Siegel least-squares fit (fixed tau).

    ``points`` maps maturity in years to yield in percent. Needs at least three
    points; returns ``None`` otherwise.
    """
    pts = [(m, y) for m, y in points.items()
           if y is not None and math.isfinite(y) and m > 0]
    if len(pts) < 3:
        return None
    m = np.array([p[0] for p in pts], dtype=float)
    y = np.array([p[1] for p in pts], dtype=float)

    def loadings(t: np.ndarray) -> np.ndarray:
        x = t / tau
        f1 = (1.0 - np.exp(-x)) / x
        return np.column_stack([np.ones_like(t), f1, f1 - np.exp(-x)])

    beta, *_ = np.linalg.lstsq(loadings(m), y, rcond=None)
    return float((loadings(np.array([2.0])) @ beta)[0])


def etf_dy_pct(price: float | None, ref_price: float | None, duration: float,
               carry_yield_pct: float, years: float) -> float | None:
    """Yield move (percentage points) implied by a total-return ETF move.

    ``dy = -(ln(P/P0) - y*dt) / D``: the carry term strips the coupon accrual a
    total-return (dividend-adjusted) price earns just by holding the bonds,
    which would otherwise read as a slow fall in yields.
    """
    if not price or not ref_price or price <= 0 or ref_price <= 0 or duration <= 0:
        return None
    r = math.log(price / ref_price)
    carry = carry_yield_pct / 100.0 * max(0.0, years)
    return -(r - carry) / duration * 100.0


def _ret_pct(price: float | None, ref: float | None) -> float | None:
    if not price or not ref or ref <= 0:
        return None
    return (price / ref - 1.0) * 100.0


def risk_move_bp(px: dict[str, float], ref: dict[str, float]) -> float:
    """Real risk-off move in bp since ``ref``: equities down / VIX up = positive.

    About +3bp of periphery spread per 1% Euro Stoxx fall and +1.5bp per VIX
    point, clipped to +/-60bp so one bad print cannot blow the book up.
    """
    eq = _ret_pct(px.get(RISK_EQUITY), ref.get(RISK_EQUITY))
    vol_now, vol_ref = px.get(RISK_VOL), ref.get(RISK_VOL)
    move = 0.0
    if eq is not None:
        move += -3.0 * eq
    if vol_now and vol_ref:
        move += 1.5 * (vol_now - vol_ref)
    return float(np.clip(move, -60.0, 60.0))


def _spread_along(points: dict[int, float], tenors) -> dict[int, float]:
    """Fill missing curve points by interpolating (flat outside the range)."""
    xs = sorted(points)
    return {t: float(np.interp(t, xs, [points[x] for x in xs])) for t in tenors}


def compute_levels(
    px: dict[str, float], ref: dict[str, float], seed: SeedCurves, years: float,
) -> tuple[dict[str, dict[int, float]], dict[str, str]]:
    """Real-market level of every curve point at the prices ``px``.

    ``ref`` are the prices at the registry date and ``years`` the time elapsed
    since it (for the ETF carry correction). Returns ``(levels, source_labels)``.
    Anything a missing price would need falls back to the archived level,
    labelled ``SEED``, so a partial download never breaks a page.
    """
    curves = seed.curves
    levels: dict[str, dict[int, float]] = {}
    src: dict[str, str] = {}

    def shift(code: str, dy: dict[int, float], label: str) -> None:
        levels[code] = {t: y + dy.get(t, 0.0) for t, y in curves[code].items()}
        src[code] = label

    # ---- US: real change of the CBOE yield indices ----
    us_dy: dict[int, float] = {}
    for tk, m in US_YIELDS.items():
        if m >= 5 and px.get(tk) and ref.get(tk):
            us_dy[int(m)] = px[tk] - ref[tk]
    if us_dy and "US" in curves:
        ns_now = ns_2y({m: px.get(t) for t, m in US_YIELDS.items()})
        ns_ref = ns_2y({m: ref.get(t) for t, m in US_YIELDS.items()})
        if ns_now is not None and ns_ref is not None:
            us_dy[2] = ns_now - ns_ref
        us_dy = _spread_along(us_dy, TENORS)
        shift("US", us_dy, "LIVE")
    us10_move = us_dy.get(10, 0.0)

    # ---- countries with their own government-bond ETFs ----
    def ladder_move(code: str) -> dict[int, float]:
        got: dict[int, float] = {}
        for t, (tk, dur) in ETF_LADDER[code].items():
            carry = curves[code].get(t, 3.0)
            dy = etf_dy_pct(px.get(tk), ref.get(tk), dur, carry, years)
            if dy is not None:
                got[t] = dy
        return got

    de_got = ladder_move("DE") if "DE" in curves else {}
    de_dy = _spread_along(de_got, TENORS) if de_got else {}
    if de_dy:
        shift("DE", de_dy, "ETF")
    for code in ETF_LADDER:
        if code == "DE" or code not in curves:
            continue
        got = ladder_move(code)
        if not got:
            continue
        dy = _spread_along(got, TENORS)
        longest = max(got)
        if code == "IT" and de_dy and longest < 30:
            # Beyond the BTP ETFs: the real Bund move at that maturity plus the
            # BTP-Bund spread move measured at the longest covered point.
            dy[30] = de_dy[30] + (got[longest] - de_dy[longest])
        shift(code, dy, "ETF")

    for code, (tk, dur, w) in SINGLE_ETF.items():
        if code not in curves:
            continue
        carry = curves[code].get(5, 3.0)
        dy = etf_dy_pct(px.get(tk), ref.get(tk), dur, carry, years)
        if dy is not None:
            shift(code, {t: dy * k for t, k in w.items()}, "ETF")

    # ---- rest of the euro area: Bund move + risk-driven spread move ----
    risk_bp = risk_move_bp(px, ref)
    have_risk = bool(px.get(RISK_EQUITY) or px.get(RISK_VOL))
    for code, beta in EURO_SPREAD_BETA.items():
        if code not in curves or not de_dy:
            continue
        shift(code, {t: de_dy[t] + beta * risk_bp * EURO_SPREAD_TENOR_W[t] / 100.0
                     for t in TENORS}, "ETF+RISK" if have_risk else "ETF")

    # ---- Mexico, Turkey: US move + currency move beyond carry ----
    us2 = curves.get("US", {}).get(2, 4.0)
    for code, (tk, fx_bp, rate_beta) in EM_FX.items():
        fx = _ret_pct(px.get(tk), ref.get(tk))
        if code not in curves or fx is None:
            continue
        # A high-yield currency is expected to weaken by the yield gap over
        # time; only the surprise says anything about local rates.
        expected = (curves[code][2] - us2) * years
        move = (fx - expected) * fx_bp / 100.0 + rate_beta * us10_move
        shift(code, {t: move * k for t, k in EM_TENOR_W.items()}, "FX")

    # ---- anything not reached: archived level ----
    for code in curves:
        if code not in levels:
            shift(code, {}, "SEED")
    return levels, src


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class FeedSnapshot:
    """One published state of the real market, immutable once built."""

    version: int                                 # grows with every reading
    fetched_at: float                            # wall clock of the poll
    data_time: float | None                      # newest market timestamp used
    now: dict[str, dict[int, float]]             # live levels, %
    prev_close: dict[str, dict[int, float]]      # levels at the previous close, %
    source: dict[str, str]                       # per-country provenance label
    fx: dict[str, float] = field(default_factory=dict)          # units per 1 EUR
    quotes: dict[str, float] = field(default_factory=dict)      # display quotes
    quote_chg_pct: dict[str, float] = field(default_factory=dict)
    news: tuple[dict, ...] = ()


def build_snapshot(
    *, version: int, last: dict[str, float], prev: dict[str, float],
    ref: dict[str, float], seed: SeedCurves, today: date,
    data_time: float | None, news: tuple[dict, ...] = (),
    fetched_at: float | None = None,
) -> FeedSnapshot:
    """Combine latest, previous-close and registry-date prices into a snapshot."""
    years_now = max(0.0, (today - seed.as_of).days / 365.25)
    years_prev = max(0.0, years_now - 1.0 / 365.25)
    now, src = compute_levels(last, ref, seed, years_now)
    prev_lv, _ = compute_levels(prev, ref, seed, years_prev)
    quotes = {k: float(last[k]) for k in DISPLAY if last.get(k)}
    chg = {k: (last[k] / prev[k] - 1.0) * 100.0
           for k in quotes if prev.get(k)}
    return FeedSnapshot(
        version=version, fetched_at=fetched_at or time.time(),
        data_time=data_time, now=now, prev_close=prev_lv, source=src,
        fx={"EUR": 1.0} | {c: float(last[t]) for t, c in FX_TICKERS.items()
                           if last.get(t)},
        quotes=quotes, quote_chg_pct=chg, news=news,
    )


# ---------------------------------------------------------------------------
# Yahoo plumbing (network; kept thin and defensive)
# ---------------------------------------------------------------------------
def _fill_missing_days(daily, intraday):
    """Add sessions the daily bars lack, using the last intraday bar of the day.

    Yahoo publishes the daily bar of European ETFs several sessions late while
    their intraday bars are already there. Without this the "previous close"
    would be days old and every session change would be wrong.
    """
    import pandas as pd

    if intraday is None or getattr(intraday, "empty", True):
        return daily
    idx = intraday.index
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_convert("UTC")
    by_day = intraday.set_axis(pd.Index([d.date() for d in idx])).groupby(level=0).last()
    by_day.index = pd.to_datetime(by_day.index)
    if daily is None or getattr(daily, "empty", True):
        return by_day
    base = daily.copy()
    base.index = pd.to_datetime([d.date() for d in base.index])
    base = base[~base.index.duplicated(keep="last")]
    return base.combine_first(by_day).sort_index()


def _close_frame(df):
    """The Close columns of a yf.download frame, one column per ticker."""
    if df is None or getattr(df, "empty", True):
        return None
    try:
        close = df["Close"]
    except KeyError:
        return None
    if getattr(close, "ndim", 1) == 1:          # a single ticker comes back flat
        close = close.to_frame()
    return close


def _daily_refs(daily, seed_day: date, last_day: dict[str, date]):
    """Close at the registry date and at the previous session, per ticker."""
    ref: dict[str, float] = {}
    prev: dict[str, float] = {}
    last: dict[str, float] = {}
    if daily is None:
        return ref, prev, last
    days = [d.date() if hasattr(d, "date") else d for d in daily.index]
    for tk in daily.columns:
        s = daily[tk]
        vals = [(d, float(v)) for d, v in zip(days, s.tolist())
                if v is not None and math.isfinite(float(v))]
        if not vals:
            continue
        on_or_before = [v for d, v in vals if d <= seed_day]
        ref[tk] = on_or_before[-1] if on_or_before else vals[0][1]
        last[tk] = vals[-1][1]
        cut = last_day.get(tk, vals[-1][0])
        before = [v for d, v in vals if d < cut]
        prev[tk] = before[-1] if before else vals[0][1]
    return ref, prev, last


class YahooRatesFeed:
    """Polls Yahoo Finance on a daemon thread and publishes snapshots.

    One instance is shared by the whole server (:func:`shared_feed`), so Yahoo
    sees one batched request a minute however many people are connected.
    Failures back off exponentially and keep the last good snapshot.
    """

    def __init__(self, interval_s: float = 60.0,
                 news_every_s: float = 300.0) -> None:
        self.interval_s = interval_s
        self.news_every_s = news_every_s
        self.seed = load_seed_curves()
        self.tickers = all_tickers()
        self._snap: FeedSnapshot | None = None
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._news: tuple[dict, ...] = ()
        self._news_at = 0.0
        self._daily = None
        self._daily_at = 0.0
        self.polls = 0
        self.last_ok: float | None = None
        self.last_error: str | None = None
        self.next_poll_at: float | None = None

    # ----------------------------------------------------------- public
    def latest(self) -> FeedSnapshot | None:
        with self._lock:
            return self._snap

    def status(self) -> dict:
        return {"ok": self._snap is not None, "polls": self.polls,
                "last_ok": self.last_ok, "last_error": self.last_error,
                "next_poll_at": self.next_poll_at,
                "seed_as_of": self.seed.as_of.isoformat()}

    def bond_marks(self, codes: list[str] | None = None) -> list[sb.BondMark]:
        """Every registry bond valued at the current market.

        Before the first reading these are the archived closes, labelled SEED.
        """
        snap = self.latest()
        if snap is None:
            return sb.mark_registry(codes=codes)
        return sb.mark_registry(snap.now, snap.source, codes=codes,
                                on=max(date.today(), sb.registry_date()))

    def refresh_now(self) -> None:
        self._wake.set()

    def start(self) -> YahooRatesFeed:
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="yahoo-rates-feed")
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    # ----------------------------------------------------------- loop
    def _run(self) -> None:
        backoff = self.interval_s
        while not self._stop.is_set():
            try:
                self.poll_once()
                backoff = self.interval_s
            except Exception as exc:  # noqa: BLE001 - network is best effort
                self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                backoff = min(backoff * 2.0, 600.0)
            self.next_poll_at = time.time() + backoff
            self._wake.wait(backoff)
            self._wake.clear()

    def poll_once(self) -> FeedSnapshot:
        """One download round: daily history + intraday + (sometimes) news."""
        import yfinance as yf  # lazy: the module imports fine without it

        seed_day = self.seed.as_of
        intraday = _close_frame(yf.download(
            self.tickers, period="1d", interval="1m", auto_adjust=True,
            progress=False, threads=True))
        last: dict[str, float] = {}
        last_day: dict[str, date] = {}
        newest: float | None = None
        if intraday is not None:
            for tk in intraday.columns:
                s = intraday[tk].dropna()
                if s.empty:
                    continue
                last[tk] = float(s.iloc[-1])
                ts = s.index[-1]
                ts = ts.tz_convert("UTC") if getattr(ts, "tzinfo", None) else ts
                last_day[tk] = ts.date()
                epoch = ts.timestamp()
                newest = epoch if newest is None else max(newest, epoch)

        # Daily closes change slowly: refresh them every 15 minutes, not on
        # every poll (one batched request either way).
        if self._daily is None or time.time() - self._daily_at > 900:
            daily = _close_frame(yf.download(
                self.tickers, start=(seed_day - timedelta(days=10)).isoformat(),
                interval="1d", auto_adjust=True, progress=False, threads=True))
            recent = _close_frame(yf.download(
                self.tickers, period="5d", interval="30m", auto_adjust=True,
                progress=False, threads=True))
            self._daily = _fill_missing_days(daily, recent)
            self._daily_at = time.time()
        daily = self._daily
        ref, prev, daily_last = _daily_refs(daily, seed_day, last_day)
        for tk, v in daily_last.items():        # no intraday bar: last close
            last.setdefault(tk, v)
        if not last:
            raise RuntimeError("Yahoo returned no prices")

        if time.time() - self._news_at > self.news_every_s:
            self._news = self._fetch_news(yf) or self._news
            self._news_at = time.time()

        snap = build_snapshot(
            version=self.polls + 1, last=last, prev=prev, ref=ref,
            seed=self.seed, today=datetime.now(timezone.utc).date(),
            data_time=newest, news=self._news,
        )
        with self._lock:
            self._snap = snap
        self.polls += 1
        self.last_ok = time.time()
        self.last_error = None
        return snap

    @staticmethod
    def _fetch_news(yf) -> tuple[dict, ...]:
        search = getattr(yf, "Search", None)
        if search is None:
            return ()
        items: dict[str, dict] = {}
        for q in NEWS_QUERIES:
            try:
                for n in search(q, news_count=10).news or []:
                    title = (n.get("title") or "").strip()
                    if title and title not in items:
                        items[title] = {
                            "title": title,
                            "publisher": n.get("publisher") or "",
                            "ts": float(n.get("providerPublishTime") or 0),
                            "link": n.get("link") or "",
                        }
            except Exception:  # noqa: BLE001, S112 - headlines are a nice-to-have
                continue
        return tuple(sorted(items.values(), key=lambda d: -d["ts"])[:12])


_shared: YahooRatesFeed | None = None
_shared_lock = threading.Lock()


def shared_feed() -> YahooRatesFeed:
    """The one Yahoo poller of this server process, started on first use.

    Every page and session reads the same object, so Yahoo sees one batched
    request a minute however many people are connected.
    """
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = YahooRatesFeed()
        return _shared.start()


__all__ = [
    "TENORS", "US_YIELDS", "ETF_LADDER", "SINGLE_ETF", "EM_FX",
    "EURO_SPREAD_BETA", "FX_TICKERS", "DISPLAY", "all_tickers", "SeedCurves",
    "load_seed_curves", "ns_2y", "etf_dy_pct", "risk_move_bp",
    "compute_levels", "FeedSnapshot", "build_snapshot", "YahooRatesFeed",
    "shared_feed",
]
