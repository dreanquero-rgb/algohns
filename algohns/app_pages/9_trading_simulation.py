"""Streamlit page, Trading Simulation (live sovereign-curve RFQ desk).

A practice trading floor. A background world (:mod:`algohns.modules.rate_world`)
moves 18 sovereign **yield curves** (2y / 5y / 10y / 30y) in real time and fires
geopolitical shocks that steepen, flatten or shift whole curves and ripple
through correlated clusters. The trader picks a curve point, fires an RFQ, reads
the dealer panel and does **hit / lift / pass** before the quote fades and the
market moves away. The **trader P&L updates on every transaction** and keeps
marking open positions live; a **lifetime scoreboard** persists across sessions.

Why the fragments: Streamlit re-runs the whole script on every click, but a
trading floor must keep moving on its own. The world ticks on its own thread,
and two ``st.fragment(run_every=...)`` islands redraw the live board and the RFQ
desk on a timer. The world lives in ``st.cache_resource`` so it survives those
re-runs — exactly one world per session.

Real market: every curve point is a real government bond (ISIN, coupon,
maturity) starting from its real closing yield. In "Mercato reale" mode the
curves follow :func:`algohns.modules.quotes.live_market`: Interactive Brokers
quotes when a Gateway is configured, Yahoo Finance otherwise. Dealers are
simulated and nothing trades real money.
"""
from __future__ import annotations

import time

import numpy as np
import pandas as pd
import streamlit as st

from algohns.config import get_settings
from algohns.core import persistence
from algohns.modules import sovereign_bonds as sb
from algohns.modules.quotes import LiveMarket, live_market
from algohns.modules.rate_world import REGIONS, RateWorld
from algohns.modules.rfq_sim import (
    TENOR_LIQUIDITY, Blotter, generate_quotes, local_face_mm,
)
from algohns.ui import GREEN, RED, code_panel, header, paper_lock_banner

MONTHS = ("gen", "feb", "mar", "apr", "mag", "giu",
          "lug", "ago", "set", "ott", "nov", "dic")


def _day(d) -> str:
    return f"{d.day} {MONTHS[d.month - 1]} {d.year}"


SEED_DAY = _day(sb.registry_date())

header(
    "Trading Simulation",
    "Live sovereign-curve RFQ desk: curves move, geopolitics strikes, "
    "you hit / lift / pass before the quote fades.",
    badge="Simulation",
)
paper_lock_banner()
st.caption(
    f"Titoli di Stato veri di 18 paesi (ISIN, cedola, scadenza), chiusure reali "
    f"del {SEED_DAY} (fonte {sb.SOURCE}), poi mossi in tempo reale da Interactive "
    "Brokers se collegato, altrimenti da Yahoo Finance (ritardo tipico ~15 min). "
    "Dealer simulati, solo paper."
)

QUOTE_LIFE_DEFAULT = 12.0   # seconds a dealer panel stays firm (overridable in sidebar)
SCORE_KEY = "trading_sim_score"
BUND_HELP = "Verde = rendimento in calo (prezzo su). Rosso = rendimento in salita."


# ---------------------------------------------------------------------------
# World singleton (survives Streamlit re-runs) + per-session trader state
# ---------------------------------------------------------------------------
@st.cache_resource(show_spinner=False)
def _world(seed: int) -> RateWorld:
    """One live world per seed, already ticking on its background thread."""
    return RateWorld(seed=seed).attach_feed(live_market()).start()


_LIFE_DEFAULT = {"trades": 0, "realized": 0.0, "edge_sum": 0.0,
                 "good": 0, "best_trade": 0.0}

ss = st.session_state
ss.setdefault("ts_seed", 7)
ss.setdefault("ts_blotter", Blotter())
ss.setdefault("ts_qrng", np.random.default_rng(12345))
ss.setdefault("ts_rfq", None)           # active RFQ: dict or None
ss.setdefault("ts_flash", None)         # last-fill confirmation message
ss.setdefault("ts_life", {**_LIFE_DEFAULT, **(persistence.load_state(SCORE_KEY) or {})})

feed = live_market()
world = _world(ss["ts_seed"])

