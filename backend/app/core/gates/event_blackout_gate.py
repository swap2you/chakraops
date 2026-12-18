# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR G: Ren & Kai fail-closed event-blackout gates (event_gate.v1).

Implements 05-event-blackout-rules-ren.md faithfully:
- Earnings blackout: T-5 TD / T-7 CD before earnings through T+1 TD after (T+2 TD
  if BMO/AMC timing unknown); any short option expiring >= earnings date blocked;
  estimated dates treated as real; unknown/missing earnings date or 0000-00-00
  fails closed (EARNINGS_DATE_UNKNOWN).
- ALLOW_IV_CRUSH = False hard invariant (cannot be enabled at runtime).
- Ex-dividend cc_overlay blackout: T-5..T-1 TD before ex-div, trips when
  extrinsic <= 1.25 * dividend OR extrinsic - dividend <= 0.10 OR
  (itm and extrinsic < dividend). Unknown dividend data on a payer fails closed.
  XSP strategies are European cash-settled (no ex-div early assignment).
- Binary FDA permanent exclusion for clinical-stage biotech; blue-chip PDUFA
  T-10 TD..T+2 TD; Investor/Analyst Day & regulatory rulings T-3 TD..T+1 TD.
- Tier-1 macro (FOMC, CPI, PCE, NFP, GDP) & Quad Witching timing gates.
- Tier A single-name/sector cooling-off (2 sessions) and Tier B systemic shock
  (regime_override = "RISK_OFF" for all 4 strategies).
- Closing (allow_close = True) is never blocked; risk-increasing rolls are blocked.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, Iterable, List, Mapping, Optional

TOP4 = ("wheel_csp", "cc_overlay", "xsp_bpcs", "xsp_iron_condor")
SINGLE_STOCK = frozenset({"wheel_csp", "cc_overlay"})
INDEX_STRATEGIES = frozenset({"xsp_bpcs", "xsp_iron_condor"})
ALLOW_IV_CRUSH = False  # HARD OFF; never runtime-configurable
QUOTE_TTL_S = 900
SCHEMA_VERSION = "event_gate.v1"

_STRATEGY_MAP: Dict[str, str] = {
    "wheel_csp": "wheel_csp",
    "cc_overlay": "cc_overlay",
    "covered_call_overlay": "cc_overlay",
    "xsp_bpcs": "xsp_bpcs",
    "xsp_vertical_credit_spread": "xsp_bpcs",
    "xsp_iron_condor": "xsp_iron_condor",
}


class RegimeOverride(str, Enum):
    NONE = "NONE"
    CAUTION = "CAUTION"
    RISK_OFF = "RISK_OFF"


class EventAction(str, Enum):
    ENTRY = "ENTRY"
    ROLL_RISK_REDUCING = "ROLL_RISK_REDUCING"
    ROLL_RISK_INCREASING = "ROLL_RISK_INCREASING"
    CLOSE = "CLOSE"


class EventReason(str, Enum):
    CLEAR = "CLEAR"
    EARNINGS_WINDOW = "EARNINGS_WINDOW"
    EARNINGS_EXPIRY_SPANS = "EARNINGS_EXPIRY_SPANS"
    EARNINGS_DATE_UNKNOWN = "EARNINGS_DATE_UNKNOWN"
    IV_CRUSH_DISABLED = "IV_CRUSH_DISABLED"
    EXDIV_EARLY_ASSIGNMENT_RISK = "EXDIV_EARLY_ASSIGNMENT_RISK"
    DIVIDEND_DATA_UNKNOWN = "DIVIDEND_DATA_UNKNOWN"
    FDA_BINARY_EXCLUDED = "FDA_BINARY_EXCLUDED"
    FDA_DECISION_WINDOW = "FDA_DECISION_WINDOW"
    CORPORATE_EVENT_WINDOW = "CORPORATE_EVENT_WINDOW"
    REGULATORY_RULING_WINDOW = "REGULATORY_RULING_WINDOW"
    MACRO_TIER1_WINDOW = "MACRO_TIER1_WINDOW"
    MACRO_CALENDAR_UNAVAILABLE = "MACRO_CALENDAR_UNAVAILABLE"
    OPEX_WINDOW = "OPEX_WINDOW"
    GEO_TIER_A_COOLING_OFF = "GEO_TIER_A_COOLING_OFF"
    GEO_TIER_B_RISK_OFF = "GEO_TIER_B_RISK_OFF"
    MEGACAP_EARNINGS_CLUSTER = "MEGACAP_EARNINGS_CLUSTER"
    SYSTEMIC_REGULATORY_SHOCK = "SYSTEMIC_REGULATORY_SHOCK"
    ROLL_RISK_INCREASING = "ROLL_RISK_INCREASING"
    EVENT_DATA_STALE = "EVENT_DATA_STALE"
    STRATEGY_UNKNOWN = "STRATEGY_UNKNOWN"
    EVALUATION_ERROR = "EVALUATION_ERROR"


