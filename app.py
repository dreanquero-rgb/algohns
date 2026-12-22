"""Algohns V12: Streamlit entry point (login, home page, navigation). Run with:

    streamlit run app.py

Uses the modern ``st.navigation`` API for a fast, single-process multipage app.
"""
from __future__ import annotations

import os

import pandas as pd
import streamlit as st

from algohns import __version__
from algohns.config import get_settings
from algohns.config.settings import DEFAULT_PASSCODE
from algohns.ui import GOLD, inject_theme

st.set_page_config(
    page_title="Algohns",
    page_icon="🅰️",
    layout="wide",
    initial_sidebar_state="expanded",
)

# --- Secrets bridge ----------------------------------------------------------
# The platform reads configuration from environment variables (locally via a
# .env file). On Streamlit Community Cloud there is no .env — secrets live in
# st.secrets — so copy any that are set there into the environment before the
# shared settings object is built. Nothing here is overwritten if it is already
# set, so local .env behaviour is unchanged, and missing secrets are simply
# skipped (the app still runs, features that need a key just show "not set").
_SECRET_KEYS = (
    "ALPACA_API_KEY", "ALPACA_SECRET_KEY",
    "ALPACA_PM_API_KEY", "ALPACA_PM_SECRET_KEY", "ALPACA_PAPER", "ALPACA_BASE_URL",
    "IBKR_HOST", "IBKR_PORT", "IBKR_CLIENT_ID", "REDIS_URL", "DEFAULT_TAX_RESIDENCE",
    "ALGO_AUTO_REBALANCE", "ALGO_STRATEGY", "ALGO_REBALANCE_CRON",
    "ALGO_TARGET_WEIGHTS", "ALGO_SYNC_INTERVAL", "ALGO_ALLOW_CODE_EXEC",
    "ALGO_APP_PASSCODE",
)
try:
    for _k in _SECRET_KEYS:
        if _k not in os.environ:
            _v = st.secrets.get(_k)  # raises if no secrets file exists at all
            if _v is not None:
                os.environ[_k] = str(_v)
    get_settings.cache_clear()  # rebuild settings now that the env is populated
except Exception:  # noqa: BLE001 - no secrets locally is the normal case
    pass

inject_theme()


# ---------------------------------------------------------------------------
# Private access gate
# ---------------------------------------------------------------------------
def _require_login() -> None:
    """Passcode gate that keeps the whole dashboard — and especially the code
    editor and code execution — private.

    A public URL that could run edited Python would be an RCE and a key-exposure
    hole, so nothing renders until the creator code is entered. The code is read
    from ``ALGO_APP_PASSCODE`` (host secret / env var) and falls back to a
    built-in default only so the app works out of the box. **Set the secret on
    your host for real privacy** — the repo default is visible to anyone.
    """
    if st.session_state.get("_authed"):
        return

    expected = (os.environ.get("ALGO_APP_PASSCODE") or "").strip()
    try:
        _s = st.secrets.get("ALGO_APP_PASSCODE")  # raises if no secrets file
        if _s:
            expected = str(_s).strip()
    except Exception:  # noqa: BLE001 - no secrets locally is normal
        pass
    expected = expected or DEFAULT_PASSCODE

    _, mid, _ = st.columns([1, 2, 1])
    with mid:
        st.markdown('<span class="algohns-badge">Algohns · area privata</span>',
                    unsafe_allow_html=True)
        st.title("🔒 Accesso")
        st.caption("Inserisci il codice creatore per entrare.")
        # A form sends the code together with the click, and lets Enter submit.
        with st.form("_login", border=False):
            code = st.text_input(
                "Codice", type="password", key="_login_code",
                label_visibility="collapsed", placeholder="Codice creatore",
            )
            entered = st.form_submit_button("Entra", type="primary", width="stretch")
        if entered:
            if code and code.strip() == expected:
                st.session_state["_authed"] = True
                # Being behind this gate is what makes running edited code safe,
                # so unlock the sandbox for this now-private instance.
                os.environ["ALGO_ALLOW_CODE_EXEC"] = "true"
                get_settings.cache_clear()
                st.rerun()
            else:
                st.error("Codice errato.")
    st.stop()


_require_login()

with st.sidebar:
    if st.button("🔓 Esci", key="_logout", width="stretch"):
        for _k in ("_authed", "_login_code"):
            st.session_state.pop(_k, None)
        st.rerun()


# ---------------------------------------------------------------------------
# Home / Control Center
# ---------------------------------------------------------------------------
def _quotes_status() -> list[tuple[str, str, str]]:
    """(name, state, detail) of each market data source."""
    from algohns.modules.quotes import live_market

    settings = get_settings()
    now = live_market().status()
    if now["ok"]:
        at = pd.Timestamp(now["last_ok"], unit="s", tz="UTC").tz_convert("Europe/Rome")
        yahoo = ("Connected", f"Last read {at:%H:%M:%S}, every 60 seconds")
    elif now["last_error"]:
        yahoo = ("Not reachable", str(now["last_error"])[:120])
    else:
        yahoo = ("Connecting…", "First read in progress")
    ib = now["ibkr"]
    if ib is None:
        why = settings.ibkr_blocked_reason
        ibkr = (("Off", f"Gateway set, but {why}") if why else
                ("Not set", "Needs your own IB Gateway, see docs/ORACLE_SETUP.md"))
    elif ib["connected"]:
        ibkr = ("Connected", f"{ib['quotes']} instruments quoted, read-only")
    else:
        ibkr = ("Not reachable", str(ib["last_error"] or "Waiting for the gateway")[:120])
    return [("Yahoo Finance", *yahoo), ("Interactive Brokers", *ibkr)]