SRC_STYLE = {   # provenance badge per curve: label, colour, tooltip
    "IBKR": ("IBKR", "#D81222", "Quotazione diretta del titolo da Interactive Brokers"),
    "LIVE": ("LIVE", "#16C784", "Rendimenti reali Yahoo (CBOE ^FVX/^TNX/^TYX)"),
    "ETF": ("ETF", "#3B82F6", "Movimento reale degli ETF sui titoli di Stato di quel paese"),
    "ETF+RISK": ("ETF+R", "#8B5CF6", "Bund reale + spread mosso da VIX ed Euro Stoxx reali"),
    "FX": ("FX", "#F59E0B", "Tassi USA reali + movimento reale della valuta: la stima più debole"),
    "SEED": ("SEED", "#8A9099", f"Chiusura reale del {SEED_DAY}, in attesa di dati live"),
    "SIM": ("SIM", "#5A616B", "Simulazione pura dal livello reale di partenza"),
}


def _badge(src: str) -> str:
    label, color, tip = SRC_STYLE.get(src, SRC_STYLE["SIM"])
    return (f"<span title='{tip}' style='border:1px solid {color};color:{color};"
            f"border-radius:4px;padding:0 4px;font-size:.6rem;font-weight:700'>"
            f"{label}</span>")


def _clock(ts: float | None) -> str:
    """Epoch seconds as Italian local time (falls back to UTC)."""
    if not ts:
        return "n/d"
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(ts, ZoneInfo("Europe/Rome")).strftime("%H:%M")
    except Exception:  # noqa: BLE001 - no tz database on the host
        return time.strftime("%H:%M UTC", time.gmtime(ts))


# ---------------------------------------------------------------------------
# Controls
# ---------------------------------------------------------------------------
with st.sidebar:
    st.markdown("### ⚡ Desk controls")
    mode = st.radio(
        "Fonte prezzi", ["📡 Mercato reale", "🎲 Simulazione pura"],
        key="ts_mode",
        help="Reale: le curve seguono i dati IBKR / Yahoo Finance e il rumore "
             "intraday gira attorno al livello vero. Simulazione: partono dai "
             "livelli reali e poi vanno per conto loro.",
    )
    live = mode.startswith("📡")
    sim_shocks = st.toggle(
        "Shock geopolitici simulati", value=not live, key=f"ts_shocks_{live}",
        help="Eventi inventati (etichetta SIM) sopra al mercato. In modalità "
             "reale sono spenti di default: le notizie vere arrivano da Yahoo.",
    )
    difficulty = st.select_slider(
        "Regime", options=["Calmo", "Normale", "Volatile"], value="Normale",
        help="Scala il rumore intraday e la frequenza degli shock simulati.",
    )
    size_mm = st.number_input(
        "Size RFQ (mln, controvalore €)", min_value=0.5, max_value=50.0,
        value=2.0, step=0.5,
        help="Nominale espresso in euro per tutti i paesi, così il P&L è "
             "confrontabile. Il riquadro RFQ mostra il nominale in valuta locale. "
             "Il cambio si considera coperto.")
    n_dealers = st.slider("Dealer interpellati", 3, 10, 8)
    quote_life = st.slider("Durata quota (s)", 5, 30, int(QUOTE_LIFE_DEFAULT),
                           help="Per quanto restano ferme le quote dei dealer.")
    paused = st.toggle("⏸ Pausa mercato", value=False)
    cols = st.columns(2)
    if cols[0].button("🔄 Reset mondo", width="stretch"):
        world.stop()
        _world.clear()
        ss["ts_seed"] = int(ss["ts_seed"]) + 1
        ss["ts_rfq"] = None
        ss["ts_flash"] = None
        st.rerun()
    if cols[1].button("🧹 Reset book", width="stretch"):
        ss["ts_blotter"] = Blotter()
        ss["ts_rfq"] = None
        ss["ts_flash"] = None
        st.rerun()

    if live:
        fst = feed.status()
        if fst["ok"]:
            st.caption(f"📡 Yahoo aggiornato alle {_clock(fst['last_ok'])} · "
                       f"{fst['polls']} letture · nuova lettura ogni 60s")
        elif fst["last_error"]:
            st.caption("📡 Yahoo non raggiungibile, uso i livelli reali al "
                       f"{SEED_DAY}. Errore: {fst['last_error'][:120]}")
        else:
            st.caption("📡 Collegamento a Yahoo Finance in corso…")
        ib = fst["ibkr"]
        if ib is None and get_settings().ibkr_blocked_reason:
            st.caption("🏦 IBKR spento: con il codice di accesso predefinito le "
                       "quotazioni non sono riservate a te. Imposta "
                       "`ALGO_APP_PASSCODE`.")
        elif ib is None:
            st.caption("🏦 IBKR non collegato: serve un IB Gateway acceso "
                       "(istruzioni in docs/ORACLE_SETUP.md).")
        elif ib["connected"]:
            st.caption(f"🏦 IBKR collegato: {ib['quotes']} titoli quotati su "
                       f"{ib['lines']} richiesti")
        else:
            st.caption(f"🏦 IBKR non raggiungibile: {(ib['last_error'] or 'attendo')[:120]}")
        if st.button("↻ Aggiorna dati reali ora", width="stretch"):
            feed.refresh_now()

