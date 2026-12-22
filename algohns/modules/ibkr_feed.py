"""Interactive Brokers market data, read-only.

Talks to an **IB Gateway or TWS** that the user runs (on the Oracle VM or on
their own computer) through the ``ib_async`` library, and publishes real
bid / ask / last quotes for bonds (looked up by ISIN) and stocks.

What it does not do, on purpose: there is no order, account, position or
execution call in this file. The session is opened with ``readonly=True`` and an
empty start-up fetch, so account data is never even requested, and a test checks
that no order function is named here. Turning on "Read-Only API" in the Gateway
settings enforces the same thing on IBKR's side.

It needs a Gateway to talk to, so it cannot work on Streamlit Community Cloud.
Without one the platform simply stays on Yahoo Finance.

Configuration: ``IBKR_HOST``, ``IBKR_PORT`` (4001 live Gateway, 4002 paper),
``IBKR_CLIENT_ID``. See ``docs/ORACLE_SETUP.md``.
"""
from __future__ import annotations

import asyncio
import math
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from . import sovereign_bonds as sb

#: IBKR gives a standard account 100 simultaneous quote lines; stay below it.
MAX_LINES = 90
#: 4 = live where the account is entitled to it, otherwise delayed; outside
#: trading hours the last known quote.
MARKET_DATA_TYPE = 4

#: Yahoo suffix -> (IBKR exchange, currency) for the non-US stocks supported.
_EXCHANGES = {
    ".MI": ("BVME", "EUR"), ".DE": ("IBIS", "EUR"),
    ".PA": ("SBF", "EUR"), ".AS": ("AEB", "EUR"),
}


@dataclass(frozen=True)
class IbkrQuote:
    """One instrument's latest market data (prices as IBKR quotes them)."""

    key: str                     # ISIN for bonds, Yahoo-style symbol for stocks
    bid: float | None
    ask: float | None
    last: float | None
    close: float | None          # previous session close
    ts: float                    # epoch seconds of the last update
    delayed: bool

    @property
    def price(self) -> float | None:
        """Mid when both sides are there, otherwise the last trade."""
        if self.bid and self.ask and self.ask >= self.bid:
            return (self.bid + self.ask) / 2.0
        return self.last


