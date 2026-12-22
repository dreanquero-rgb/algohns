"""Streamlit page, Module 1: European Bond Screener & Multi-Tax Yield Engine."""
from __future__ import annotations

import time
from datetime import date

import pandas as pd
import streamlit as st

from algohns import charts as ch
from algohns.modules.bond_data import (
    MOT_LISTS,
    BondScreener,
    filter_screener,
    italian_sovereigns_only,
    screener_year_bounds,
    tax_profile_options,
)
from algohns.modules.bond_providers import SOURCE_LABELS, load_universe
from algohns.modules.bond_engine import TAX_PROFILES, Bond, BondEngine
from algohns.modules.reference_data import us10y
from algohns.modules.sovereign_bonds import registry_date
from algohns.panels import gov_curves_panel as gcpanel
from algohns.ui import dependency_notice, header

header(
    "Bond Screener & Multi-Tax Engine",
    "Net yield, duration and convexity on real government bonds of 18 countries.",
    badge="Module 1",
)


# Seconds before a source is read again: live marks move every minute, a
# scraped page is fetched at most twice an hour.
_REFRESH_S = {"sovereign": 60}
_MARK_LABELS = {
    "IBKR": "Interactive Brokers", "LIVE": "Yahoo yields", "ETF": "Yahoo bond ETFs",
    "ETF+RISK": "Yahoo ETFs + spread model", "FX": "Yahoo currencies",
    "SEED": "archived close",
}


@st.cache_data(ttl=1800, max_entries=16, show_spinner=False)
def _universe(source: str, markets: tuple[str, ...], csv_payload: str | None,
              slot: int):
    return load_universe(source, list(markets), csv_payload)


@st.cache_data(ttl=1800, max_entries=16, show_spinner=False)
def _table(source: str, markets: tuple[str, ...], tax_key: str,
           csv_payload: str | None, slot: int) -> tuple[pd.DataFrame, str]:
    bonds, status = _universe(source, markets, csv_payload, slot)
    return BondScreener().build_table(bonds, tax_key=tax_key), status


@st.cache_data(ttl=3600, show_spinner=False)
def _us10y() -> pd.Series:
    return us10y(live=True)


tab_screener, tab_curve, tab_calc, tab_gcurves = st.tabs(
    ["📋 Screener", "📈 Yield curve & analytics", "🧮 Single-bond calculator",
     "🌍 Global government curves"]
)