world.set_live(live)
world.sim_events = bool(sim_shocks)
world.set_difficulty(difficulty)
world.paused = bool(paused)
ss["ts_size_cache"] = size_mm
ss["ts_dealers_cache"] = n_dealers
ss["ts_quote_life"] = float(quote_life)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _eur(x: float) -> str:
    return f"{'+' if x >= 0 else '−'}€{abs(x):,.0f}"


def _tint(value: float, *, up_is_good_green: bool = True) -> str:
    """Color for a signed number. For yields, down (negative) = green."""
    if abs(value) < 1e-9:
        return "#8A9099"
    good = (value < 0) if up_is_good_green else (value > 0)
    return GREEN if good else RED


# ---------------------------------------------------------------------------
# Live board: P&L banner + market tape + event ticker (auto-refreshing)
# ---------------------------------------------------------------------------
@st.fragment(run_every=0.6)
def live_board() -> None:
    snap = world.snapshot()
    rows = snap["rows"]
    marks = world.marks()
    bl: Blotter = ss["ts_blotter"]

    realized = bl.realized_eur
    unreal = bl.unrealized_eur(marks)
    total = realized + unreal
    stats = bl.stats()

    # ---- P&L banner (updates every transaction, and live in between) ----
    st.markdown(
        f"<div style='font-size:.72rem;letter-spacing:.14em;color:#8A9099;"
        f"text-transform:uppercase'>Trader P&amp;L</div>"
        f"<div style='font-size:2.2rem;font-weight:800;line-height:1.1;"
        f"color:{_tint(total, up_is_good_green=False)}'>{_eur(total)}</div>",
        unsafe_allow_html=True,
    )
    m = st.columns(5)
    m[0].metric("Realizzato", _eur(realized))
    m[1].metric("Non realizzato", _eur(unreal))
    m[2].metric("Trade", stats["n_trades"])
    m[3].metric("Edge+ rate", f"{stats['edge_hit_rate']*100:.0f}%")
    m[4].metric("Regime", snap["difficulty"])

    fs = feed.latest() if snap["live"] else None
    if snap["live"]:
        if fs is None:
            st.caption("📡 In attesa della prima lettura Yahoo: per ora curve ai "
                       f"livelli reali del {SEED_DAY}.")
        else:
            st.markdown(
                f"<div style='font-size:.7rem;color:#8A9099;margin-top:6px'>"
                f"📡 MERCATO REALE · dati delle {_clock(fs.data_time)} "
                f"(Yahoo: ritardo tipico ~15 min) · letto alle {_clock(fs.fetched_at)}"
                f"</div>", unsafe_allow_html=True)
            q = st.columns(5)
            ust = fs.now.get("US", {})
            ust_prev = fs.prev_close.get("US", {})
            if ust.get(10) is not None and ust_prev.get(10) is not None:
                q[0].metric("UST 10y reale", f"{ust[10]:.3f}%",
                            f"{(ust[10] - ust_prev[10]) * 100:+.1f} bp",
                            delta_color="inverse")
            names = {"^VIX": "VIX", "^STOXX50E": "Euro Stoxx 50",
                     "EURUSD=X": "EUR/USD", "BZ=F": "Brent"}
            for col, (tk, label) in zip(q[1:], names.items()):
                if tk in fs.quotes:
                    v = fs.quotes[tk]
                    fmt = f"{v:,.4f}" if tk == "EURUSD=X" else f"{v:,.2f}"
                    chg = fs.quote_chg_pct.get(tk)
                    col.metric(label, fmt,
                               f"{chg:+.2f}%" if chg is not None else None,
                               delta_color="inverse" if tk == "^VIX" else "normal")

    st.divider()
    left, right = st.columns([3, 2])

    # ---- Market tape, grouped by region so contagion is visible ----
    with left:
        st.markdown("##### 🌍 Market tape · 10y")
        st.caption(BUND_HELP + " · slope = 2s10s (bp) · Δ sess. vs chiusura "
                   "reale di ieri in modalità reale.")
        by_region: dict[str, list] = {k: [] for k in REGIONS}
        for r in rows:
            by_region.setdefault(r["region"], []).append(r)
        html = ["<table style='width:100%;border-collapse:collapse;"
                "font-family:ui-monospace,monospace;font-size:.82rem'>"]
        html.append(
            "<tr style='color:#8A9099;text-align:right;font-size:.7rem'>"
            "<th style='text-align:left'>Bond</th><th>Fonte</th><th>10y</th>"
            "<th>Δ sess.</th><th>2s10s</th><th>vs Bund</th><th>Price</th></tr>")
        for region in REGIONS:
            group = by_region.get(region, [])
            if not group:
                continue
            html.append(
                f"<tr><td colspan='7' style='padding-top:8px;color:#8A9099;"
                f"font-size:.68rem;letter-spacing:.1em;text-transform:uppercase'>"
                f"{region}</td></tr>")
            for r in group:
                arrow = "▼" if r["chg_session_bp"] < 0 else (
                    "▲" if r["chg_session_bp"] > 0 else "·")
                ct = _tint(r["chg_session_bp"])
                cp = _tint(r["chg_tick_bp"])
                html.append(
                    "<tr style='border-top:1px solid rgba(255,255,255,.05)'>"
                    f"<td style='text-align:left'>{r['flag']} {r['name']}"
                    f"<span style='color:#5A616B'> · {r['rating']}</span></td>"
                    f"<td style='text-align:right'>{_badge(r['src'])}</td>"
                    f"<td style='text-align:right;color:{cp}'>{r['yield']:.2f}%</td>"
                    f"<td style='text-align:right;color:{ct}'>{arrow} "
                    f"{abs(r['chg_session_bp']):.1f}</td>"
                    f"<td style='text-align:right;color:#C9CED6'>"
                    f"{r['slope_2s10s_bp']:+.0f}</td>"
                    f"<td style='text-align:right;color:#C9CED6'>"
                    f"{r['spread_vs_bund_bp']:+.0f}</td>"
                    f"<td style='text-align:right;color:#C9CED6'>"
                    f"{r['price']:.2f}</td></tr>")
        html.append("</table>")
        st.markdown("".join(html), unsafe_allow_html=True)

    # ---- Geopolitical event ticker ----
    with right:
        now = time.time()
        if fs is not None and fs.news:
            st.markdown("##### 📰 Notizie reali · Yahoo Finance")
            for n in fs.news[:6]:
                ago = max(0, int(now - n["ts"]))
                when = (f"{ago // 60} min fa" if ago < 3600
                        else f"{ago // 3600} h fa")
                title = (n["title"].replace("<", "&lt;").replace(">", "&gt;"))
                link = n["link"] if n["link"].startswith("https://") else ""
                text = (f"<a href='{link}' target='_blank' style='color:#E6E9ED;"
                        f"text-decoration:none'>{title}</a>") if link else title
                st.markdown(
                    f"<div style='border-left:3px solid #16C784;padding:2px 10px;"
                    f"margin-bottom:6px'><span style='color:#16C784;font-size:.62rem;"
                    f"font-weight:700;letter-spacing:.08em'>LIVE · "
                    f"{n['publisher'].upper()}</span><span style='color:#5A616B;"
                    f"font-size:.62rem'> · {when}</span><br><span style='font-size:"
                    f".82rem'>{text}</span></div>", unsafe_allow_html=True)
        events = snap["events"][:8] if snap["sim_events"] else []
        if snap["sim_events"]:
            st.markdown("##### 🎲 Shock simulati")
            if not events:
                st.caption("Mercato tranquillo, per ora.")
        elif fs is None or not fs.news:
            st.caption("Shock simulati spenti: il mercato si muove solo con i "
                       "dati reali e il rumore intraday.")
        for e in events:
            col = RED if e["bp"] > 0 else GREEN   # yields up red, down green
            ago = max(0, int(now - e["ts"]))
            tag = {"global": "GLOBAL", "region": "REGION",
                   "country": "SINGLE"}.get(e["scope"], e["scope"].upper())
            curve = {"short": "front", "long": "long", "parallel": "parallel"}.get(
                e["curve"], e["curve"])
            st.markdown(
                f"<div style='border-left:3px solid {col};padding:2px 10px;"
                f"margin-bottom:6px'>"
                f"<span style='color:{col};font-size:.62rem;font-weight:700;"
                f"letter-spacing:.08em'>SIM · {tag} · {e['category'].upper()} · "
                f"{curve}</span>"
                f"<span style='color:#5A616B;font-size:.62rem'> · {ago}s fa</span>"
                f"<br><span style='color:#E6E9ED;font-size:.82rem'>"
                f"{e['text']}</span></div>",
                unsafe_allow_html=True,
            )


