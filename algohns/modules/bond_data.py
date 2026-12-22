"""Module 1 data layer — European bond universe & live screener.

Builds a *RendimentiBTP / simpletoolsforinvestors*-style screener: it ingests the
full lists of bonds quoted on Borsa Italiana's MOT / EuroMOT markets (BTP, BOT,
CCT, plus Bund/OAT/Bonos/Eurobonds on EuroMOT) and, for every instrument,
computes gross & net yield-to-maturity, modified duration, current yield and
years-to-maturity via :mod:`algohns.modules.bond_engine`.

Data sources (in order of preference):
  1. The ``borsa-italiana-scraping`` package (if installed) for BTP + per-bond
     detail (``ottieni_scheda`` / ``ottieni_prezzo_corrente``).
  2. A self-contained requests+BeautifulSoup scraper of the public MOT list
     pages (works for every category, not just BTP).
  3. A bundled, clearly-labelled sample CSV so the screener is never empty when
     the network is unavailable (e.g. this sandbox blocks the exchange).

The HTML table structure was learned from Librefolio/borsaItaliana-scraping
(GPL-3.0); that library is used as an optional dependency, its code is not
vendored here.
"""
from __future__ import annotations

import csv
import math
import re
from typing import Sequence
from dataclasses import dataclass
from datetime import date, datetime

import pandas as pd

from ..config import get_settings
from ..core.utils import is_available, lazy_import
from .bond_engine import TAX_PROFILES, Bond, BondEngine

_requests = lazy_import("requests", pip_name="requests", reason="query Borsa Italiana")
_bs4 = lazy_import("bs4", pip_name="beautifulsoup4", reason="parse Borsa Italiana HTML")

_SAMPLE_CSV = get_settings().data_dir / "bonds_sample.csv"
_LSEG_CSV = get_settings().data_dir / "lseg_btp_comparables.csv"

# Public MOT / EuroMOT list pages. The same table parser handles all of them.
MOT_LISTS: dict[str, dict] = {
    "BTP":  {"url": "https://www.borsaitaliana.it/borsa/obbligazioni/mot/btp/lista.html",  "country": "IT", "type": "govt", "freq": 2},
    "BOT":  {"url": "https://www.borsaitaliana.it/borsa/obbligazioni/mot/bot/lista.html",  "country": "IT", "type": "govt", "freq": 0},
    "CCT":  {"url": "https://www.borsaitaliana.it/borsa/obbligazioni/mot/cct/lista.html",  "country": "IT", "type": "govt_float", "freq": 2},
    "BTP€i": {"url": "https://www.borsaitaliana.it/borsa/obbligazioni/mot/btp-indicizzati/lista.html", "country": "IT", "type": "govt_linker", "freq": 2},
    "EuroMOT": {"url": "https://www.borsaitaliana.it/borsa/obbligazioni/euromot/lista.html", "country": "EU", "type": "eurobond", "freq": 1},
}

_ISIN_RE = re.compile(r"\b([A-Z]{2}[A-Z0-9]{9}[0-9])\b")
# Country from ISIN prefix -> ISO-ish label.
_ISIN_COUNTRY = {
    "IT": "IT", "DE": "DE", "FR": "FR", "ES": "ES", "NL": "NL", "BE": "BE",
    "AT": "AT", "PT": "PT", "IE": "IE", "XS": "EU", "EU": "EU", "US": "US",
}


@dataclass
class ScreenerBond:
    isin: str
    name: str
    market: str
    country: str
    type: str
    price: float | None
    coupon: float | None       # annual %, e.g. 3.5
    maturity: date | None
    currency: str = "EUR"
    # Optional provider-supplied analytics, carried through as cross-check
    # columns. The platform's ICMA engine stays authoritative; these are
    # only shown alongside it (e.g. LSEG bid yield / modified duration).
    lseg_yield: float | None = None        # provider bid yield, annual %
    lseg_mod_duration: float | None = None  # provider modified duration
    gspread: float | None = None            # G-spread over swaps, bps
    quote_date: str | None = None           # ISO date of the provider quote
    freq: int | None = None                 # coupons per year, when known