@st.fragment(run_every=20)
def _quotes_panel() -> None:
    sources = _quotes_status()
    for col, (name, state, detail) in zip(st.columns(len(sources)), sources):
        col.metric(name, state)
        col.caption(detail)


def home() -> None:
    settings = get_settings()
    st.markdown(f'<span class="algohns-badge">Algohns {__version__}</span>',
                unsafe_allow_html=True)
    st.title("Algohns")
    st.caption(
        "Government bonds of 18 countries, live marks and curves · Alpaca paper "
        "trading · portfolio optimization · RFQ trading simulator · world "
        "stress test."
    )
    if settings.uses_default_passcode:
        st.warning("The login code is the default one, printed in a public "
                   "repository: anyone can enter. Set your own in the "
                   "`ALGO_APP_PASSCODE` secret of the host.")

    st.markdown("#### Market data")
    _quotes_panel()

    st.markdown("#### Paper accounts")
    c = st.columns(3)
    c[0].metric("Alpaca, HFT", "Keys set" if settings.alpaca_configured else "Not set")
    c[1].metric("Alpaca, Portfolio",
                "Keys set" if settings.alpaca_pm_dedicated
                else "Shared with HFT" if settings.alpaca_configured else "Not set")
    c[2].metric("Real money", "Locked")

    st.divider()
    cards = [
        ("Bond Yield & Tax", "169 government bonds valued live, net yield after "
                             "tax, duration, curves and spreads."),
        ("Portfolio & Rebalance", "Risk profile, stock screening on measured "
                                  "figures, orders on the paper account."),
        ("Backtest & Optimize", "Max Sharpe, minimum variance, risk parity, "
                                "Black-Litterman, S&P 500 since 1871."),
        ("World Simulation", "World events, supply-chain contagion and their "
                             "effect on a portfolio."),
        ("HFT Engine", "Intraday strategies on 1-minute bars, with stops and "
                       "risk limits."),
        ("Trading Simulation", "Request a price, hit or lift the dealers, "
                               "follow your P&L."),
    ]
    for row in (cards[:3], cards[3:]):
        for col, (name, desc) in zip(st.columns(3), row):
            col.markdown(f'<div class="algohns-card"><b>{name}</b><br>'
                         f'<small>{desc}</small></div>', unsafe_allow_html=True)

    st.divider()
    st.markdown("#### Data shipped with the app")
    from algohns.modules.reference_data import available
    data = list(available().items())
    for col, (name, value) in zip(st.columns(len(data)), data):
        col.metric(name, value)

    with st.expander("⚙️ Configuration (secrets masked)"):
        st.json(settings.masked())
        st.caption("Set these as secrets of the host, or in a local `.env` file "
                   "copied from `.env.example`.")

    st.markdown(
        f"<small style='color:{GOLD}'>Real-money execution is locked platform-wide. "
        "All trading is Alpaca paper only.</small>",
        unsafe_allow_html=True,
    )


# ---------------------------------------------------------------------------
# Navigation
# ---------------------------------------------------------------------------
# Apply any saved Code Studio edits to the live engines (private instance only;
# a broken override is skipped, never activated, so it can't break the app).
try:
    from algohns.core.code_store import activate_overrides
    activate_overrides()
except Exception:  # noqa: BLE001 - overrides are a convenience, never fatal
    pass

pages = {
    "① Portfolio Management": [
        st.Page(home, title="Control Center", icon="🏦", default=True),
        st.Page("algohns/app_pages/1_bond_engine.py", title="Bond Yield & Tax", icon="📈"),
        st.Page("algohns/app_pages/2_auto_trading.py", title="Portfolio & Rebalance", icon="📊"),
        st.Page("algohns/app_pages/3_backtest_suite.py", title="Backtest & Optimize", icon="🧪"),
        st.Page("algohns/app_pages/6_world_simulation.py", title="World Simulation", icon="🌍"),
    ],
    "② Auto-Trading · HFT": [
        st.Page("algohns/app_pages/7_hft_autotrading.py", title="HFT Engine", icon="🤖"),
    ],
    "⚡ Trading Floor": [
        st.Page("algohns/app_pages/9_trading_simulation.py", title="Trading Simulation", icon="⚡"),
    ],
    "🧩 Developer": [
        st.Page("algohns/app_pages/8_code_studio.py", title="Code Studio", icon="⌨️"),
    ],
}

nav = st.navigation(pages, position="sidebar")
nav.run()