# ---------------------------------------------------------------------------
# RFQ desk: pick country + tenor, request quotes, hit / lift / pass
# ---------------------------------------------------------------------------
@st.fragment(run_every=0.5)
def rfq_desk() -> None:
    snap = world.snapshot()
    labels = {r["code"]: f"{r['flag']} {r['name']}" for r in snap["rows"]}
    codes = list(labels)

    st.markdown("##### 🎫 RFQ desk")
    if ss["ts_flash"]:
        st.success(ss["ts_flash"])

    sel = st.columns([3, 2])
    country = sel[0].selectbox("Emittente", codes,
                               format_func=lambda c: labels[c], key="ts_sel")
    row = next(r for r in snap["rows"] if r["code"] == country)
    tenors = list(row["curve"])          # Brazil and Turkey have no 30y bond
    if ss.get("ts_tenor") not in tenors:
        ss["ts_tenor"] = 10
    tenor = sel[1].radio("Tenor", tenors, horizontal=True,
                         format_func=lambda t: f"{t}y", key="ts_tenor")
    inst = world.instrument(country, tenor)
    inst_code = inst["code"]

    size = float(ss.get("ts_size_cache", 2.0))
    fs = feed.latest()
    face = local_face_mm(size, inst["currency"], fs.fx if fs else None)
    face_txt = ("" if inst["currency"] == "EUR" else
                f" · €{size:g} mln = {inst['currency']} {face:,.1f} mln di nominale")
    st.markdown(
        f"**{inst['bond']}** {_badge(inst['src'])}<br><span style='color:#8A9099;"
        f"font-size:.72rem'>{inst['isin']} · scade il {_day(inst['maturity'])} · "
        f"cedola {inst['coupon']:g}% {'semestrale' if inst['freq'] == 2 else 'annuale'}"
        f"{face_txt}</span>", unsafe_allow_html=True)
    c = st.columns(4)
    c[0].metric(f"{tenor}y mid", f"{inst['price']:.2f}")
    c[1].metric("Yield", f"{inst['yield']:.2f}%")
    c[2].metric("vs Bund", f"{inst['spread_vs_bund_bp']:+.0f} bp")
    c[3].metric("DV01 / mln", f"€{inst['dv01']*1e4:,.0f}")

    # Live curve of the selected country + the selected point's moving mid.
    gcols = st.columns(2)
    curve_df = pd.DataFrame(
        {"yield %": [row["curve"][t]["yield"] for t in tenors]},
        index=pd.Index(tenors, name="anni"))
    gcols[0].caption("Curva")
    gcols[0].line_chart(curve_df, height=130)
    if len(inst["history"]) > 2:
        gcols[1].caption(f"{tenor}y mid (live)")
        gcols[1].line_chart(pd.DataFrame({"mid": inst["history"]}), height=130)

    if st.button("📨 Request quote", type="primary", width="stretch",
                 key="ts_req"):
        res = generate_quotes(
            bond_code=inst_code, bond_name=inst["display"],
            fair_price=inst["price"], region=inst["region"],
            size_mm=size,
            difficulty=snap["difficulty"], rng=ss["ts_qrng"],
            n_dealers=int(ss.get("ts_dealers_cache", 5)),
            liquidity_mult=TENOR_LIQUIDITY.get(tenor, 1.0),
        )
        ss["ts_rfq"] = {"res": res, "ts": time.time(), "code": inst_code,
                        "country": country, "tenor": tenor}
        ss["ts_flash"] = None
        st.rerun(scope="fragment")

    rfq = ss["ts_rfq"]
    if not rfq or rfq["code"] != inst_code:
        st.caption("Scegli emittente e tenor, poi lancia l'RFQ ai dealer.")
        return

    res = rfq["res"]
    life_s = ss.get("ts_quote_life", QUOTE_LIFE_DEFAULT)
    remaining = life_s - (time.time() - rfq["ts"])
    expired = remaining <= 0
    bb, ba = res.best_bid, res.best_ask

    st.progress(max(0.0, min(1.0, remaining / life_s)),
                text=("⏱ quota scaduta, rifai RFQ" if expired
                      else f"⏱ {remaining:.1f}s · firm"))
    lines = ["<table style='width:100%;border-collapse:collapse;"
             "font-family:ui-monospace,monospace;font-size:.82rem'>",
             "<tr style='color:#8A9099;font-size:.7rem'><th style='text-align:left'>"
             "Dealer</th><th style='text-align:right'>Bid</th>"
             "<th style='text-align:right'>Ask</th>"
             "<th style='text-align:right'>Size</th>"
             "<th style='text-align:right'>ms</th></tr>"]
    for q in res.quotes:
        if not q.responded:
            lines.append(
                f"<tr><td style='text-align:left;color:#5A616B'>{q.dealer}</td>"
                "<td colspan='4' style='text-align:right;color:#5A616B'>"
                "no quote</td></tr>")
            continue
        is_bb = bb is not None and q.dealer == bb.dealer
        is_ba = ba is not None and q.dealer == ba.dealer
        bid_c = GREEN if is_bb else "#C9CED6"
        ask_c = RED if is_ba else "#C9CED6"
        lines.append(
            f"<tr style='border-top:1px solid rgba(255,255,255,.05)'>"
            f"<td style='text-align:left;color:#E6E9ED'>{q.dealer}</td>"
            f"<td style='text-align:right;color:{bid_c};font-weight:"
            f"{'800' if is_bb else '400'}'>{q.bid:.2f}</td>"
            f"<td style='text-align:right;color:{ask_c};font-weight:"
            f"{'800' if is_ba else '400'}'>{q.ask:.2f}</td>"
            f"<td style='text-align:right;color:#8A9099'>{q.size_mm:.1f}</td>"
            f"<td style='text-align:right;color:#5A616B'>{q.latency_ms}</td></tr>")
    lines.append("</table>")
    st.markdown("".join(lines), unsafe_allow_html=True)

    a = st.columns(3)
    lift_lbl = f"⬆ LIFT {ba.ask:.2f}\n(compra / long)" if ba else "⬆ LIFT"
    hit_lbl = f"⬇ HIT {bb.bid:.2f}\n(vendi / short)" if bb else "⬇ HIT"
    if a[0].button(lift_lbl, width="stretch", disabled=expired or not ba,
                   key="ts_lift"):
        _book(rfq, "LIFT", ba.ask, +res_size(rfq))
    if a[1].button(hit_lbl, width="stretch", disabled=expired or not bb,
                   key="ts_hit"):
        _book(rfq, "HIT", bb.bid, -res_size(rfq))
    if a[2].button("✋ PASS", width="stretch", key="ts_pass"):
        ss["ts_rfq"] = None
        ss["ts_flash"] = "Pass: nessun trade."
        st.rerun(scope="fragment")


