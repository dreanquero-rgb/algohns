"""Standalone 24/7 trading runner for the Oracle Always-Free VM (no Celery).

Loops on a fixed interval and trades the **enabled** strategies from the shared
strategy store:

* **HFT** (section ``HFT``) — on 1-minute bars, on the main Alpaca account;
  long when the signal turns +1 and flat, close when it turns -1 and held,
  within the limits of the risk profile saved on the HFT page.
* **PM** (section ``PM``) — a once-a-day rebalance at the open, on the PM
  account (``ALPACA_PM_*`` with fallback), re-screening the saved rules.

Everything is paper-only (the engine refuses a live client). Trading is OFF
unless ``ALGO_WORKER_ENABLED=true``, so merely starting the worker never places
an order — it logs what it *would* do instead.

Run on the VM:
    python -m algohns.workers.runner              # loop forever
    python -m algohns.workers.runner --once       # one cycle, then exit
    python -m algohns.workers.runner --once --dry # decide only, send nothing
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import time

import pandas as pd

from ..config import get_settings
from ..core import strategy_store as store
from ..core.data_providers import get_market_data
from ..modules import fundamentals, hft_risk, pm_screen
from ..modules import hft_strategies as hft
from ..modules.alpaca_execution import AlpacaExecutionEngine, OrderTicket

log = logging.getLogger("algohns.runner")


def _truthy(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _close_series(raw: pd.DataFrame, symbol: str) -> pd.Series | None:
    """One symbol's closes, or None when the download has no bars for it."""
    if raw is None or raw.empty or symbol not in raw.columns:
        return None
    s = pd.to_numeric(raw[symbol], errors="coerce").dropna()
    return None if s.empty else s


def run_hft_cycle(dry: bool, state: dict | None = None) -> dict:
    """One HFT pass over every enabled HFT strategy (main account).

    The bars of every strategy are downloaded in one request, stops run first,
    and a stock traded once in a cycle is left alone by the other strategies.
    """
    state = {} if state is None else state
    settings = get_settings()
    if not settings.alpaca_configured:
        return {"hft": "skipped: main Alpaca keys not set"}
    strategies = [s for s in store.list_strategies("HFT") if s.enabled]
    if not strategies:
        return {"hft": "no enabled HFT strategies"}
    eng = AlpacaExecutionEngine()  # main account == HFT
    clock = eng.clock()
    if not clock.get("is_open", False):
        return {"hft": "skipped: market closed", "next_open": clock.get("next_open")}

    today = dt.date.today().isoformat()
    if state.get("stop_day") != today:
        state["stop_day"], state["stopped"] = today, set()
    risk = hft_risk.load_profile()
    equity = float(eng.account().get("equity", 0) or 0)
    held = hft_risk.holdings_from(eng.positions())
    working = eng.open_order_keys()
    done = {sym for sym, _ in working}      # an order on it is still open

    def send(tickets: list[OrderTicket], who: str) -> int:
        sent = 0
        for t in tickets:
            if t.symbol in done:
                continue
            if not dry:
                try:
                    eng.submit_order(t)
                except Exception as exc:  # noqa: BLE001
                    log.warning("HFT %s %s: order error %s", who, t.symbol, exc)
                    continue
            done.add(t.symbol)
            sent += 1
            if t.side == "sell":
                held.pop(t.symbol, None)
            else:                           # counts towards the next strategy
                held[t.symbol] = hft_risk.Holding(0.0, float(t.notional or 0), None)
        return sent

    stops = hft_risk.stop_orders(held, risk)
    n_stops = send(stops, "stop")
    state["stopped"] |= {t.symbol for t in stops}

    symbols = sorted({s for strat in strategies for s in strat.params.get("symbols", [])})
    try:
        bars = get_market_data().history(symbols, period="5d", interval="1m")
    except Exception as exc:  # noqa: BLE001
        return {"hft": f"no 1-minute bars: {exc}", "stops": n_stops}
    closes = {s: c for s in symbols if (c := _close_series(bars, s)) is not None}
    vols = {s: hft_risk.annual_vol_pct(c) for s, c in closes.items()}

    results = []
    for strat in strategies:
        p = strat.params
        run_params = {k: v for k, v in p.items()
                      if k not in ("builtin", "symbols", "notional", "select")}
        signals: dict[str, int] = {}
        for sym in p.get("symbols", []):
            if sym not in closes:
                continue
            try:
                signals[sym] = hft.latest_signal(p.get("builtin"), closes[sym], run_params)
            except Exception as exc:  # noqa: BLE001
                log.warning("HFT %s %s: signal error %s", strat.name, sym, exc)
        tickets, refused = hft_risk.signal_orders(
            signals, held, float(p.get("notional", 1000)), risk, equity, vols,
            blocked=done | state["stopped"])
        results.append({"strategy": strat.name, "signals": signals,
                        "orders": send(tickets, strat.name),
                        "held_back": refused, "dry": dry})
    return {"hft": results, "stops": n_stops}


def run_pm_daily(dry: bool, state: dict) -> dict:
    """Once-a-day rebalance of every enabled PM strategy (PM account)."""
    settings = get_settings()
    key, secret = settings.pm_alpaca_keys()
    if not (key and secret):
        return {"pm": "skipped: PM Alpaca keys not set"}
    eng = AlpacaExecutionEngine(key, secret)
    clock = eng.clock()
    if not clock.get("is_open", False):
        return {"pm": "skipped: market closed"}
    today = dt.date.today().isoformat()
    if state.get("pm_last") == today:
        return {"pm": "skipped: already rebalanced today"}

    strategies = [s for s in store.list_strategies("PM") if s.enabled]
    if any(not s.params.get("full_db") for s in strategies):
        fundamentals.refresh_if_older_than(days=7)
    results = []
    for strat in strategies:
        try:
            weights = pm_screen.weights_from_params(strat.params)
        except Exception as exc:  # noqa: BLE001
            results.append({"strategy": strat.name, "error": str(exc)})
            continue
        if not weights:
            results.append({"strategy": strat.name, "skip": "empty screen"})
            continue
        if dry:
            results.append({"strategy": strat.name, "n": len(weights), "dry": True})
        else:
            try:
                plan = eng.rebalance_to_weights(weights, dry_run=False,
                                                close_untracked=True)
                results.append({"strategy": strat.name, "n": len(weights),
                                "orders": len(plan)})
            except Exception as exc:  # noqa: BLE001
                results.append({"strategy": strat.name, "error": str(exc)})
    state["pm_last"] = today
    return {"pm": results or "no enabled PM strategies"}


def main() -> None:
    ap = argparse.ArgumentParser(description="Algohns 24/7 trading runner")
    ap.add_argument("--once", action="store_true", help="run one cycle then exit")
    ap.add_argument("--dry", action="store_true", help="decide only, send nothing")
    ap.add_argument("--interval", type=int,
                    default=int(os.getenv("ALGO_WORKER_INTERVAL", "60") or 60),
                    help="seconds between HFT cycles (default 60)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    enabled = _truthy("ALGO_WORKER_ENABLED", False)
    dry = args.dry or not enabled
    if not enabled:
        log.warning("ALGO_WORKER_ENABLED is not true → DRY mode "
                    "(no orders will be sent). Set it to true on the VM to trade.")

    state: dict = {}
    while True:
        try:
            log.info("%s", run_hft_cycle(dry, state))
            log.info("%s", run_pm_daily(dry, state))
        except Exception as exc:  # noqa: BLE001
            log.exception("cycle error: %s", exc)
        if args.once:
            break
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    main()
