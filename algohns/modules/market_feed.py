"""Real-market feed for the Trading Simulation (Yahoo Finance).

The simulator's curves start from **real sovereign yields** (bond quotes at the
seed date, ``algohns/data/sovereign_seed_curves.csv``). This module keeps them
real afterwards: a background thread polls Yahoo Finance about once a minute and
turns what Yahoo actually publishes into a live level for every curve point.

Yahoo has no non-US government bond yields, so each market uses the best real
signal it does have, and every point is labelled with where it came from:

* ``LIVE``  US Treasuries: CBOE yield indices ^FVX / ^TNX / ^TYX read
  directly; the 2y is the official seed 2y moved by a Nelson-Siegel fit
  through ^IRX / ^FVX / ^TNX / ^TYX (Yahoo has no clean 2y yield).
* ``ETF``   Germany per tenor from the iShares eb.rexx Bund ETFs on Xetra
  (EXHB 1.5-2.5y, EXHC 2.5-5.5y, EXHD 5.5-10.5y, EXHE 10.5y+), the UK from IGLT
  (gilts) and Japan from 2561.T (JGBs). A price move is turned into a yield
  move with the ETF's duration: ``dy = -(ln(P/P0) - carry) / D``.
* ``ETF+RISK``  Netherlands, France and the periphery: the real Bund move plus
  a spread move driven by real risk appetite (Euro Stoxx 50 and VIX).
* ``FX``    EM local curves: the real move of the currency vs USD (a weaker
  currency means higher local yields) plus a share of the US or Bund move.

Levels are therefore ``seed level + real move since the seed date``. Yahoo data
is delayed (about 15 minutes for indices and Xetra) and the ETF / FX mapping is
an approximation, so this is a realistic anchor, not a dealer screen.

Layers, as elsewhere in the platform:

* **Pure**: :func:`load_seed_curves`, :func:`ns_2y`, :func:`compute_levels` and
  :func:`build_snapshot` work on plain dicts of prices, so they are unit-tested
  offline without the network.
* **Live**: :class:`YahooRatesFeed` does the downloads on a daemon thread and
  publishes immutable :class:`FeedSnapshot` objects the world picks up.
"""
from __future__ import annotations

import csv
import math
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np

TENORS: tuple[int, ...] = (2, 5, 10, 30)
SEED_PATH = Path(__file__).resolve().parents[1] / "data" / "sovereign_seed_curves.csv"

# ---------------------------------------------------------------------------
# What to download and how to read it
# ---------------------------------------------------------------------------
#: US CBOE yield indices (quoted in percent), keyed by maturity in years.
US_YIELDS: dict[str, float] = {"^IRX": 0.25, "^FVX": 5.0, "^TNX": 10.0, "^TYX": 30.0}

#: Bund ETF per tenor: (ticker, approx. modified duration in years).
BUND_ETF: dict[int, tuple[str, float]] = {
    2: ("EXHB.DE", 1.9), 5: ("EXHC.DE", 3.9),
    10: ("EXHD.DE", 7.4), 30: ("EXHE.DE", 15.0),
}

#: Markets read from a single broad government-bond ETF (ticker, duration).
SINGLE_ETF: dict[str, tuple[str, float]] = {"GB": ("IGLT.L", 10.0),
                                            "JP": ("2561.T", 9.0)}
#: How a single broad ETF's move spreads along the curve (the ETF ~ the 10y).
SINGLE_ETF_W: dict[int, float] = {2: 0.55, 5: 0.80, 10: 1.00, 30: 1.10}

#: Euro spread loading on the real risk factor (bp of spread per bp of risk).
EURO_SPREAD_BETA: dict[str, float] = {
    "NL": 0.10, "FR": 0.60, "IT": 1.00, "ES": 0.70, "PT": 0.70, "GR": 1.10,
}
EURO_SPREAD_TENOR_W: dict[int, float] = {2: 0.60, 5: 0.85, 10: 1.00, 30: 1.10}
RISK_EQUITY, RISK_VOL = "^STOXX50E", "^VIX"

#: EM: (USD/LCY ticker, bp per +1% move of USD/LCY, beta to the reference
#: market's 10y move, reference market "US" or "DE").
EM_FX: dict[str, tuple[str, float, float, str]] = {
    "BR": ("BRL=X", 12.0, 0.6, "US"),
    "MX": ("MXN=X", 10.0, 0.7, "US"),
    "ZA": ("ZAR=X", 12.0, 0.6, "US"),
    "TR": ("TRY=X", 6.0, 0.3, "US"),
    "PL": ("PLN=X", 6.0, 0.6, "DE"),
}
EM_TENOR_W: dict[int, float] = {2: 1.00, 5: 1.00, 10: 0.95, 30: 0.90}