# =============================================================================
# TAB 1 — SCREENER
# =============================================================================
with tab_screener:
    top = st.columns([2, 2, 2, 1])
    source = top[0].selectbox(
        "Data source", list(SOURCE_LABELS.keys()), index=0,
        format_func=lambda k: SOURCE_LABELS[k],
        help="Government bonds: 169 real securities at live marks. Italian "
             "comparables: a dated archive with the vendor's own yields as a "
             "cross-check. rendimentibtp.it covers all BTPs, Borsa Italiana "
             "covers MOT/EuroMOT, CSV is for your own list.",
    )
    markets = top[1].multiselect(
        "Markets", list(MOT_LISTS.keys()), default=list(MOT_LISTS.keys()),
        disabled=(source != "borsa"),
        help="Only relevant for Borsa Italiana.",
    )
    tax_opts = tax_profile_options()
    tax_key = top[2].selectbox("Tax profile (applied to whole table)",
                               list(tax_opts.keys()), format_func=lambda k: tax_opts[k])
    if top[3].button("🔄 Refresh", help="Re-fetch the live universe"):
        _universe.clear(); _table.clear()

    csv_payload = None
    if source == "csv":
        up = st.file_uploader(
            "Upload a bond CSV (columns: name/ISIN, price, coupon, "
            "maturity; English or Italian headers)", type=["csv", "txt"],
        )
        pasted = st.text_area(
            "…or paste the CSV here", height=120,
            placeholder="ISIN,Name,Price,Coupon,Maturity\nIT0005611741,BTP 3.85% 2034,101.25,3.85,01/07/2034",
        )
        if up is not None:
            csv_payload = up.getvalue().decode("utf-8-sig", errors="replace")
        elif pasted.strip():
            csv_payload = pasted
        if not csv_payload:
            st.info("Upload or paste a CSV to populate the screener.")
            st.stop()

    try:
        df, source_status = _table(source, tuple(markets) or tuple(MOT_LISTS.keys()),
                                   tax_key, csv_payload,
                                   int(time.time() // _REFRESH_S.get(source, 1800)))
    except Exception as exc:  # noqa: BLE001
        dependency_notice(exc); st.stop()

    # The multi-country source holds nothing but government bonds.
    if source != "sovereign" and st.checkbox(
            "Italian sovereigns only (BTP/BOT/CCT/CTZ)", value=True,
            help="Drops municipal issuers (Città di Torino, Comune di Foggia …), "
                 "corporates and foreign government bonds."):
        df = italian_sovereigns_only(df)

    if source_status == "sample":
        st.warning(
            "🟡 Sample universe with made-up bonds"
            + ("." if source == "sample" else
               ": the selected source does not answer from here. Use the "
               "government bonds source or “Import CSV”."))
    elif source == "sovereign":
        by_mark = df["Mkt"].value_counts()
        archived = int(by_mark.get("SEED", 0))
        text = f"{len(df)} government bonds. Levels from: " + ", ".join(
            f"{_MARK_LABELS.get(k, k)} ({n})" for k, n in by_mark.items()) + "."
        if archived == len(df):
            st.warning("🟡 " + text + " Live prices have not arrived yet; "
                       "press Refresh in a few seconds.")
        else:
            st.success("🟢 " + text)
    elif source == "lseg":
        st.info(f"📁 Archive of {df['QuoteDate'].max()}: {len(df)} instruments, "
                "priced on their quote date.")
    elif source == "csv":
        st.success(f"🟢 CSV imported: {len(df)} instruments.")
    else:
        st.success(f"🟢 {SOURCE_LABELS[source]}: {len(df)} instruments.")
    if df.empty:
        st.info("No instruments loaded."); st.stop()

    # Report parsing coverage. The screener previously showed an empty table
    # when maturity parsing failed, with nothing to say why; a count makes
    # the upstream problem visible instead of the symptom.
    if "Years" in df:
        no_maturity = int(df["Years"].isna().sum())
        if no_maturity == len(df):
            st.error(
                f"None of the {len(df)} instruments has a readable maturity "
                "date, so yields and duration cannot be computed. The source "
                "page's date format has probably changed; the rows are still "
                "listed below."
            )
        elif no_maturity:
            st.warning(
                f"{no_maturity} of {len(df)} instruments have no readable "
                "maturity date; they are listed but carry no yield or duration."
            )
    if "Price" in df:
        no_price = int(df["Price"].isna().sum())
        if no_price == len(df):
            st.error(
                f"None of the {len(df)} instruments has a readable price. "
                "Yields cannot be computed without one."
            )

    with st.expander("🔎 Filters", expanded=True):
        f = st.columns(4)
        countries = sorted(df["Country"].dropna().unique().tolist())
        sel_countries = f[0].multiselect("Country", countries, default=countries)
        types = sorted(df["Type"].dropna().unique().tolist())
        sel_types = f[1].multiselect("Type", types, default=types)
        ymax = screener_year_bounds(df)
        yr = f[2].slider("Years to maturity", 0.0, ymax, (0.0, ymax))
        min_net = f[3].number_input("Min Net YTM %", value=0.0, step=0.25)

    view = filter_screener(df, sel_countries, sel_types, yr, min_net)
    st.session_state["bond_view"] = view

    m = st.columns(4)
    m[0].metric("Instruments", len(view))
    if "NetYTM%" in view and view["NetYTM%"].notna().any():
        m[1].metric("Avg Net YTM", f"{view['NetYTM%'].mean():.2f}%")
        best = view.loc[view["NetYTM%"].idxmax()]
        m[2].metric("Top Net YTM", f"{best['NetYTM%']:.2f}%", help=str(best["Name"]))
        m[3].metric("Avg Mod.Duration", f"{view['ModDur'].mean():.2f}")

    col_cfg = {
        "Coupon%": st.column_config.NumberColumn(format="%.2f%%"),
        "YTM%": st.column_config.NumberColumn("Gross YTM", format="%.3f%%"),
        "NetYTM%": st.column_config.NumberColumn("Net YTM", format="%.3f%%"),
        "Curr.Yield%": st.column_config.NumberColumn("Curr.Yield", format="%.2f%%"),
        "Mkt": st.column_config.TextColumn(
            "Source", help="Where the level of this row comes from."),
        "Price": st.column_config.NumberColumn(format="%.2f"),
        "ModDur": st.column_config.NumberColumn("Mod.Dur", format="%.2f"),
        "Years": st.column_config.NumberColumn(format="%.1f"),
        # Reference cross-check columns (present only for the archive source).
        "LSEG Yld%": st.column_config.NumberColumn("Ref Yld", format="%.3f%%"),
        "LSEG ModDur": st.column_config.NumberColumn("Ref Mod.Dur", format="%.2f"),
        "G-Spread": st.column_config.NumberColumn("G-Spread", format="%.1f bps"),
        "YTMΔ(bps)": st.column_config.NumberColumn(
            "YTMΔ vs ref", format="%.1f bps",
            help="Our ICMA gross YTM minus the reference bid yield, in bps. "
                 "Near zero = the engine agrees with the reference."),
    }
    # Sort defensively: a live feed with no priced bonds yields no yield column.
    table = (view.sort_values("NetYTM%", ascending=False, na_position="last")
             if "NetYTM%" in view.columns else view)
    st.dataframe(table, width="stretch", hide_index=True,
                 height=430, column_config=col_cfg)
    st.download_button("⬇️ Download CSV", view.to_csv(index=False).encode(),
                       file_name="algohns_bond_screener.csv", mime="text/csv")
    st.caption(f"Tax profile: {TAX_PROFILES[tax_key].name}. {TAX_PROFILES[tax_key].note}")
    if source == "lseg":
        st.caption(
            "The **YTMΔ vs ref** column cross-checks our ICMA engine against "
            "the vendor's bid yield. Our engine's number is the one used."
        )
    elif source == "sovereign":
        st.caption(
            "Terms and closing prices of 21 Dec 2026 from Bigdata.com, moved by "
            "live quotes. Only rows marked IBKR are direct quotes of that bond; "
            "the others follow the yield, ETF or currency of their market. "
            "Taxes ignore exchange-rate gains and losses."
            .replace("21 Dec 2026", registry_date().strftime("%d %b %Y"))
        )

# =============================================================================
# TAB 2 — YIELD CURVE & ANALYTICS CHARTS
# =============================================================================
with tab_curve:
    view = st.session_state.get("bond_view")
    if view is None or view.empty:
        st.info("Load the screener first (tab 1).")
    else:
        priced = view.dropna(subset=["NetYTM%", "Years"]).copy()
        # Guard the axes against degenerate quotes: a bond days from redemption,
        # or with a stale price, annualises a tiny gap into a huge yield. Those
        # rows stay in the table (and the LSEG cross-check flags them); the
        # charts use a sane band so one outlier can't flatten them.
        sane = priced[priced["NetYTM%"].between(-10, 20)].copy()
        dropped = len(priced) - len(sane)
        if sane.empty:
            st.info("No priced instruments to chart.")
        else:
            group = "Type" if sane["Country"].nunique() <= 1 else "Country"
            # --- Yield curve: net YTM vs maturity ----------------------------
            st.plotly_chart(
                ch.scatter(sane, x="Years", y="NetYTM%", label="Name", group=group,
                           title="Yield curve: net YTM by maturity",
                           xtitle="Years to maturity", ytitle="Net YTM", suffix="%"),
                width="stretch",
            )
            if dropped:
                st.caption(f"{dropped} instrument(s) off-scale (near-maturity or "
                           "stale quote) hidden from the charts: still in the table.")

            c1, c2 = st.columns(2)
            # --- Top net yields (direct-labelled bars) ------------------------
            top15 = sane.nlargest(min(12, len(sane)), "NetYTM%")
            with c1:
                st.plotly_chart(
                    ch.hbar(top15["Name"], top15["NetYTM%"], title="Highest net yields",
                            height=380, value_fmt="{:.2f}", suffix="%"),
                    width="stretch",
                )
            # --- Tax drag: gross vs net --------------------------------------
            with c2:
                cmp_src = top15.head(6).copy()
                # Long instrument names must not collide on the x-axis.
                cmp_src["Short"] = (cmp_src["Name"].str.replace("SAMPLE ", "", regex=False)
                                    .str.slice(0, 22))
                cmp_df = cmp_src.set_index("Short")[["YTM%", "NetYTM%"]].rename(
                    columns={"YTM%": "Gross YTM", "NetYTM%": "Net YTM"})
                st.plotly_chart(
                    ch.grouped_bar(cmp_df, title="Tax drag: gross vs net YTM", height=380),
                    width="stretch",
                )

            # --- Duration vs yield (risk/return of the bond book) -------------
            st.plotly_chart(
                ch.scatter(sane, x="ModDur", y="NetYTM%", label="Name", group=group,
                           title="Risk vs reward: modified duration vs net YTM",
                           xtitle="Modified duration", ytitle="Net YTM", suffix="%", height=380),
                width="stretch",
            )

            # --- LSEG real data + engine cross-check -------------------------
            if "LSEG Yld%" in sane.columns and sane["LSEG Yld%"].notna().any():
                st.divider()
                st.subheader("Real reference data & engine cross-check")
                lm = sane.dropna(subset=["LSEG Yld%"]).copy()
                lm = lm[lm["LSEG Yld%"].between(-5, 12) & (lm["Years"] >= 0.1)]
                # Real reference bid-yield curve.
                st.plotly_chart(
                    ch.scatter(lm, x="Years", y="LSEG Yld%", label="Name", group="Type",
                               title="Bid-yield curve: Italian sovereigns (real)",
                               xtitle="Years to maturity", ytitle="Bid yield", suffix="%"),
                    width="stretch",
                )
                cc1, cc2 = st.columns(2)
                with cc1:
                    # Agreement plot: our gross YTM vs LSEG bid yield (45° = match).
                    cross = lm.dropna(subset=["YTM%"]).copy()
                    if "YTMΔ(bps)" in cross.columns:
                        cross = cross[cross["YTMΔ(bps)"].abs() <= 100]
                    st.plotly_chart(
                        ch.scatter(cross, x="LSEG Yld%", y="YTM%", label="Name", group="Type",
                                   title="Cross-check: engine YTM vs reference (45° = agreement)",
                                   xtitle="Reference bid yield", ytitle="Engine gross YTM",
                                   suffix="%", height=380),
                        width="stretch",
                    )
                with cc2:
                    # G-spread curve.
                    gs = lm.dropna(subset=["G-Spread"])
                    st.plotly_chart(
                        ch.scatter(gs, x="Years", y="G-Spread", label="Name", group="Type",
                                   title="G-spread curve (bps over swaps)",
                                   xtitle="Years to maturity", ytitle="G-spread",
                                   suffix=" bps", height=380),
                        width="stretch",
                    )
                if "YTMΔ(bps)" in lm.columns and lm["YTMΔ(bps)"].notna().any():
                    d = lm["YTMΔ(bps)"].dropna()
                    st.caption(
                        f"Engine vs reference: median Δ {d.median():+.1f} bps, "
                        f"|Δ| ≤ {d.abs().quantile(0.9):.0f} bps for 90% of {len(d)} priced "
                        "bonds. The ICMA engine reproduces the reference bid yield "
                        "closely; large deltas are stale or near-maturity quotes."
                    )

        # --- Real macro context: US 10Y since 1953 ---------------------------
        y10 = _us10y()
        if not y10.empty:
            st.plotly_chart(
                ch.line(y10.to_frame(), title="US 10-year Treasury yield: real history since 1953",
                        height=300),
                width="stretch",
            )
            st.caption(f"Monthly, 1953 to {y10.index[-1]:%B %Y}.")

# =============================================================================
# TAB 3 — SINGLE-BOND CALCULATOR
# =============================================================================
with tab_calc:
    with st.form("bond"):
        c1, c2, c3 = st.columns(3)
        with c1:
            name = st.text_input("Name / ISIN", value="IT0005000000")
            face = st.number_input("Face value", value=100.0, step=10.0)
            coupon = st.number_input("Coupon rate (%)", value=3.5, step=0.05) / 100
        with c2:
            freq = st.selectbox("Coupon frequency", [1, 2, 4], index=1)
            clean_price = st.number_input("Clean price", value=98.4, step=0.1)
            issue_price = st.number_input("Issue price (issue discount)", value=100.0, step=0.1)
        with c3:
            settlement = st.date_input("Settlement date", value=date.today())
            maturity = st.date_input("Maturity date", value=date(2030, 3, 1))
            issue_date = st.date_input("Issue date", value=date(2020, 1, 1))
        tax_key2 = st.selectbox("Tax profile", list(TAX_PROFILES.keys()),
                                format_func=lambda k: TAX_PROFILES[k].name)
        st.caption(TAX_PROFILES[tax_key2].note)
        submitted = st.form_submit_button("Analyse bond", type="primary")

    if submitted:
        bond = Bond(face_value=face, coupon_rate=coupon, frequency=int(freq),
                    issue_date=issue_date, maturity_date=maturity, settlement_date=settlement,
                    clean_price=clean_price, issue_price=issue_price, name=name)
        try:
            engine = BondEngine()
            res = engine.analyse(bond, tax_key=tax_key2)
        except Exception as exc:  # noqa: BLE001
            dependency_notice(exc); st.stop()

        m = st.columns(4)
        m[0].metric("Gross YTM", f"{res.ytm_gross*100:.3f}%")
        m[1].metric("Net YTM", f"{res.ytm_net*100:.3f}%",
                    delta=f"{(res.ytm_net-res.ytm_gross)*100:.3f}%")
        m[2].metric("Modified Duration", f"{res.modified_duration:.3f}")
        m[3].metric("Convexity", f"{res.convexity:.2f}")
        m2 = st.columns(4)
        m2[0].metric("Dirty price", f"{res.dirty_price:.3f}")
        m2[1].metric("Accrued interest", f"{res.accrued_interest:.3f}")
        m2[2].metric("Total tax", f"{res.total_tax_paid:.2f}")
        m2[3].metric("Capital gain", f"{res.capital_gain:.2f}")
        if res.minusvalenza_credit > 0:
            st.info(f"Capital loss → tax credit (minusvalenza) {res.minusvalenza_credit:.2f}.")

        cf = pd.DataFrame(res.cashflow_table)
        if not cf.empty:
            cfc = cf.set_index("date")[["gross_cf", "net_cf"]].rename(
                columns={"gross_cf": "Gross cash-flow", "net_cf": "Net cash-flow"})
            st.plotly_chart(ch.grouped_bar(cfc, title="Cash-flow schedule: gross vs net after tax"),
                            width="stretch")
        with st.expander("Cash-flow table"):
            st.dataframe(cf, width="stretch", hide_index=True)

        ql = engine.quantlib_crosscheck(bond)
        with st.expander("QuantLib cross-check (independent verification)"):
            st.json(ql if ql else {"note": "QuantLib not installed; pure-python engine used."})

# =============================================================================
# TAB 4 — GLOBAL GOVERNMENT CURVES (merged from the former standalone page)
# =============================================================================
with tab_gcurves:
    gcpanel.render()
