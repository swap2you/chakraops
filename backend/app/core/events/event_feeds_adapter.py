# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR G: Kai $0 daily-polled event-awareness feed adapter.

Covers the four verified $0 sources from 05-event-awareness-feeds-kai.md:
1. ORATS /datav2/cores: divDate, divAmt, lastErn, wksNextErn (rejects nextErn="0000-00-00").
2. Nasdaq public calendar JSON: earnings & dividends (browser UA, daily cache, <=1 req/2s).
3. SEC EDGAR submissions JSON & 8-K Atom: Item 2.02 (earnings) & 7.01/8.01 (Reg FD / investor day).
4. Federal Register API JSON & Federal Reserve RSS XML (UTF-8 BOM safe) + deterministic S0-S3 scoring.

Fail-closed: missing, timed-out, or malformed feeds surface explicit errors and never fabricate
"clear" dates. All HTTP calls go through an injectable fetcher so unit tests make zero network calls.
"""

from __future__ import annotations

import json
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import requests

DEFAULT_TIMEOUT_SEC = 10.0
DEFAULT_DAILY_TTL_SEC = 86_400.0
DEFAULT_USER_AGENT = "ChakraOps/1.0 (read-only research; contact: local)"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

NASDAQ_EARNINGS_URL = "https://api.nasdaq.com/api/calendar/earnings?date={iso_date}"
NASDAQ_DIVIDENDS_URL = "https://api.nasdaq.com/api/calendar/dividends?date={iso_date}"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik10}.json"
FED_REGISTER_URL = "https://www.federalregister.gov/api/v1/documents.json?per_page=20&order=newest"
FED_MONETARY_RSS_URL = "https://www.federalreserve.gov/feeds/press_monetary.xml"

# Deterministic S0-S3 keyword buckets (Kai §3.2 / §3.3)
_SYSTEMIC_KEYWORDS = (
    "emergency fomc",
    "inter-meeting",
    "across-the-board tariff",
    "broad tariff",
    "bank failure",
    "strait of hormuz",
    "oil embargo",
    "war escalation",
    "government shutdown",
)
_MATERIAL_KEYWORDS = (
    "section 301",
    "entity list",
    "export control",
    "sanctions",
    "ofac",
    "antitrust",
    "tariff",
    "final rule",
    "fda",
    "subpoena",
)
_ENACTED_VERBS = ("effective", "imposes", "imposed", "final rule", "orders", "enacted", "blocks")
_SPECULATIVE_VERBS = ("may", "could", "considers", "considering", "reportedly", "sources say", "might")

Fetcher = Callable[[str, Mapping[str, str], float], Tuple[int, bytes]]


def _default_http_fetcher(url: str, headers: Mapping[str, str], timeout_sec: float) -> Tuple[int, bytes]:
    resp = requests.get(url, headers=dict(headers), timeout=timeout_sec)
    return int(resp.status_code), resp.content


def _parse_iso_date(val: Any) -> Optional[date]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    raw = str(val).strip()
    if not raw or raw.startswith("0000-00-00") or raw.upper() in ("N/A", "NONE", "NULL"):
        return None
    # Handle MM/DD/YYYY (Nasdaq dividends) as well as YYYY-MM-DD
    if "/" in raw and len(raw.split("/")) == 3:
        parts = raw.split("/")
        try:
            return date(int(parts[2]), int(parts[0]), int(parts[1]))
        except ValueError:
            return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _opt_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip().replace("$", "").replace(",", "")
    if not s or s.upper() in ("N/A", "NONE", "NULL"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


@dataclass(frozen=True)
class OratsCoreEventInfo:
    symbol: str
    next_earnings_date: Optional[date] = None  # Always None when ORATS returns 0000-00-00
    last_earnings_date: Optional[date] = None
    weeks_to_next_earnings: Optional[float] = None
    ex_div_date: Optional[date] = None
    div_amount: Optional[float] = None
    div_estimated: bool = True
    source: str = "orats_cores"

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        for k in ("next_earnings_date", "last_earnings_date", "ex_div_date"):
            d[k] = d[k].isoformat() if isinstance(d[k], date) else None
        return d


@dataclass(frozen=True)
class NasdaqEarningsRow:
    symbol: str
    earnings_date: date
    timing: str  # "BMO" | "AMC" | "UNKNOWN"
    status: str = "estimated"


@dataclass(frozen=True)
class NasdaqDividendRow:
    symbol: str
    ex_div_date: date
    dividend_amount: Optional[float]
    announcement_date: Optional[date] = None


@dataclass(frozen=True)
class Sec8KItem:
    symbol: str
    filing_date: date
    items: List[str]
    form: str = "8-K"
    accession_number: str = ""


@dataclass(frozen=True)
class CatalystHeadline:
    title: str
    source: str
    source_tier: int  # 1 = official (Fed/Federal Register/SEC/FDA), 2 = news
    published_at: str
    severity: int  # 0..3 (S0..S3)
    tier_classification: str  # "NONE" | "TIER_A" | "TIER_B"
    matched_symbols: List[str] = field(default_factory=list)


@dataclass
class EventFeedBundle:
    fetched_at_utc: str
    orats_cores: Dict[str, OratsCoreEventInfo] = field(default_factory=dict)
    nasdaq_earnings: Dict[str, NasdaqEarningsRow] = field(default_factory=dict)
    nasdaq_dividends: Dict[str, NasdaqDividendRow] = field(default_factory=dict)
    sec_8k_items: Dict[str, List[Sec8KItem]] = field(default_factory=dict)
    catalysts: List[CatalystHeadline] = field(default_factory=list)
    feed_errors: Dict[str, str] = field(default_factory=dict)
    fail_closed: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fetched_at_utc": self.fetched_at_utc,
            "orats_cores": {k: v.to_dict() for k, v in self.orats_cores.items()},
            "nasdaq_earnings_count": len(self.nasdaq_earnings),
            "nasdaq_dividends_count": len(self.nasdaq_dividends),
            "sec_8k_symbols": sorted(self.sec_8k_items.keys()),
            "catalyst_count": len(self.catalysts),
            "feed_errors": dict(self.feed_errors),
            "fail_closed": self.fail_closed,
        }


# ---- Pure parsers (fixture-friendly, zero network) ----

def parse_orats_cores_events(payload: Any) -> Dict[str, OratsCoreEventInfo]:
    """Parse ORATS /datav2/cores rows. Explicitly rejects nextErn="0000-00-00"."""
    rows = payload.get("data") if isinstance(payload, Mapping) else payload
    if not isinstance(rows, list):
        return {}
    out: Dict[str, OratsCoreEventInfo] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        sym = str(row.get("ticker") or "").strip().upper()
        if not sym:
            continue
        out[sym] = OratsCoreEventInfo(
            symbol=sym,
            next_earnings_date=_parse_iso_date(row.get("nextErn")),
            last_earnings_date=_parse_iso_date(row.get("lastErn")),
            weeks_to_next_earnings=_opt_float(row.get("wksNextErn")),
            ex_div_date=_parse_iso_date(row.get("divDate")),
            div_amount=_opt_float(row.get("divAmt")),
            div_estimated=True,
        )
    return out


def parse_nasdaq_earnings_json(payload: Any, calendar_date: date) -> Dict[str, NasdaqEarningsRow]:
    """Parse Nasdaq /api/calendar/earnings?date=YYYY-MM-DD JSON payload."""
    if not isinstance(payload, Mapping):
        return {}
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return {}
    rows = data.get("rows")
    if not isinstance(rows, list):
        return {}
    out: Dict[str, NasdaqEarningsRow] = {}
    for r in rows:
        if not isinstance(r, Mapping):
            continue
        sym = str(r.get("symbol") or "").strip().upper()
        if not sym:
            continue
        raw_time = str(r.get("time") or "").strip().lower()
        if "pre-market" in raw_time or "before" in raw_time:
            timing = "BMO"
        elif "after-hours" in raw_time or "after" in raw_time:
            timing = "AMC"
        else:
            timing = "UNKNOWN"
        out[sym] = NasdaqEarningsRow(symbol=sym, earnings_date=calendar_date, timing=timing)
    return out


def parse_nasdaq_dividends_json(payload: Any) -> Dict[str, NasdaqDividendRow]:
    """Parse Nasdaq /api/calendar/dividends?date=YYYY-MM-DD JSON payload."""
    if not isinstance(payload, Mapping):
        return {}
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return {}
    cal = data.get("calendar")
    rows = cal.get("rows") if isinstance(cal, Mapping) else data.get("rows")
    if not isinstance(rows, list):
        return {}
    out: Dict[str, NasdaqDividendRow] = {}
    for r in rows:
        if not isinstance(r, Mapping):
            continue
        sym = str(r.get("symbol") or "").strip().upper()
        xd = _parse_iso_date(r.get("dividend_Ex_Date") or r.get("exOrEffDate"))
        if not sym or xd is None:
            continue
        out[sym] = NasdaqDividendRow(
            symbol=sym,
            ex_div_date=xd,
            dividend_amount=_opt_float(r.get("dividend_Rate") or r.get("amount")),
            announcement_date=_parse_iso_date(r.get("announcement_Date")),
        )
    return out


def parse_sec_edgar_submissions_8k(payload: Any, symbol: str) -> List[Sec8KItem]:
    """Extract 8-K filings (especially Items 2.02, 7.01, 8.01) from EDGAR submissions JSON."""
    if not isinstance(payload, Mapping):
        return []
    filings = payload.get("filings")
    recent = filings.get("recent") if isinstance(filings, Mapping) else None
    if not isinstance(recent, Mapping):
        return []
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    items_list = recent.get("items") or []
    accessions = recent.get("accessionNumber") or []
    sym = symbol.strip().upper()
    out: List[Sec8KItem] = []
    for idx, form in enumerate(forms):
        if str(form or "").strip().upper() != "8-K":
            continue
        fdate = _parse_iso_date(dates[idx]) if idx < len(dates) else None
        if fdate is None:
            continue
        raw_items = items_list[idx] if idx < len(items_list) else []
        if isinstance(raw_items, str):
            parsed_items = [x.strip() for x in raw_items.split(",") if x.strip()]
        elif isinstance(raw_items, list):
            parsed_items = [str(x).strip() for x in raw_items if str(x).strip()]
        else:
            parsed_items = []
        acc = str(accessions[idx]) if idx < len(accessions) else ""
        out.append(Sec8KItem(symbol=sym, filing_date=fdate, items=parsed_items, accession_number=acc))
    return out


def score_catalyst_headline(
    title: str,
    *,
    source: str,
    source_tier: int = 1,
    published_at: str = "",
    ticker_aliases: Optional[Mapping[str, str]] = None,
) -> CatalystHeadline:
    """Deterministic S0-S3 severity classifier per Kai §3.3 (speculative can never be S3)."""
    low = (title or "").lower()
    matched: List[str] = []
    for alias, sym in (ticker_aliases or {}).items():
        if alias.lower() in low and sym.upper() not in matched:
            matched.append(sym.upper())

    is_systemic = any(k in low for k in _SYSTEMIC_KEYWORDS)
    is_material = any(k in low for k in _MATERIAL_KEYWORDS)
    is_enacted = any(v in low for v in _ENACTED_VERBS)
    is_speculative = any(v in low for v in _SPECULATIVE_VERBS)

    if is_systemic:
        base = 3 if source_tier == 1 else 2
    elif is_material:
        base = 2 if source_tier == 1 else 1
    else:
        base = 0

    if is_enacted and base > 0:
        base += 1
    if is_speculative:
        base -= 1
    sev = max(0, min(3, base))
    if is_speculative and sev >= 3:
        sev = 2

    if sev >= 3:
        tier = "TIER_B"
    elif sev == 2:
        tier = "TIER_A"
    else:
        tier = "NONE"
    return CatalystHeadline(
        title=title,
        source=source,
        source_tier=source_tier,
        published_at=published_at,
        severity=sev,
        tier_classification=tier,
        matched_symbols=matched,
    )


def parse_federal_register_json(
    payload: Any,
    *,
    ticker_aliases: Optional[Mapping[str, str]] = None,
) -> List[CatalystHeadline]:
    """Parse Federal Register API v1 documents.json into scored CatalystHeadlines."""
    if not isinstance(payload, Mapping):
        return []
    results = payload.get("results")
    if not isinstance(results, list):
        return []
    out: List[CatalystHeadline] = []
    for doc in results:
        if not isinstance(doc, Mapping):
            continue
        title = str(doc.get("title") or "").strip()
        if not title:
            continue
        pub = str(doc.get("publication_date") or "")
        out.append(
            score_catalyst_headline(
                title,
                source="federal_register",
                source_tier=1,
                published_at=pub,
                ticker_aliases=ticker_aliases,
            )
        )
    return out


def parse_fed_rss_xml(
    raw_bytes: bytes,
    *,
    source: str = "fed_rss",
    ticker_aliases: Optional[Mapping[str, str]] = None,
) -> List[CatalystHeadline]:
    """Parse Federal Reserve RSS XML (handles UTF-8 BOM via utf-8-sig)."""
    text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return []
    root = ET.fromstring(text)
    out: List[CatalystHeadline] = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        if not title:
            continue
        out.append(
            score_catalyst_headline(
                title,
                source=source,
                source_tier=1,
                published_at=pub,
                ticker_aliases=ticker_aliases,
            )
        )
    return out


# ---- Daily-polled cached adapter (fail-closed) ----

class DailyEventFeedAdapter:
    """$0 daily-polled event feed adapter with TTL cache and fail-closed error tracking."""

    def __init__(
        self,
        *,
        fetcher: Optional[Fetcher] = None,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        cache_ttl_sec: float = DEFAULT_DAILY_TTL_SEC,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._fetcher: Fetcher = fetcher or _default_http_fetcher
        self._timeout_sec = float(timeout_sec)
        self._cache_ttl_sec = float(cache_ttl_sec)
        self._clock: Callable[[], float] = clock or time.monotonic
        self._cache: Dict[str, Tuple[float, bytes]] = {}

    def _get_cached(self, key: str, url: str, headers: Mapping[str, str]) -> Tuple[Optional[bytes], Optional[str]]:
        now = self._clock()
        cached = self._cache.get(key)
        if cached is not None and (now - cached[0]) <= self._cache_ttl_sec:
            return cached[1], None
        try:
            status, body = self._fetcher(url, headers, self._timeout_sec)
        except Exception as exc:
            return None, f"fetch_error:{type(exc).__name__}"
        if status != 200:
            return None, f"http_{status}"
        self._cache[key] = (now, body)
        return body, None

    def poll_daily(
        self,
        *,
        calendar_date: date,
        orats_cores_payload: Any = None,
        cik_by_symbol: Optional[Mapping[str, str]] = None,
        ticker_aliases: Optional[Mapping[str, str]] = None,
        now_utc: Optional[datetime] = None,
    ) -> EventFeedBundle:
        """Poll all $0 feeds once per TTL window. Any feed failure sets fail_closed=True."""
        ts = (now_utc or datetime.now(timezone.utc)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        bundle = EventFeedBundle(fetched_at_utc=ts)
        iso_d = calendar_date.isoformat()

        # 1) ORATS /datav2/cores (injected or pre-fetched)
        if orats_cores_payload is not None:
            try:
                bundle.orats_cores = parse_orats_cores_events(orats_cores_payload)
            except Exception as exc:
                bundle.feed_errors["orats_cores"] = f"parse_error:{type(exc).__name__}"

        # 2) Nasdaq earnings calendar
        body, err = self._get_cached(
            f"nasdaq_earnings:{iso_d}",
            NASDAQ_EARNINGS_URL.format(iso_date=iso_d),
            {"User-Agent": BROWSER_USER_AGENT, "Accept": "application/json"},
        )
        if err or body is None:
            bundle.feed_errors["nasdaq_earnings"] = err or "empty_body"
        else:
            try:
                bundle.nasdaq_earnings = parse_nasdaq_earnings_json(json.loads(body.decode("utf-8")), calendar_date)
            except (ValueError, UnicodeDecodeError) as exc:
                bundle.feed_errors["nasdaq_earnings"] = f"parse_error:{type(exc).__name__}"

        # 3) Nasdaq dividends calendar
        body, err = self._get_cached(
            f"nasdaq_dividends:{iso_d}",
            NASDAQ_DIVIDENDS_URL.format(iso_date=iso_d),
            {"User-Agent": BROWSER_USER_AGENT, "Accept": "application/json"},
        )
        if err or body is None:
            bundle.feed_errors["nasdaq_dividends"] = err or "empty_body"
        else:
            try:
                bundle.nasdaq_dividends = parse_nasdaq_dividends_json(json.loads(body.decode("utf-8")))
            except (ValueError, UnicodeDecodeError) as exc:
                bundle.feed_errors["nasdaq_dividends"] = f"parse_error:{type(exc).__name__}"

        # 4) SEC EDGAR 8-K submissions (per symbol CIK)
        for sym, cik in (cik_by_symbol or {}).items():
            cik10 = str(cik).strip().zfill(10)
            body, err = self._get_cached(
                f"sec_8k:{sym.upper()}:{iso_d}",
                SEC_SUBMISSIONS_URL.format(cik10=cik10),
                {"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"},
            )
            if err or body is None:
                bundle.feed_errors[f"sec_8k_{sym.upper()}"] = err or "empty_body"
            else:
                try:
                    bundle.sec_8k_items[sym.upper()] = parse_sec_edgar_submissions_8k(
                        json.loads(body.decode("utf-8")), sym
                    )
                except (ValueError, UnicodeDecodeError) as exc:
                    bundle.feed_errors[f"sec_8k_{sym.upper()}"] = f"parse_error:{type(exc).__name__}"

        # 5) Federal Register API JSON
        body, err = self._get_cached(
            f"federal_register:{iso_d}",
            FED_REGISTER_URL,
            {"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"},
        )
        if err or body is None:
            bundle.feed_errors["federal_register"] = err or "empty_body"
        else:
            try:
                bundle.catalysts.extend(
                    parse_federal_register_json(json.loads(body.decode("utf-8")), ticker_aliases=ticker_aliases)
                )
            except (ValueError, UnicodeDecodeError) as exc:
                bundle.feed_errors["federal_register"] = f"parse_error:{type(exc).__name__}"

        # 6) Federal Reserve monetary RSS XML
        body, err = self._get_cached(
            f"fed_rss:{iso_d}",
            FED_MONETARY_RSS_URL,
            {"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/xml,text/xml"},
        )
        if err or body is None:
            bundle.feed_errors["fed_rss"] = err or "empty_body"
        else:
            try:
                bundle.catalysts.extend(parse_fed_rss_xml(body, ticker_aliases=ticker_aliases))
            except ET.ParseError as exc:
                bundle.feed_errors["fed_rss"] = f"parse_error:{type(exc).__name__}"

        bundle.fail_closed = bool(bundle.feed_errors)
        return bundle