# ---------------------------------------------------------------------------
# Scraping
# ---------------------------------------------------------------------------
def _clean(txt: str) -> str:
    return " ".join(txt.split()).strip()


_MISSING = {"-", "--", "---", "n.a.", "n/a", "n.d.", "nd", "", "—"}


def _num(txt: str, max_plausible: float | None = None) -> float | None:
    """Parse a number that may be in English *or* Italian formatting.

    Borsa Italiana is requested with ``lang=en`` but does not always honour
    it, and the two conventions collide: stripping commas unconditionally
    turns the Italian price ``101,25`` into ``10125`` — a hundredfold error
    that produces a plausible-looking number and a silently wrong yield,
    which is worse than a blank cell.

    The separator roles are inferred from the pattern rather than assumed:

    ==================  ============================  ==============
    input               reading                       result
    ==================  ============================  ==============
    ``1.234,56``        dot thousands, comma decimal  1234.56
    ``1,234.56``        comma thousands, dot decimal  1234.56
    ``101,25``          decimal comma (1-2 decimals)  101.25
    ``1,234``           thousands comma (3 digits)    1234.0
    ==================  ============================  ==============
    """
    txt = _clean(txt).replace("\u00a0", " ").replace(" ", "")
    if not txt or txt.lower() in _MISSING:
        return None
    txt = txt.replace("%", "").replace("+", "")
    raw = txt
    raw_seps = txt.count(",")

    has_dot, has_comma = "." in txt, "," in txt
    if has_dot and has_comma:
        # Whichever separator appears last is the decimal one.
        if txt.rfind(",") > txt.rfind("."):
            txt = txt.replace(".", "").replace(",", ".")
        else:
            txt = txt.replace(",", "")
    elif has_comma:
        tail = txt.rsplit(",", 1)[1]
        # Exactly three trailing digits reads as a thousands group; one or
        # two reads as a decimal comma. Anything else is not a number.
        txt = txt.replace(",", "") if len(tail) == 3 else txt.replace(",", ".")
    elif has_dot:
        tail = txt.rsplit(".", 1)[1]
        if len(tail) == 3 and txt.count(".") >= 1 and len(txt.split(".")[0]) <= 3:
            # Ambiguous "1.234": treat as thousands only when the leading
            # group is short enough for that reading to make sense.
            txt = txt.replace(".", "")
    try:
        value = float(txt)
    except ValueError:
        return None

    # A three-digit group after a single separator is genuinely ambiguous:
    # "102,340" is one hundred two thousand in English and 102.34 in Italian.
    # The general rule above picks thousands, which is right for a count and
    # absurd for a bond price. Where the caller knows the domain bound, fall
    # back to the decimal reading rather than returning a number that is
    # wrong by a factor of a thousand and looks fine.
    if max_plausible is not None and value > max_plausible:
        single = (has_comma != has_dot) and (
            txt.count(".") + raw_seps == 1 or True
        )
        if single:
            alt_txt = raw.replace(".", "@").replace(",", ".").replace("@", "")
            try:
                alt = float(alt_txt)
            except ValueError:
                alt = None
            if alt is not None and alt <= max_plausible:
                return alt
    return value


# Month names in both languages, since the page may serve either.
_MONTHS = {
    "gen": 1, "jan": 1, "feb": 2, "mar": 3, "apr": 4, "mag": 5, "may": 5,
    "giu": 6, "jun": 6, "lug": 7, "jul": 7, "ago": 8, "aug": 8, "set": 9,
    "sep": 9, "ott": 10, "oct": 10, "nov": 11, "dic": 12, "dec": 12,
}
_DATE_SEPS = re.compile(r"[/\-.\s]+")