#: Extra real quotes shown on the desk (not used for levels).
DISPLAY: dict[str, str] = {
    "^VIX": "VIX", "^STOXX50E": "Euro Stoxx 50", "EURUSD=X": "EUR/USD",
    "BZ=F": "Brent", "ZN=F": "UST 10y fut",
}

NEWS_QUERIES: tuple[str, ...] = ("bond yields", "central bank rates")


def all_tickers() -> list[str]:
    """Every Yahoo symbol the feed downloads, deduplicated, stable order."""
    out: list[str] = list(US_YIELDS)
    out += [t for t, _ in BUND_ETF.values()]
    out += [t for t, _ in SINGLE_ETF.values()]
    out += [RISK_EQUITY, RISK_VOL]
    out += [v[0] for v in EM_FX.values()]
    out += list(DISPLAY)
    seen: set[str] = set()
    return [t for t in out if not (t in seen or seen.add(t))]


# ---------------------------------------------------------------------------
# Seed curves (real levels at the seed date)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SeedCurves:
    """Real yield curves at the seed date, plus the provenance of each point."""

    curves: dict[str, dict[int, float]]          # code -> tenor -> yield %
    refs: dict[str, dict[int, str]]              # code -> tenor -> "ISIN ... (source)"
    as_of: date                                  # reference date for "move since"


def load_seed_curves(path: Path | str | None = None) -> SeedCurves:
    """Read the seed CSV. ``as_of`` is the bond-quote date most points share."""
    path = Path(path) if path else SEED_PATH
    curves: dict[str, dict[int, float]] = {}
    refs: dict[str, dict[int, str]] = {}
    dates: dict[str, int] = {}
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            code, tenor = row["country"].strip(), int(row["tenor"])
            curves.setdefault(code, {})[tenor] = float(row["yield_pct"])
            refs.setdefault(code, {})[tenor] = (
                f"{row['ref']} · {row['source']} · {row['as_of']}")
            dates[row["as_of"]] = dates.get(row["as_of"], 0) + 1
    as_of = (date.fromisoformat(max(dates, key=dates.get)) if dates
             else datetime.now(timezone.utc).date())
    return SeedCurves(curves=curves, refs=refs, as_of=as_of)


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