def _num(x) -> float | None:
    """IBKR uses NaN for "not received" and -1 for "no quote"."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 else None


def is_isin(key: str) -> bool:
    return len(key) == 12 and key[:2].isalpha() and key[-1].isdigit() and "." not in key


def stock_spec(symbol: str) -> tuple[str, str, str] | None:
    """(IBKR symbol, exchange, currency) for a Yahoo-style symbol, or None."""
    s = symbol.strip().upper()
    for suffix, (exchange, ccy) in _EXCHANGES.items():
        if s.endswith(suffix):
            return s[: -len(suffix)], exchange, ccy
    if s.endswith((".A", ".B")):                     # US share classes
        return s.replace(".", " "), "SMART", "USD"
    if any(ch in s for ch in "^=./"):                # index, FX, other venues
        return None
    return s.replace("-", " "), "SMART", "USD"


class IbkrFeed:
    """Keeps a read-only Gateway session on a daemon thread and caches quotes.

    ``ib_factory`` exists for the tests: anything with the handful of ``IB``
    methods used below works.
    """

    def __init__(self, host: str, port: int = 4002, client_id: int = 77,
                 *, bonds: Iterable[str] | None = None,
                 ib_factory: Callable[[], object] | None = None) -> None:
        self.host, self.port, self.client_id = host, int(port), int(client_id)
        if bonds is None:
            bonds = [b.isin for b in sb.registry() if b.tenor]
        self._wanted: list[str] = list(dict.fromkeys(bonds))
        self._factory = ib_factory
        self._quotes: dict[str, IbkrQuote] = {}
        self._unknown: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.version = 0
        self.connected = False
        self.last_error: str | None = None

    # ----------------------------------------------------------- public
    def quotes(self) -> dict[str, IbkrQuote]:
        """Every quote received so far in this session, by key."""
        with self._lock:
            return dict(self._quotes)

    def want(self, keys: Iterable[str]) -> None:
        """Ask for more instruments; dropped silently once the lines are full."""
        with self._lock:
            for k in keys:
                if k not in self._wanted and len(self._wanted) < MAX_LINES:
                    self._wanted.append(k)

    def status(self) -> dict:
        with self._lock:
            n = len(self._quotes)
        return {"connected": self.connected, "quotes": n,
                "lines": len(self._wanted), "unknown": sorted(self._unknown),
                "last_error": self.last_error,
                "endpoint": f"{self.host}:{self.port}"}

    def start(self) -> "IbkrFeed":
        if not (self._thread and self._thread.is_alive()):
            self._stop.clear()
            self._thread = threading.Thread(
                target=lambda: asyncio.run(self._main()),
                daemon=True, name="ibkr-feed")
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    # ----------------------------------------------------------- session
    def _new_ib(self):
        if self._factory is not None:
            return self._factory()
        from ib_async import IB          # optional dependency, imported late
        return IB()

    async def _main(self) -> None:
        wait = 5.0
        while not self._stop.is_set():
            try:
                await self._session()
                wait = 5.0
            except ImportError as exc:
                self.last_error = f"ib_async is not installed: {exc}"
                return
            except Exception as exc:  # noqa: BLE001 - the gateway may be down
                self.last_error = (f"{type(exc).__name__}: {exc}"
                                   or type(exc).__name__)[:300]
                wait = min(wait * 2.0, 300.0)
            finally:
                self.connected = False
                with self._lock:         # never serve quotes from a dead session
                    if self._quotes:
                        self._quotes = {}
                        self.version += 1
            deadline = time.time() + wait
            while time.time() < deadline and not self._stop.is_set():
                await asyncio.sleep(0.2)

    async def _session(self) -> None:
        """One connection: subscribe to everything wanted, publish until it drops."""
        ib = self._new_ib()
        kwargs = {"readonly": True, "timeout": 10}
        if self._factory is None:
            from ib_async.ib import StartupFetchNONE
            kwargs["fetchFields"] = StartupFetchNONE     # market data only
        await ib.connectAsync(self.host, self.port, self.client_id, **kwargs)
        try:
            ib.reqMarketDataType(MARKET_DATA_TYPE)
            self.connected, self.last_error = True, None
            tickers: dict[str, object] = {}
            while ib.isConnected() and not self._stop.is_set():
                with self._lock:
                    missing = [k for k in self._wanted
                               if k not in tickers and k not in self._unknown]
                for key in missing:
                    contract = await self._resolve(ib, key)
                    if contract is None:
                        self._unknown.add(key)
                    else:
                        tickers[key] = ib.reqMktData(contract, "", False, False)
                self._publish(tickers)
                await asyncio.sleep(1.0)
        finally:
            ib.disconnect()

    async def _resolve(self, ib, key: str):
        """The IBKR contract for an ISIN or a stock symbol, or None."""
        from ib_async import Contract

        if is_isin(key):
            bond = sb.get_bond(key)
            base = {"secType": "BOND", "secIdType": "ISIN", "secId": key,
                    "currency": bond.currency if bond else ""}
            attempts = [Contract(**base, exchange="SMART"), Contract(**base)]
        else:
            spec = stock_spec(key)
            if spec is None:
                return None
            sym, exchange, ccy = spec
            attempts = [Contract(secType="STK", symbol=sym, exchange=exchange,
                                 currency=ccy)]
        for c in attempts:
            details = await ib.reqContractDetailsAsync(c)
            if details:
                return details[0].contract
        return None

    def _publish(self, tickers: dict[str, object]) -> None:
        fresh: dict[str, IbkrQuote] = {}
        for key, t in tickers.items():
            q = IbkrQuote(
                key=key, bid=_num(t.bid), ask=_num(t.ask), last=_num(t.last),
                close=_num(t.close),
                ts=t.time.timestamp() if getattr(t, "time", None) else time.time(),
                delayed=getattr(t, "marketDataType", 1) in (3, 4))
            if q.price is not None:
                fresh[key] = q
        with self._lock:
            if fresh != self._quotes:
                self._quotes = fresh
                self.version += 1


__all__ = ["IbkrFeed", "IbkrQuote", "MAX_LINES", "is_isin", "stock_spec"]