def _parse_date(txt: str) -> date | None:
    """Parse a maturity date across the formats the page may serve.

    The previous version accepted only four slash-separated numeric formats.
    A dash- or dot-separated date, or one with a month name, returned None —
    and a None maturity became a NaN ``Years`` column, which the screener's
    years filter then used to exclude every row. An empty table caused by a
    date format is very hard to diagnose from the UI, so this parser is
    deliberately permissive and the loader reports how many rows it failed
    on.
    """
    txt = _clean(txt)
    if not txt or txt.lower() in _MISSING:
        return None

    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d.%m.%Y",
                "%m/%d/%Y", "%d/%m/%y", "%d-%m-%y", "%Y/%m/%d"):
        try:
            return datetime.strptime(txt, fmt).date()
        except ValueError:
            continue

    # Month-name forms: "01 lug 2034", "1-Jul-2034", "Jul 1 2034".
    parts = [p for p in _DATE_SEPS.split(txt) if p]
    if len(parts) == 3:
        nums = [p for p in parts if p.isdigit()]
        names = [p for p in parts if not p.isdigit()]
        if len(nums) == 2 and len(names) == 1:
            month = _MONTHS.get(names[0][:3].lower())
            if month:
                a, b = int(nums[0]), int(nums[1])
                day, year = (a, b) if b > 31 else (b, a)
                if year < 100:
                    year += 2000 if year < 70 else 1900
                try:
                    return date(year, month, day)
                except ValueError:
                    return None
    return None


def fetch_mot_list(market: str, timeout: int = 25) -> list[ScreenerBond]:
    """Scrape one MOT/EuroMOT list page into ScreenerBond rows.

    Raises on network/parse failure so the caller can fall back to samples.
    """
    if market not in MOT_LISTS:
        raise ValueError(f"unknown market {market}")
    if not (is_available(_requests) and is_available(_bs4)):
        raise RuntimeError("requests/beautifulsoup4 not installed")

    cfg = MOT_LISTS[market]
    headers = {"User-Agent": "Mozilla/5.0 (Algohns)"}
    resp = _requests.get(cfg["url"], params={"lang": "en"}, headers=headers, timeout=timeout)
    resp.raise_for_status()
    soup = _bs4.BeautifulSoup(resp.text, "html.parser")

    # Pick the table with the most ISINs, not the first one on the page.
    # Borsa Italiana pages carry navigation, filter and banner tables, so
    # `find("table")` is a coin flip; counting ISINs identifies the
    # instrument list regardless of where it sits in the document.
    tables = soup.find_all("table")
    if not tables:
        raise RuntimeError(f"no table on {market} page")
    table = max(
        tables,
        key=lambda t: len(_ISIN_RE.findall(_clean(t.get_text()).upper()))
        + len(_ISIN_RE.findall(str(t).upper())),
    )
    rows = table.find_all("tr")

    idx = _map_headers(rows)

    # Data rows, as text grids, so columns can be inferred from content when
    # the header could not be mapped. Rows without an ISIN are not
    # instruments (spacers, footers, nested tables).
    data_rows = []
    for tr in rows:
        tds = tr.find_all("td")
        if not tds:
            continue
        isin = _isin_from_row(tr, tds, idx["isin"])
        if not isin:
            continue
        data_rows.append((tr, tds, isin, [_clean(td.get_text()) for td in tds]))

    grid = [cells for _, _, _, cells in data_rows]
    # Fill whatever the header did not give us. Price is inferred from the
    # column whose values sit consistently in the bond-price band; maturity
    # from the column that parses as dates.
    if idx["maturity"] is None:
        idx["maturity"] = _infer_column(grid, _looks_like_future_date)
    if idx["price"] is None:
        idx["price"] = _infer_column(grid, _looks_like_price)

    out: list[ScreenerBond] = []
    for tr, tds, isin, cells in data_rows:
        name = _cell(tds, idx["name"])
        if not name:
            link = tr.find("a")
            name = link.get_text(strip=True) if link else isin
        name = _clean(name)

        price = _num(_cell(tds, idx["price"]) or "", max_plausible=10_000)
        coupon = _num(_cell(tds, idx["coupon"]) or "", max_plausible=100)
        maturity = _parse_date(_cell(tds, idx["maturity"]) or "")

        # Italian government bond names carry the coupon and the maturity,
        # and the list page may not have a maturity column at all — that
        # lives on each bond's detail page. So the name is a real source
        # here, not a desperate guess.
        if maturity is None:
            maturity = maturity_from_name(name)
        if coupon is None:
            coupon = coupon_from_name(name)
        # Floaters and zero-coupon bills legitimately have no fixed coupon.
        if coupon is None and cfg["type"] in ("govt",) and cfg["freq"] == 0:
            coupon = 0.0

        out.append(
            ScreenerBond(
                isin=isin,
                name=name,
                market=market,
                country=_ISIN_COUNTRY.get(isin[:2], cfg["country"]),
                type=cfg["type"],
                price=price,
                coupon=coupon,
                maturity=maturity,
            )
        )
    return out