def compute_levels(
    px: dict[str, float], ref: dict[str, float], seed: SeedCurves, years: float,
) -> tuple[dict[str, dict[int, float]], dict[str, str]]:
    """Real-market level of every curve point at the prices ``px``.

    ``ref`` are the prices at the seed date and ``years`` the time elapsed since
    it (for the ETF carry correction). Returns ``(levels, source_labels)``.
    Anything a missing price would need falls back to the seed level, labelled
    ``SEED``, so a partial download never breaks the world.
    """
    curves = seed.curves
    levels: dict[str, dict[int, float]] = {}
    src: dict[str, str] = {}

    # ---- US: real yields straight from the CBOE indices ----
    # 5y / 10y / 30y are read directly. Yahoo has no clean 2y yield (^IRX is a
    # 3-month bill), so the 2y is the seed's official 2y moved by the change in
    # a Nelson-Siegel 2y fitted through the indices since the seed date.
    us_pts = {m: px.get(t) for t, m in US_YIELDS.items()}
    us_ref = {m: ref.get(t) for t, m in US_YIELDS.items()}
    us_seed = curves.get("US", {})
    if all(us_pts.get(m) for m in (5.0, 10.0, 30.0)):
        ns_now, ns_ref = ns_2y(us_pts), ns_2y(us_ref)
        y2 = us_seed.get(2, float("nan"))
        if ns_now is not None and ns_ref is not None:
            y2 += ns_now - ns_ref
        levels["US"] = {2: y2, 5: us_pts[5.0], 10: us_pts[10.0],
                        30: us_pts[30.0]}
        src["US"] = "LIVE"
    elif us_seed:
        levels["US"] = dict(us_seed)
        src["US"] = "SEED"
    # US 10y move since the seed date (reference for EM betas).
    us10_move = 0.0
    if px.get("^TNX") and ref.get("^TNX"):
        us10_move = px["^TNX"] - ref["^TNX"]

    # ---- Germany: per-tenor Bund ETF moves ----
    de_seed = curves.get("DE", {})
    de_dy: dict[int, float] = {}
    for t, (tk, dur) in BUND_ETF.items():
        dy = etf_dy_pct(px.get(tk), ref.get(tk), dur, de_seed.get(t, 3.0), years)
        if dy is not None:
            de_dy[t] = dy
    if de_dy:
        # A missing bucket borrows its nearest neighbour's move.
        for t in TENORS:
            if t not in de_dy:
                near = min(de_dy, key=lambda k: abs(k - t))
                de_dy[t] = de_dy[near]
        levels["DE"] = {t: de_seed[t] + de_dy[t] for t in TENORS if t in de_seed}
        src["DE"] = "ETF"
    elif de_seed:
        de_dy = {t: 0.0 for t in TENORS}
        levels["DE"] = dict(de_seed)
        src["DE"] = "SEED"

    # ---- Euro core / periphery: Bund move + risk-driven spread move ----
    risk_bp = risk_move_bp(px, ref)
    have_risk = bool(px.get(RISK_EQUITY) or px.get(RISK_VOL))
    for code, beta in EURO_SPREAD_BETA.items():
        cs = curves.get(code)
        if not cs:
            continue
        levels[code] = {
            t: cs[t] + de_dy.get(t, 0.0)
            + beta * risk_bp * EURO_SPREAD_TENOR_W[t] / 100.0
            for t in TENORS if t in cs
        }
        src[code] = ("ETF+RISK" if src.get("DE") == "ETF" and have_risk
                     else src.get("DE", "SEED"))

    # ---- UK / Japan: one broad ETF, spread along the curve ----
    for code, (tk, dur) in SINGLE_ETF.items():
        cs = curves.get(code)
        if not cs:
            continue
        dy = etf_dy_pct(px.get(tk), ref.get(tk), dur, cs.get(10, 3.0), years)
        if dy is None:
            levels[code], src[code] = dict(cs), "SEED"
            continue
        levels[code] = {t: cs[t] + dy * SINGLE_ETF_W[t] for t in TENORS if t in cs}
        src[code] = "ETF"

    # ---- EM: currency move + share of the US / Bund move ----
    de10_move = de_dy.get(10, 0.0)
    for code, (tk, fx_bp, rate_beta, ref_mkt) in EM_FX.items():
        cs = curves.get(code)
        if not cs:
            continue
        fx = _ret_pct(px.get(tk), ref.get(tk))
        rates = rate_beta * (us10_move if ref_mkt == "US" else de10_move)
        if fx is None:
            levels[code] = {t: cs[t] + rates for t in TENORS if t in cs}
            src[code] = "SEED"
            continue
        move = fx * fx_bp / 100.0 + rates          # percentage points
        levels[code] = {t: cs[t] + move * EM_TENOR_W[t] for t in TENORS if t in cs}
        src[code] = "FX"

    # ---- anything else: seed as-is ----
    for code, cs in curves.items():
        if code not in levels:
            levels[code], src[code] = dict(cs), "SEED"
    return levels, src


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class FeedSnapshot:
    """One published state of the real market, immutable once built."""

    version: int
    fetched_at: float                            # wall clock of the poll
    data_time: float | None                      # newest market timestamp used
    now: dict[str, dict[int, float]]             # live levels, %
    prev_close: dict[str, dict[int, float]]      # levels at the previous close, %
    source: dict[str, str]                       # per-country provenance label
    quotes: dict[str, float] = field(default_factory=dict)      # display quotes
    quote_chg_pct: dict[str, float] = field(default_factory=dict)
    news: tuple[dict, ...] = ()


def build_snapshot(
    *, version: int, last: dict[str, float], prev: dict[str, float],
    ref: dict[str, float], seed: SeedCurves, today: date,
    data_time: float | None, news: tuple[dict, ...] = (),
    fetched_at: float | None = None,
) -> FeedSnapshot:
    """Combine latest, previous-close and seed-date prices into a snapshot."""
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
        quotes=quotes, quote_chg_pct=chg, news=news,
    )


# ---------------------------------------------------------------------------
# Yahoo plumbing (network; kept thin and defensive)
# ---------------------------------------------------------------------------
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
    """Close at the seed date and at the previous session, per ticker."""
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

    One instance is shared by every session (the page keeps it in
    ``st.cache_resource``), so Yahoo sees one batched request a minute however
    many people are trading. Failures back off exponentially and keep the last
    good snapshot.
    """

    def __init__(self, interval_s: float = 60.0, news_every_s: float = 300.0,
                 seed_path: Path | str | None = None) -> None:
        self.interval_s = interval_s
        self.news_every_s = news_every_s
        self.seed = load_seed_curves(seed_path)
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
            self._daily = _close_frame(yf.download(
                self.tickers, start=(seed_day - timedelta(days=10)).isoformat(),
                interval="1d", auto_adjust=True, progress=False, threads=True))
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


__all__ = [
    "TENORS", "SEED_PATH", "US_YIELDS", "BUND_ETF", "SINGLE_ETF", "EM_FX",
    "EURO_SPREAD_BETA", "DISPLAY", "all_tickers", "SeedCurves",
    "load_seed_curves", "ns_2y", "etf_dy_pct", "risk_move_bp",
    "compute_levels", "FeedSnapshot", "build_snapshot", "YahooRatesFeed",
]