def res_size(rfq: dict) -> float:
    """Executed clip = the min size across the live dealers."""
    sizes = [q.size_mm for q in rfq["res"].live_quotes]
    return float(min(sizes)) if sizes else 1.0


def _book(rfq: dict, side: str, price: float, notional_mm: float) -> None:
    """Book a fill against the CURRENT live fair, then refresh everything."""
    bl: Blotter = ss["ts_blotter"]
    inst = world.instrument(rfq["country"], rfq["tenor"])
    fair = inst["price"]                        # world has moved since the RFQ
    trade = bl.fill(bond_code=inst["code"], bond_name=inst["display"],
                    side=side, price=price, notional_mm=notional_mm,
                    fair_price=fair, ts=time.time())

    # Persist the lifetime scoreboard (only on a fill, never on the 0.6s timer).
    life = ss["ts_life"]
    life["trades"] += 1
    life["realized"] += trade.realized_eur
    life["edge_sum"] += trade.edge_eur
    life["good"] += 1 if trade.edge_eur > 0 else 0
    life["best_trade"] = max(life.get("best_trade", 0.0), trade.edge_eur)
    persistence.save_state(SCORE_KEY, life)

    ss["ts_rfq"] = None
    ss["ts_flash"] = (
        f"{side} €{abs(notional_mm):.1f} mln {inst['bond']} @ {price:.2f} · "
        f"edge {_eur(trade.edge_eur)} vs fair {fair:.2f}")
    st.rerun()                                  # full rerun → P&L updates now


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------
live_board()
st.divider()
desk_col, book_col = st.columns([1, 1])
with desk_col:
    rfq_desk()