_HEADER_KEYS = {
    "name": ("name", "nome", "descr", "strumento", "instrument"),
    "isin": ("isin", "codice", "code"),
    "price": ("last", "ultimo", "prezzo", "price", "ultimo prezzo"),
    "coupon": ("coupon", "cedola", "tasso", "rate"),
    "maturity": ("expiry", "scadenza", "maturity", "matur"),
}


def _map_headers(rows, scan: int = 6) -> dict[str, int | None]:
    """Locate the header row and map the columns we need.

    Two changes from the version that returned all-None on the live page:
    the header is searched across the first few rows rather than assumed to
    be the first (a title row, a filter row or a nested table displaces it),
    and each column is tested against every key independently. The previous
    if/elif chain stopped at the first matching key, so a header like
    "ISIN code" consumed the branch that a later column needed.
    """
    best: dict[str, int | None] = {k: None for k in _HEADER_KEYS}
    best_score = 0
    for tr in rows[:scan]:
        cells = [_clean(c.get_text()).lower() for c in tr.find_all(["th", "td"])]
        if not cells:
            continue
        found: dict[str, int | None] = {k: None for k in _HEADER_KEYS}
        for i, h in enumerate(cells):
            if not h:
                continue
            for key, needles in _HEADER_KEYS.items():
                if found[key] is None and any(n in h for n in needles):
                    found[key] = i
        score = sum(1 for v in found.values() if v is not None)
        if score > best_score:
            best, best_score = found, score
    return best


def _cell(tds, i) -> str | None:
    if i is not None and i < len(tds):
        return tds[i].get_text()
    return None


def _isin_from_row(tr, tds, isin_idx) -> str | None:
    # Prefer the dedicated ISIN column's link href, then any link, then text.
    candidates = []
    if isin_idx is not None and isin_idx < len(tds):
        candidates.append(tds[isin_idx])
    candidates.append(tr)
    for cell in candidates:
        for link in cell.find_all("a"):
            m = _ISIN_RE.search(str(link.get("href", "")).upper())
            if m:
                return m.group(1)
    m = _ISIN_RE.search(_clean(tr.get_text()).upper())
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# Sample fallback
# ---------------------------------------------------------------------------
def load_sample() -> list[ScreenerBond]:
    """Load the bundled, clearly-labelled sample universe (offline fallback)."""
    if not _SAMPLE_CSV.exists():
        return []
    out: list[ScreenerBond] = []
    with _SAMPLE_CSV.open() as fh:
        for r in csv.DictReader(fh):
            out.append(
                ScreenerBond(
                    isin=r["isin"], name=r["name"], market=r.get("market", "SAMPLE"),
                    country=r.get("country", "IT"), type=r.get("type", "govt"),
                    price=float(r["price"]) if r.get("price") else None,
                    coupon=float(r["coupon"]) if r.get("coupon") else None,
                    maturity=_parse_date(r["maturity"]) if r.get("maturity") else None,
                    currency=r.get("currency", "EUR"),
                )
            )
    return out


def _f(v: str | None) -> float | None:
    """Parse a CSV cell to float, treating blanks as missing."""
    if v is None or str(v).strip() == "":
        return None
    try:
        return float(v)
    except ValueError:
        return None