@dataclass(frozen=True)
class EventGateResult:
    allow_entry: bool
    allow_roll: bool
    regime_override: str  # RegimeOverride value
    blackout_reason: str  # primary EventReason value
    expires_at: str  # UTC ISO-8601
    strategy_id: str
    symbol: str
    evaluated_at_utc: str  # UTC ISO-8601
    fail_closed_triggered: bool
    data_freshness_ok: bool
    reasons: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    size_multiplier: float = 1.0  # 0.5 on mega-cap cluster / X-date throttle
    allow_close: bool = True  # invariant: always True
    allow_iv_crush: bool = False  # invariant: always False
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _num(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _parse_date(value: Any) -> Optional[date]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if not raw or raw.startswith("0000-00-00"):
            return None
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None
    return None


def fail_closed_result(
    strategy_id: Optional[str],
    symbol: Optional[str],
    now_utc: datetime,
    reason: EventReason = EventReason.EVALUATION_ERROR,
    fresh: bool = False,
) -> EventGateResult:
    return EventGateResult(
        allow_entry=False,
        allow_roll=False,
        regime_override=RegimeOverride.RISK_OFF.value,
        blackout_reason=reason.value,
        expires_at=_iso(now_utc),
        strategy_id=str(strategy_id or ""),
        symbol=str(symbol or "").upper(),
        evaluated_at_utc=_iso(now_utc),
        fail_closed_triggered=True,
        data_freshness_ok=fresh,
        reasons=[reason.value],
        warnings=[],
        size_multiplier=1.0,
        allow_close=True,
        allow_iv_crush=False,
    )


def _td_between(a: date, b: date, holidays: Iterable[date] = frozenset()) -> int:
    """Trading days from a to b (b >= a), NYSE weekdays minus holidays."""
    hol = frozenset(holidays)
    n = 0
    d = a
    while d < b:
        d += timedelta(days=1)
        if d.weekday() < 5 and d not in hol:
            n += 1
    return n


def _in_pre_earnings(
    today: date,
    earnings_date: date,
    *,
    td: int = 5,
    cd: int = 7,
    holidays: frozenset[date] = frozenset(),
) -> bool:
    if today > earnings_date:
        return False
    return _td_between(today, earnings_date, holidays) <= td or (earnings_date - today).days <= cd


def tighten_regime(current_regime: Optional[str], override: Optional[str]) -> Optional[str]:
    """Apply regime_override strictly monotonically (can tighten, never loosen)."""
    order = {"RISK_ON": 0, "CAUTION": 1, "RISK_OFF": 2}
    ov = str(override or "").strip().upper()
    if ov not in order:
        return current_regime
    cur = str(current_regime or "").strip().upper()
    if cur not in order:
        return ov
    return ov if order[ov] > order[cur] else cur


def evaluate_event_gate(
    payload: Mapping[str, Any],
    now_utc: Optional[datetime] = None,
) -> EventGateResult:
    """Evaluate all Ren & Kai event-blackout gates (fail-closed, deterministic)."""
    now = now_utc or datetime.now(timezone.utc)
    if not isinstance(payload, Mapping):
        return fail_closed_result("", "", now, EventReason.EVALUATION_ERROR)
    raw_sid = str(payload.get("strategy_id") or "").strip().lower()
    sid = _STRATEGY_MAP.get(raw_sid)
    sym = str(payload.get("symbol") or "").strip().upper()
    try:
        if sid not in TOP4:
            return fail_closed_result(raw_sid, sym, now, EventReason.STRATEGY_UNKNOWN)

        today = _parse_date(payload.get("as_of_date"))
        if today is None:
            return fail_closed_result(sid, sym, now, EventReason.EVALUATION_ERROR)

        exp = _parse_date(payload.get("expiry"))
        hol = frozenset(
            d for d in (_parse_date(h) for h in (payload.get("holidays") or [])) if d is not None
        )
        reasons: List[EventReason] = []
        warns: List[str] = []
        mult = 1.0
        override = RegimeOverride.NONE
        fc = False
        fresh = True

        # ---- 1) Feed freshness
        feed_ages = payload.get("feed_ages_s") or {}
        feed_ttls = payload.get("feed_ttl_s") or {}
        if isinstance(feed_ages, Mapping):
            for k, age in feed_ages.items():
                age_num = _num(age)
                ttl_num = _num(feed_ttls.get(k, QUOTE_TTL_S)) if isinstance(feed_ttls, Mapping) else QUOTE_TTL_S
                if ttl_num is None or ttl_num <= 0:
                    ttl_num = QUOTE_TTL_S
                if age_num is None or age_num < 0 or age_num > ttl_num:
                    reasons.append(EventReason.EVENT_DATA_STALE)
                    fc = True
                    fresh = False

        # ---- 2) Single-stock rules (wheel_csp, cc_overlay)
        if sid in SINGLE_STOCK:
            # 2a) Earnings blackout (fail-closed; IV_CRUSH hard OFF)
            if payload.get("iv_crush_requested"):
                reasons.append(EventReason.IV_CRUSH_DISABLED)

            if payload.get("has_earnings", True):
                raw_e = payload.get("earnings_date")
                status = str(payload.get("earnings_status") or "").strip().lower()
                if isinstance(raw_e, (list, tuple)):
                    parsed_dates = [d for d in (_parse_date(x) for x in raw_e) if d is not None]
                    e_date = min(parsed_dates) if parsed_dates else None
                else:
                    e_date = _parse_date(raw_e)

                if e_date is None or status in ("", "missing", "unknown"):
                    reasons.append(EventReason.EARNINGS_DATE_UNKNOWN)
                    fc = True
                else:
                    if status == "estimated":
                        warns.append("EARNINGS_DATE_ESTIMATED")
                    timing = str(payload.get("earnings_timing") or "").strip().upper()
                    post_td = 1 if timing in ("BMO", "AMC") else 2
                    after = _td_between(e_date, today, hol) if today > e_date else -1
                    if _in_pre_earnings(today, e_date, holidays=hol) or (0 <= after <= post_td):
                        reasons.append(EventReason.EARNINGS_WINDOW)
                    if exp is None:
                        reasons.append(EventReason.EARNINGS_DATE_UNKNOWN)
                        fc = True
                    elif exp >= e_date and today <= e_date:
                        call_away_override = (
                            sid == "cc_overlay" and payload.get("call_away_intended") is True
                        )
                        if not call_away_override:
                            reasons.append(EventReason.EARNINGS_EXPIRY_SPANS)
                        else:
                            warns.append("CC_EARNINGS_CALL_AWAY_OVERRIDE")

            # 2b) Ex-dividend early-assignment protection (cc_overlay)
            if sid == "cc_overlay" and payload.get("dividend_payer", None) is not False:
                xd = _parse_date(payload.get("ex_div_date"))
                dv = _num(payload.get("dividend_amount"))
                ext = _num(payload.get("short_call_extrinsic"))
                if xd is None or dv is None or dv < 0 or ext is None:
                    reasons.append(EventReason.DIVIDEND_DATA_UNKNOWN)
                    fc = True
                elif exp is None or exp >= xd:
                    t_minus = _td_between(today, xd, hol) if today < xd else -1
                    if 1 <= t_minus <= 5:
                        itm = bool(payload.get("short_call_itm", False))
                        if ext <= 1.25 * dv or (ext - dv) <= 0.10 or (itm and ext < dv):
                            reasons.append(EventReason.EXDIV_EARLY_ASSIGNMENT_RISK)
            elif sid == "wheel_csp":
                drop_pct = _num(payload.get("expected_exdiv_drop_pct"))
                if drop_pct is not None and drop_pct > 2.0:
                    warns.append("EXDIV_DROP_GT_2PCT")

            # 2c) Binary FDA / Investor Day / Regulatory rulings
            if payload.get("clinical_stage_binary") is True and sid == "wheel_csp":
                reasons.append(EventReason.FDA_BINARY_EXCLUDED)
            raw_events = payload.get("events")
            if raw_events is not None and not isinstance(raw_events, (list, tuple)):
                reasons.append(EventReason.CORPORATE_EVENT_WINDOW)
                fc = True
                raw_events = []
            for ev in raw_events or []:
                if not isinstance(ev, Mapping):
                    reasons.append(EventReason.CORPORATE_EVENT_WINDOW)
                    fc = True
                    continue
                ev_date = _parse_date(ev.get("date"))
                ev_type = str(ev.get("type") or "").strip().upper()
                if ev_date is None:
                    reasons.append(EventReason.CORPORATE_EVENT_WINDOW)
                    fc = True
                    continue
                delta = (
                    _td_between(today, ev_date, hol)
                    if today <= ev_date
                    else -_td_between(ev_date, today, hol)
                )
                if ev_type == "FDA_BLUECHIP":
                    if (-2 <= delta <= 10) or (exp is not None and exp >= ev_date and today <= ev_date):
                        reasons.append(EventReason.FDA_DECISION_WINDOW)
                elif ev_type in ("INVESTOR_DAY", "KEYNOTE", "REG_RULING"):
                    if -1 <= delta <= 3:
                        code = (
                            EventReason.REGULATORY_RULING_WINDOW
                            if ev_type == "REG_RULING"
                            else EventReason.CORPORATE_EVENT_WINDOW
                        )
                        sc_delta = _num(payload.get("short_call_delta"))
                        if sid == "cc_overlay" and sc_delta is not None and abs(sc_delta) < 0.35:
                            warns.append(code.value)
                        else:
                            reasons.append(code)

            # 2d) Tier A single-name / sector shock cooling-off (2 sessions)
            tier_a_since = _num(payload.get("tier_a_sessions_since"))
            if tier_a_since is not None and tier_a_since < 2:
                reasons.append(EventReason.GEO_TIER_A_COOLING_OFF)

        # ---- 3) Index strategies (xsp_bpcs, xsp_iron_condor)
        if sid in INDEX_STRATEGIES:
            cw = _num(payload.get("megacap_cluster_weight"))
            if cw is None:
                warns.append("MEGACAP_CLUSTER_UNVERIFIED")
            elif cw >= 0.25:
                mult = min(mult, 0.5)
                warns.append(EventReason.MEGACAP_EARNINGS_CLUSTER.value)

        # ---- 4) Tier-1 macro & quad witching (all 4 strategies)
        if payload.get("macro_calendar_ok") is not True:
            reasons.append(EventReason.MACRO_CALENDAR_UNAVAILABLE)
            fc = True

        dte = _num(payload.get("dte"))
        if payload.get("tier1_macro_spans_expiry") and (dte is None or dte <= 7):
            reasons.append(EventReason.MACRO_TIER1_WINDOW)
        hrs_macro = _num(payload.get("hours_to_fomc_or_cpi"))
        if hrs_macro is not None and hrs_macro <= 24 and (dte is None or dte < 14):
            reasons.append(EventReason.MACRO_TIER1_WINDOW)

        et_hhmm = _num(payload.get("now_et_hhmm"))
        if payload.get("morning_release_today") and (et_hhmm is None or et_hhmm < 1000):
            reasons.append(EventReason.MACRO_TIER1_WINDOW)
        if payload.get("fomc_today") and (et_hhmm is None or et_hhmm < 1500):
            reasons.append(EventReason.MACRO_TIER1_WINDOW)
        if payload.get("quad_witching_today") and (
            et_hhmm is None or (930 <= et_hhmm < 1000) or (1500 <= et_hhmm < 1600)
        ):
            reasons.append(EventReason.OPEX_WINDOW)

        # ---- 5) Tier B systemic shock (all 4 strategies)
        vix = _num(payload.get("vix"))
        vix_pct = _num(payload.get("vix_intraday_pct"))
        spy_pct = _num(payload.get("spy_intraday_pct"))
        tier_b = (
            bool(payload.get("tier_b_flag"))
            or (vix is not None and vix >= 30.0)
            or (vix_pct is not None and vix_pct >= 25.0)
            or (spy_pct is not None and spy_pct <= -2.5)
            or (payload.get("regime_r4") is True)
        )
        if vix is None or spy_pct is None:
            tier_b = True
            fc = True
        if tier_b:
            reasons.append(EventReason.GEO_TIER_B_RISK_OFF)
            override = RegimeOverride.RISK_OFF

        # Deduplicate preserving order
        dedup_reasons: List[str] = []
        for r in reasons:
            rv = r.value
            if rv not in dedup_reasons:
                dedup_reasons.append(rv)

        action = str(payload.get("action") or EventAction.ENTRY.value).strip().upper()
        if action == EventAction.ROLL_RISK_INCREASING.value:
            if EventReason.ROLL_RISK_INCREASING.value not in dedup_reasons:
                dedup_reasons.append(EventReason.ROLL_RISK_INCREASING.value)

        blocked = bool(dedup_reasons)
        allow_entry = not blocked
        allow_roll = (not blocked) and action != EventAction.ROLL_RISK_INCREASING.value
        primary = dedup_reasons[0] if dedup_reasons else EventReason.CLEAR.value

        return EventGateResult(
            allow_entry=allow_entry,
            allow_roll=allow_roll,
            regime_override=override.value,
            blackout_reason=primary,
            expires_at=_iso(now + timedelta(seconds=QUOTE_TTL_S)),
            strategy_id=sid,
            symbol=sym,
            evaluated_at_utc=_iso(now),
            fail_closed_triggered=fc,
            data_freshness_ok=fresh,
            reasons=dedup_reasons,
            warnings=warns,
            size_multiplier=mult,
            allow_close=True,
            allow_iv_crush=False,
        )
    except Exception:
        return fail_closed_result(sid or raw_sid, sym, now, EventReason.EVALUATION_ERROR)