with book_col:
    st.markdown("##### 📒 Blotter")
    bl: Blotter = ss["ts_blotter"]
    marks = world.marks()
    open_pos = bl.open_positions()
    if open_pos:
        df = pd.DataFrame([{
            "Titolo": p.bond_name,
            "Net (€ mln)": round(p.net_mm, 2),
            "Avg": round(p.avg_price, 2),
            "Mark": round(marks.get(p.bond_code, p.avg_price), 2),
            "Unreal €": round(p.market_value_pnl(
                marks.get(p.bond_code, p.avg_price)), 0),
        } for p in open_pos])
        st.dataframe(df, hide_index=True, width="stretch")
    else:
        st.caption("Nessuna posizione aperta.")

    if bl.trades:
        st.markdown("###### Ultimi trade")
        hist = pd.DataFrame([{
            "#": t.seq, "Side": t.side, "Titolo": t.bond_name,
            "Px": round(t.price, 2), "€ mln": round(t.notional_mm, 1),
            "Edge €": round(t.edge_eur, 0), "Real €": round(t.realized_eur, 0),
        } for t in reversed(bl.trades[-12:])])
        st.dataframe(hist, hide_index=True, width="stretch")

st.divider()
life = ss["ts_life"]
with st.expander("🏆 Scoreboard (persistente tra le sessioni)"):
    lc = st.columns(4)
    lc[0].metric("Trade totali", life["trades"])
    lc[1].metric("Realizzato (vita)", _eur(life["realized"]))
    rate = (life["good"] / life["trades"] * 100) if life["trades"] else 0.0
    lc[2].metric("Edge+ rate", f"{rate:.0f}%")
    lc[3].metric("Miglior edge", _eur(life.get("best_trade", 0.0)))
    if st.button("Azzera scoreboard"):
        persistence.clear_state(SCORE_KEY)
        ss["ts_life"] = dict(_LIFE_DEFAULT)
        st.rerun()