def load_lseg_bundled() -> list[ScreenerBond]:
    """Load the committed LSEG comparables snapshot (real Italian sovereigns).

    A point-in-time LSEG export, pulled via the connector and committed by
    ``scripts/build_lseg_dataset.py``. It carries LSEG's own bid yield,
    modified duration and G-spread so the screener can cross-check them
    against the platform's ICMA engine. Personal / educational use only —
    LSEG data carries redistribution terms.
    """
    if not _LSEG_CSV.exists():
        return []
    out: list[ScreenerBond] = []
    with _LSEG_CSV.open() as fh:
        for r in csv.DictReader(fh):
            out.append(
                ScreenerBond(
                    isin=r["ISIN"], name=r["Name"], market="lseg",
                    country=r.get("Country", "IT"), type=r.get("Type", "govt"),
                    price=_f(r.get("Price")), coupon=_f(r.get("Coupon")),
                    maturity=_parse_date(r["Maturity"]) if r.get("Maturity") else None,
                    currency=r.get("Currency", "EUR"),
                    lseg_yield=_f(r.get("LSEGYield")),
                    lseg_mod_duration=_f(r.get("LSEGModDur")),
                    gspread=_f(r.get("GSpread")),
                    quote_date=(r.get("QuoteDate") or None),
                )
            )
    return out


# ---------------------------------------------------------------------------
# Screener
# ---------------------------------------------------------------------------
# Every screener frame carries exactly these columns, in this order — including
# when the universe is empty — so downstream sorting/filtering is always safe.
SCREENER_COLUMNS: list[str] = [
    "ISIN", "Name", "Mkt", "Country", "Type", "Coupon%", "Price",
    "YTM%", "NetYTM%", "Curr.Yield%", "ModDur", "Accrued", "Maturity", "Years", "Curr",
]


class BondScreener:
    """Computes the analytics table of a bond universe."""

    def __init__(self) -> None:
        self.engine = BondEngine()

    def build_table(self, bonds: list[ScreenerBond], tax_key: str = "IT_GOV_WHITELIST",
                    settlement: date | None = None) -> pd.DataFrame:
        """Compute the full screener DataFrame for the given tax profile.

        ``Years`` runs from ``settlement`` (default: today). A bond that carries
        its quote date is priced on that date, because an old price settled
        today would give a yield nobody ever quoted.
        """
        today = settlement or date.today()
        # Provider cross-check columns are appended only when the universe
        # actually carries them (the LSEG snapshot), so the standard schema
        # (SCREENER_COLUMNS) stays untouched for every other source.
        has_lseg = any(
            b.lseg_yield is not None or b.lseg_mod_duration is not None
            or b.gspread is not None
            for b in bonds
        )
        has_dates = any(b.quote_date for b in bonds)
        recs: list[dict] = []
        for b in bonds:
            rec = {
                "ISIN": b.isin, "Name": b.name, "Mkt": b.market, "Country": b.country,
                "Type": b.type, "Coupon%": b.coupon, "Price": b.price,
                "Maturity": b.maturity.isoformat() if b.maturity else None,
                "Years": round((b.maturity - today).days / 365.25, 2) if b.maturity else None,
                "Curr": b.currency,
                # Analytics columns are always present (None when not computable)
                # so downstream sorting/filtering never hits a missing column.
                "YTM%": None, "NetYTM%": None, "Curr.Yield%": None,
                "ModDur": None, "Accrued": None,
            }
            if has_lseg:
                # The engine above stays authoritative; these sit beside it.
                # YTMΔ is our gross YTM minus the provider's yield, in bps — a
                # small number means the ICMA engine agrees with LSEG.
                rec.update({
                    "LSEG Yld%": b.lseg_yield, "LSEG ModDur": b.lseg_mod_duration,
                    "G-Spread": b.gspread, "YTMΔ(bps)": None,
                })
            if has_dates:
                rec["QuoteDate"] = b.quote_date
            settle = settlement or _parse_date(b.quote_date or "") or today
            # Compute yields only for priced, fixed-coupon bonds with a future maturity.
            if b.price and b.maturity and b.maturity > settle and b.type in ("govt", "eurobond") and b.coupon is not None:
                try:
                    freq = b.freq or MOT_LISTS.get(b.market, {}).get("freq") or 2
                    bond = Bond(
                        face_value=100.0, coupon_rate=(b.coupon or 0) / 100.0,
                        frequency=int(freq),
                        # Unknown here and only bounds the coupon schedule: any
                        # date before the current coupon period gives the same
                        # result, one after it would drop coupons (50-year bonds).
                        issue_date=date(settle.year - 2, 1, 1),
                        maturity_date=b.maturity, settlement_date=settle,
                        clean_price=float(b.price), isin=b.isin, name=b.name,
                    )
                    res = self.engine.analyse(bond, tax_key=tax_key)
                    rec["YTM%"] = round(res.ytm_gross * 100, 3)
                    rec["NetYTM%"] = round(res.ytm_net * 100, 3)
                    rec["ModDur"] = res.modified_duration
                    rec["Curr.Yield%"] = round((b.coupon / b.price) * 100, 3) if b.price else None
                    rec["Accrued"] = res.accrued_interest
                    if has_lseg and b.lseg_yield is not None:
                        rec["YTMΔ(bps)"] = round((res.ytm_gross * 100 - b.lseg_yield) * 100, 1)
                except Exception:  # noqa: BLE001
                    pass
            recs.append(rec)
        df = pd.DataFrame(recs, columns=SCREENER_COLUMNS if not recs else None)
        # Guarantee the full schema even for an empty universe, then order it.
        for col in SCREENER_COLUMNS:
            if col not in df.columns:
                df[col] = None
        extra = [c for c in df.columns if c not in SCREENER_COLUMNS]
        return df[SCREENER_COLUMNS + extra]


def tax_profile_options() -> dict[str, str]:
    return {k: v.name for k, v in TAX_PROFILES.items()}

# ---------------------------------------------------------------------------
# Screener filtering
#
# Extracted from the Streamlit page because that is where the empty-table bug
# lived: UI glue is not covered by tests, so a filter that silently excluded
# every row went unnoticed. As pure functions these are testable.
# ---------------------------------------------------------------------------

DEFAULT_MAX_YEARS = 30.0

# Italian *sovereign* series (Republic of Italy). Municipal bonds (Città di
# Torino, Comune di Foggia …), corporates and foreign govvies (Bund/OAT/Bonos)
# are not these, so an allow-list on the series prefix keeps only state paper.
_SOVEREIGN_RE = re.compile(
    r"^\s*(BTP|BTPS|BOT|BOTS|CCT|CCTS|CCTEU|CCT-EU|CTZ)\b", re.IGNORECASE
)
_SOVEREIGN_CONTAINS = ("REPUBBLICA ITALIANA", "BTP ITALIA", "BTP EUR",
                       "ITALY GOVT", "BUONI DEL TESORO", "BUONI ORDINARI DEL TESORO")
# How data vendors write the Republic itself: "Italy 3.85% 07/2034".
_VENDOR_ITALY_RE = re.compile(r"^ITALY\s+\d", re.IGNORECASE)


def is_italian_sovereign(name: str | None, isin: str | None = None) -> bool:
    """True only for Republic-of-Italy sovereign series (BTP/BOT/CCT/CTZ…).

    Positive allow-list so municipal issuers (Torino, Foggia), corporates and
    foreign sovereigns are all excluded, whatever source they came from.
    """
    n = (name or "").upper().strip()
    if not n:
        return False
    if _SOVEREIGN_RE.match(n) or _VENDOR_ITALY_RE.match(n):
        return True
    return any(k in n for k in _SOVEREIGN_CONTAINS)


def italian_sovereigns_only(df: "pd.DataFrame") -> "pd.DataFrame":
    """Keep only Italian state bonds (drops municipals, corporates, foreign)."""
    if df.empty or "Name" not in df.columns:
        return df.copy()
    isin = df["ISIN"] if "ISIN" in df.columns else pd.Series([None] * len(df), index=df.index)
    mask = [is_italian_sovereign(n, i) for n, i in zip(df["Name"], isin)]
    return df[pd.Series(mask, index=df.index)].copy()