with st.expander("ℹ️ Come funziona / come si gioca"):
    st.markdown(
        f"- **Titoli veri**: ogni punto di curva è un titolo di Stato reale, con "
        f"il suo ISIN, partito dalla chiusura del {SEED_DAY}. Brasile e Turchia "
        "non hanno un 30 anni a tasso fisso, quindi quel punto non c'è.\n"
        "- **Mercato reale**: ogni 60s il desk legge Yahoo Finance e sposta le "
        "curve; con un IB Gateway collegato usa le quotazioni IBKR del singolo "
        "titolo. Etichette: **IBKR** = prezzo diretto del titolo; **LIVE** = "
        "rendimenti Treasury veri; **ETF** = movimento degli ETF sui titoli di "
        "quel paese, convertito in rendimento con la duration; **ETF+R** = Bund "
        "reale più spread mosso da VIX ed Euro Stoxx; **FX** = tassi USA più "
        "valuta locale (Messico e Turchia, la stima più debole). Tra una lettura "
        "e l'altra il rumore intraday gira attorno al livello vero.\n"
        "- **Simulazione pura**: stessi livelli di partenza, poi il mondo va "
        "per conto suo, con shock geopolitici a forma di curva (banca centrale "
        "sul front end, fiscale e aste sul lungo, risk-off su tutta la curva).\n"
        "- **LIFT** = compri al best offer (long). **HIT** = vendi al best bid "
        "(short). **PASS** = nessun dealer batte il fair, lasci stare.\n"
        "- Le quote restano **ferme per i secondi scelti nella barra laterale**: "
        "se tardi scadono e il mercato è già scappato.\n"
        "- Il **P&L del trader** si aggiorna a ogni transazione e marca live le "
        "posizioni aperte; lo **scoreboard** resta tra le sessioni. Le size sono "
        "in controvalore euro e il cambio si considera coperto. Cambiare fonte "
        "prezzi con posizioni aperte sposta i mark."
    )

code_panel(
    [("rate_world", RateWorld), ("quotes", LiveMarket),
     ("rfq_sim", Blotter)],
    title="Engine source",
    intro="Il motore del mondo, le quotazioni live e il blotter, pescati live con inspect.",
)