def screener_year_bounds(df: "pd.DataFrame", fallback: float = DEFAULT_MAX_YEARS) -> float:
    """Upper bound for the years-to-maturity slider.

    Returns `fallback` when the column is absent, empty, all-NaN, or
    non-positive. The previous inline expression was
    ``float(df["Years"].dropna().max() or 30)``, which looks like it guards
    against a missing column but does not: ``max()`` on an all-NaN column
    returns NaN, NaN is truthy, so ``or 30`` never fires and the bound became
    NaN. A NaN bound collapses the slider and makes the range filter
    all-False, which is how the screener came to report instruments loaded
    and none shown.
    """
    if "Years" not in df:
        return fallback
    known = df["Years"].dropna()
    if known.empty:
        return fallback
    top = float(known.max())
    if not math.isfinite(top) or top <= 0:
        return fallback
    # Round UP, never to nearest: the bound doubles as the range filter's
    # upper limit, and round(9.25, 1) is 9.2, which would put the
    # longest-dated bond just outside its own slider and filter it out.
    return math.ceil(top * 10.0) / 10.0


def filter_screener(
    df: "pd.DataFrame",
    countries: "Sequence[str] | None" = None,
    types: "Sequence[str] | None" = None,
    years_range: "tuple[float, float] | None" = None,
    min_net_ytm: float = 0.0,
) -> "pd.DataFrame":
    """Apply the screener's filters.

    Instruments whose maturity did not parse are kept while the lower bound of
    `years_range` sits at zero. Excluding them is what turned a date-format
    change into an empty table with nothing to explain it; keeping them makes
    a parsing problem show up as rows with blank yields, which is diagnosable.
    """
    if df.empty:
        return df.copy()

    mask = pd.Series(True, index=df.index)
    if countries is not None and "Country" in df:
        mask &= df["Country"].isin(list(countries))
    if types is not None and "Type" in df:
        mask &= df["Type"].isin(list(types))

    if years_range is not None and "Years" in df:
        lo, hi = years_range
        if math.isfinite(lo) and math.isfinite(hi):
            in_range = df["Years"].between(lo, hi)
            if lo <= 0.0:
                in_range = in_range | df["Years"].isna()
            mask &= in_range

    if min_net_ytm > 0 and "NetYTM%" in df:
        mask &= df["NetYTM%"].fillna(-99.0) >= min_net_ytm

    return df[mask].copy()

# ---------------------------------------------------------------------------
# Resilient extraction
#
# The list page's header row could not be mapped at all — every column index
# came back None, so prices and maturities were missing for all 45 rows while
# ISINs came through fine. The difference: ISIN extraction scans the whole row
# with a regex and never touches a column index. These helpers apply the same
# principle to the remaining fields, so a header change or a reordered table
# degrades instead of emptying the screener.
# ---------------------------------------------------------------------------

# Borsa Italiana encodes maturities in instrument names using Italian
# two-letter month codes: "BTP-1AG34" is 1 August 2034.
_IT_MONTH_CODES = {
    "GE": 1, "FB": 2, "MZ": 3, "AP": 4, "MG": 5, "GN": 6,
    "LG": 7, "AG": 8, "ST": 9, "OT": 10, "NV": 11, "DC": 12,
}
_CODES = "|".join(_IT_MONTH_CODES)
# With a day: "BTP-1AG34", "CCT-EU 15OT30".
_NAME_CODE_RE = re.compile(
    rf"(?<![A-Z0-9])(\d{{1,2}})\s*({_CODES})\s*(\d{{2}})(?![0-9])", re.IGNORECASE
)
# Without a day, which is the common listing form: "BTP TF 3,85% LG34 EUR".
_NAME_CODE_NODAY_RE = re.compile(
    rf"(?<![A-Z0-9])({_CODES})\s*(\d{{2}})(?![0-9])", re.IGNORECASE
)
_NAME_DATE_RE = re.compile(r"\b(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})\b")
# "1 Ago 2034", "01 Agosto 2034", "1-Jul-2034" — full or abbreviated
# month word between a day and a 4-digit year.
_NAME_MONTHWORD_RE = re.compile(
    r"\b(\d{1,2})[\s\-]+([A-Za-z]{3,9})[\s\-]+((?:19|20)\d{2})\b"
)
_NAME_COUPON_RE = re.compile(r"(\d{1,2}(?:[.,]\d{1,3})?)\s*%")

# Plausible clean-price band for a listed bond, used to identify the price
# column by content when the header cannot be read.
_PRICE_MIN, _PRICE_MAX = 1.0, 1000.0


def maturity_from_name(name: str) -> date | None:
    """Recover a maturity from the instrument name.

    Worth having on its own merits: the MOT list page may not carry a
    maturity column at all, since that lives on each bond's detail page.
    Italian government bond names encode it either as a plain date or with
    the two-letter month code convention ("BTP-1AG34").
    """
    if not name:
        return None

    m = _NAME_DATE_RE.search(name)
    if m:
        day, month, year = (int(g) for g in m.groups())
        if year < 100:
            year += 2000 if year < 70 else 1900
        if 1 <= month <= 12 and 1 <= day <= 31:
            try:
                return date(year, month, day)
            except ValueError:
                pass

    # Full month word: "Btp 1 Ago 2034", "1 Agosto 2034" (rendimentibtp style).
    m = _NAME_MONTHWORD_RE.search(name)
    if m:
        day = int(m.group(1))
        month = _MONTHS.get(m.group(2)[:3].lower())
        year = int(m.group(3))
        if month:
            try:
                return date(year, month, day)
            except ValueError:
                return None

    m = _NAME_CODE_RE.search(name)
    if m:
        day = int(m.group(1))
        month = _IT_MONTH_CODES[m.group(2).upper()]
        year = 2000 + int(m.group(3))
        try:
            return date(year, month, day)
        except ValueError:
            return None

    # Day-less form, which is how the listing usually writes it. Italian
    # government bonds mature on the 1st or the 15th and the name does not
    # say which, so the 1st is assumed. The cost is at most a fortnight of
    # term: on a ten-year bond that moves the yield by well under a basis
    # point, which is immaterial next to having no maturity at all.
    m = _NAME_CODE_NODAY_RE.search(name)
    if m:
        month = _IT_MONTH_CODES[m.group(1).upper()]
        year = 2000 + int(m.group(2))
        try:
            return date(year, month, 1)
        except ValueError:
            return None
    return None


def coupon_from_name(name: str) -> float | None:
    """Recover a coupon rate from a name like "BTP TF 3,85% LG34"."""
    if not name:
        return None
    m = _NAME_COUPON_RE.search(name)
    if not m:
        return None
    value = _num(m.group(1), max_plausible=100)
    return value if value is not None and 0 <= value <= 25 else None


def _infer_column(
    grid: "list[list[str]]", predicate, min_hits: int = 3, min_share: float = 0.5
) -> int | None:
    """Pick the column whose cells most often satisfy `predicate`.

    Column-wise rather than per-row: a single row cannot tell a price from a
    volume, but a column whose values are consistently in the price band
    across forty rows can.
    """
    if not grid:
        return None
    width = max(len(r) for r in grid)
    best, best_hits = None, 0
    for col in range(width):
        cells = [r[col] for r in grid if col < len(r)]
        if not cells:
            continue
        hits = sum(1 for c in cells if predicate(c))
        if hits >= min_hits and hits >= min_share * len(cells) and hits > best_hits:
            best, best_hits = col, hits
    return best


def _looks_like_future_date(txt: str) -> bool:
    d = _parse_date(txt)
    return d is not None and d > date(1990, 1, 1)


def _looks_like_price(txt: str) -> bool:
    v = _num(txt, max_plausible=10_000)
    return v is not None and _PRICE_MIN <= v <= _PRICE_MAX
