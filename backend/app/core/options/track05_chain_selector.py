# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR G: Live ORATS chain selector + freshness guard + XSP multi-leg spread/condor selector.

Wires existing modules:
- app.core.orats.orats_freshness (fail-closed staleness guard)
- app.core.orats.orats_client.get_orats_live_strikes
- app.core.options.v2.csp_chain_v2.run_csp_stage2_v2
- app.core.options.v2.cc_chain_v2.run_cc_stage2_v2
- app.core.decision_engine.round4_rules.get_round4_entry_window

Adds multi-leg XSP Bull Put Credit Spread (xsp_bpcs) and XSP Iron Condor (xsp_iron_condor)
selection with real short/long strikes, net credit, width, max loss, DTE, and delta.
XSP strategies remain paper_only=True until XSP permissions are explicitly verified.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from app.core.decision_engine.round4_rules import (
    ROUND4_XSP_MIN_CREDIT_PCT_OF_WIDTH,
    ROUND4_XSP_SPREAD_WIDTH,
    get_round4_entry_window,
    normalize_round4_strategy,
)
from app.core.options.v2.cc_chain_v2 import Stage2V2Result as CcStage2Result
from app.core.options.v2.cc_chain_v2 import run_cc_stage2_v2
from app.core.options.v2.csp_chain_v2 import Stage2V2Result as CspStage2Result
from app.core.options.v2.csp_chain_v2 import run_csp_stage2_v2
from app.core.orats.orats_client import OratsUnavailableError, get_orats_live_strikes
from app.core.orats.orats_freshness import (
    CODE_FUTURE,
    CODE_MALFORMED,
    CODE_STALE,
    CODE_TICKER_MISMATCH,
    CODE_TIMESTAMP_MISSING,
    OratsFreshnessResult,
    check_orats_freshness,
    extract_payload_timestamp,
)

MAX_AGE_INTRADAY_SEC = 900.0
DEFAULT_MAX_SPREAD_PCT = 0.20

CODE_ORATS_STALE_OR_INVALID = "ORATS_CHAIN_STALE_OR_INVALID"
CODE_ORATS_UNAVAILABLE = "ORATS_CHAIN_UNAVAILABLE"
CODE_NO_QUALIFYING_CONTRACT = "NO_QUALIFYING_OPTION_CONTRACT"
CODE_CC_BELOW_COST_BASIS = "CC_STRIKE_BELOW_COST_BASIS"
CODE_XSP_SPREAD_UNAVAILABLE = "XSP_SPREAD_NO_QUALIFYING_LEGS"
CODE_XSP_CONDOR_UNAVAILABLE = "XSP_IRON_CONDOR_NO_QUALIFYING_LEGS"

check_live_orats_freshness = check_orats_freshness


def _num(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _parse_exp_date(val: Any) -> Optional[date]:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, str) and len(val.strip()) >= 10:
        try:
            return date.fromisoformat(val.strip()[:10])
        except ValueError:
            return None
    return None


def _mid_price(bid: Optional[float], ask: Optional[float]) -> Optional[float]:
    b = _num(bid)
    a = _num(ask)
    if b is None or a is None or b <= 0 or a <= 0 or a < b:
        return None
    return round((b + a) / 2.0, 2)


def _spread_pct(bid: float, ask: float) -> float:
    mid = (bid + ask) / 2.0
    if mid <= 0:
        return 1.0
    return (ask - bid) / mid


def validate_orats_payload_freshness(
    payload: Any,
    *,
    ticker: str,
    max_age_sec: float = MAX_AGE_INTRADAY_SEC,
    now_utc: Optional[datetime] = None,
    freshness_override: Optional[OratsFreshnessResult] = None,
) -> OratsFreshnessResult:
    """Fail-closed freshness check over an ORATS chain/strikes payload."""
    if freshness_override is not None:
        return freshness_override
    sym = ticker.strip().upper()
    res = OratsFreshnessResult(fresh=False, ticker=sym, max_age_sec=max_age_sec, token_present=True)
    rows = payload.get("data") if isinstance(payload, Mapping) else payload
    if not isinstance(rows, list) or not rows or not all(isinstance(r, Mapping) for r in rows):
        res.reason_codes.append(CODE_MALFORMED)
        res.reasons.append("ORATS payload has no valid data rows; fail-closed.")
        return res
    for r in rows:
        rt = r.get("ticker")
        if rt is not None and str(rt).strip().upper() != sym:
            res.reason_codes.append(CODE_TICKER_MISMATCH)
            res.reasons.append("ORATS row ticker does not match requested symbol; fail-closed.")
            return res
    ts = extract_payload_timestamp(payload)
    if ts is None:
        res.reason_codes.append(CODE_TIMESTAMP_MISSING)
        res.reasons.append("ORATS timestamp missing or invalid; fail-closed.")
        return res
    res.data_timestamp_utc = ts.isoformat()
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    age = (now - ts).total_seconds()
    res.age_seconds = round(age, 1)
    if age < 0.0:
        res.reason_codes.append(CODE_FUTURE)
        res.reasons.append("ORATS timestamp is in the future; fail-closed.")
        return res
    if age > max_age_sec:
        res.reason_codes.append(CODE_STALE)
        res.reasons.append(f"ORATS data age {age:.0f}s > {max_age_sec:.0f}s; fail-closed.")
        return res
    res.fresh = True
    return res


@dataclass
class SelectedOptionContract:
    """Selected contract or multi-leg spread/condor with real payoff math."""

    symbol: str
    strategy_id: str
    available: bool = False
    instrument: str = "option"  # "option" | "spread" | "iron_condor"
    option_type: Optional[str] = None  # "PUT" | "CALL" | "IRON_CONDOR"
    order_side: str = "Sell to open"
    expiration: Optional[str] = None
    dte: Optional[int] = None
    short_strike: Optional[float] = None
    long_strike: Optional[float] = None
    call_short_strike: Optional[float] = None
    call_long_strike: Optional[float] = None
    quantity: Optional[int] = None
    limit_price: Optional[float] = None
    collateral: Optional[float] = None
    max_loss: Optional[float] = None
    max_profit: Optional[float] = None
    width: Optional[float] = None
    short_delta: Optional[float] = None
    call_short_delta: Optional[float] = None
    data_fresh: bool = False
    data_timestamp_utc: Optional[str] = None
    paper_only: bool = True
    reason_codes: List[str] = field(default_factory=list)
    freshness: Optional[OratsFreshnessResult] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if self.freshness is not None:
            d["freshness"] = self.freshness.to_dict()
        return d


def _stale_contract(
    symbol: str,
    strategy_id: str,
    freshness: Optional[OratsFreshnessResult],
    extra_codes: Sequence[str],
    *,
    instrument: str = "option",
    paper_only: bool = True,
) -> SelectedOptionContract:
    codes = list(extra_codes)
    if freshness is not None:
        for c in freshness.reason_codes:
            if c not in codes:
                codes.append(c)
    return SelectedOptionContract(
        symbol=symbol.upper(),
        strategy_id=strategy_id,
        available=False,
        instrument=instrument,
        data_fresh=False,
        data_timestamp_utc=freshness.data_timestamp_utc if freshness else None,
        paper_only=paper_only,
        reason_codes=codes,
        freshness=freshness,
    )


def select_csp_contract(
    symbol: str,
    spot: float,
    *,
    orats_payload: Any = None,
    as_of_date: Optional[date] = None,
    vix: Optional[float] = None,
    regime: Optional[str] = None,
    max_collateral: Optional[float] = None,
    max_age_sec: float = MAX_AGE_INTRADAY_SEC,
    now_utc: Optional[datetime] = None,
    stage2_runner: Optional[Callable[..., CspStage2Result]] = None,
    paper_only: bool = True,
) -> SelectedOptionContract:
    """Select a Round-4-compliant CSP via run_csp_stage2_v2 after ORATS freshness guard."""
    sym = symbol.strip().upper()
    if orats_payload is None:
        try:
            orats_payload = get_orats_live_strikes(sym)
        except OratsUnavailableError:
            return _stale_contract(sym, "wheel_csp", None, [CODE_ORATS_UNAVAILABLE], paper_only=paper_only)

    fresh = validate_orats_payload_freshness(orats_payload, ticker=sym, max_age_sec=max_age_sec, now_utc=now_utc)
    if not fresh.fresh:
        return _stale_contract(sym, "wheel_csp", fresh, [CODE_ORATS_STALE_OR_INVALID], paper_only=paper_only)

    win = get_round4_entry_window("wheel_csp", vix=vix, regime=regime)
    assert win is not None
    runner = stage2_runner or run_csp_stage2_v2
    res = runner(
        sym,
        spot,
        dte_min=win.dte_min,
        dte_max=win.dte_max,
        delta_lo=win.delta_lo,
        delta_hi=win.delta_hi,
    )
    trade = res.selected_trade if (res and res.success and res.selected_trade) else None
    if not trade:
        return SelectedOptionContract(
            symbol=sym,
            strategy_id="wheel_csp",
            available=False,
            instrument="option",
            option_type="PUT",
            data_fresh=True,
            data_timestamp_utc=fresh.data_timestamp_utc,
            paper_only=paper_only,
            reason_codes=[CODE_NO_QUALIFYING_CONTRACT],
            freshness=fresh,
        )

    strike = _num(trade.get("strike"))
    limit_px = _mid_price(trade.get("bid"), trade.get("ask")) or _num(trade.get("credit_estimate"))
    exp_str = str(trade.get("exp") or "")[:10] or None
    exp_d = _parse_exp_date(exp_str)
    ref_d = as_of_date or (now_utc.date() if now_utc else date.today())
    dte = (exp_d - ref_d).days if exp_d else None
    if strike is None or strike <= 0 or limit_px is None or limit_px <= 0:
        return _stale_contract(sym, "wheel_csp", fresh, [CODE_NO_QUALIFYING_CONTRACT], paper_only=paper_only)

    per_contract_collateral = round(strike * 100.0, 2)
    qty = 1
    if max_collateral is not None and _num(max_collateral) is not None:
        qty = max(0, int(float(max_collateral) // per_contract_collateral))
    if qty <= 0:
        return SelectedOptionContract(
            symbol=sym,
            strategy_id="wheel_csp",
            available=False,
            instrument="option",
            option_type="PUT",
            data_fresh=True,
            data_timestamp_utc=fresh.data_timestamp_utc,
            paper_only=paper_only,
            reason_codes=["INSUFFICIENT_COLLATERAL_FOR_1_CONTRACT"],
            freshness=fresh,
        )

    collateral = round(per_contract_collateral * qty, 2)
    max_profit = round(limit_px * 100.0 * qty, 2)
    max_loss = round(max(0.0, (strike - limit_px) * 100.0 * qty), 2)
    return SelectedOptionContract(
        symbol=sym,
        strategy_id="wheel_csp",
        available=True,
        instrument="option",
        option_type="PUT",
        order_side="Sell to open",
        expiration=exp_str,
        dte=dte,
        short_strike=round(strike, 2),
        quantity=qty,
        limit_price=round(limit_px, 2),
        collateral=collateral,
        max_loss=max_loss,
        max_profit=max_profit,
        short_delta=_num(trade.get("abs_delta")),
        data_fresh=True,
        data_timestamp_utc=fresh.data_timestamp_utc,
        paper_only=paper_only,
        freshness=fresh,
    )


def select_cc_contract(
    symbol: str,
    spot: float,
    *,
    held_shares: int = 100,
    cost_basis: Optional[float] = None,
    is_repair: bool = False,
    orats_payload: Any = None,
    as_of_date: Optional[date] = None,
    vix: Optional[float] = None,
    regime: Optional[str] = None,
    max_age_sec: float = MAX_AGE_INTRADAY_SEC,
    now_utc: Optional[datetime] = None,
    stage2_runner: Optional[Callable[..., CcStage2Result]] = None,
    paper_only: bool = True,
) -> SelectedOptionContract:
    """Select a Round-4-compliant CC via run_cc_stage2_v2 after ORATS freshness guard."""
    sym = symbol.strip().upper()
    qty = max(0, int(held_shares) // 100)
    if qty <= 0:
        return SelectedOptionContract(
            symbol=sym,
            strategy_id="cc_overlay",
            available=False,
            instrument="option",
            option_type="CALL",
            paper_only=paper_only,
            reason_codes=["CC_REQUIRES_100_SHARES"],
        )

    if orats_payload is None:
        try:
            orats_payload = get_orats_live_strikes(sym)
        except OratsUnavailableError:
            return _stale_contract(sym, "cc_overlay", None, [CODE_ORATS_UNAVAILABLE], paper_only=paper_only)

    fresh = validate_orats_payload_freshness(orats_payload, ticker=sym, max_age_sec=max_age_sec, now_utc=now_utc)
    if not fresh.fresh:
        return _stale_contract(sym, "cc_overlay", fresh, [CODE_ORATS_STALE_OR_INVALID], paper_only=paper_only)

    win = get_round4_entry_window("cc_overlay", vix=vix, regime=regime, is_repair=is_repair)
    assert win is not None
    runner = stage2_runner or run_cc_stage2_v2
    res = runner(
        sym,
        spot,
        dte_min=win.dte_min,
        dte_max=win.dte_max,
        delta_lo=win.delta_lo,
        delta_hi=win.delta_hi,
    )
    trade = res.selected_trade if (res and res.success and res.selected_trade) else None
    if not trade:
        return SelectedOptionContract(
            symbol=sym,
            strategy_id="cc_overlay",
            available=False,
            instrument="option",
            option_type="CALL",
            data_fresh=True,
            data_timestamp_utc=fresh.data_timestamp_utc,
            paper_only=paper_only,
            reason_codes=[CODE_NO_QUALIFYING_CONTRACT],
            freshness=fresh,
        )

    strike = _num(trade.get("strike"))
    basis = _num(cost_basis)
    if strike is None or strike <= 0:
        return _stale_contract(sym, "cc_overlay", fresh, [CODE_NO_QUALIFYING_CONTRACT], paper_only=paper_only)
    if basis is not None and strike < basis:
        return SelectedOptionContract(
            symbol=sym,
            strategy_id="cc_overlay",
            available=False,
            instrument="option",
            option_type="CALL",
            data_fresh=True,
            data_timestamp_utc=fresh.data_timestamp_utc,
            paper_only=paper_only,
            reason_codes=[CODE_CC_BELOW_COST_BASIS],
            freshness=fresh,
        )

    limit_px = _mid_price(trade.get("bid"), trade.get("ask")) or _num(trade.get("credit_estimate"))
    if limit_px is None or limit_px <= 0:
        return _stale_contract(sym, "cc_overlay", fresh, [CODE_NO_QUALIFYING_CONTRACT], paper_only=paper_only)
    exp_str = str(trade.get("exp") or "")[:10] or None
    exp_d = _parse_exp_date(exp_str)
    ref_d = as_of_date or (now_utc.date() if now_utc else date.today())
    dte = (exp_d - ref_d).days if exp_d else None
    max_profit = round(limit_px * 100.0 * qty, 2)
    return SelectedOptionContract(
        symbol=sym,
        strategy_id="cc_overlay",
        available=True,
        instrument="option",
        option_type="CALL",
        order_side="Sell to open",
        expiration=exp_str,
        dte=dte,
        short_strike=round(strike, 2),
        quantity=qty,
        limit_price=round(limit_px, 2),
        collateral=0.0,
        max_loss=0.0,
        max_profit=max_profit,
        short_delta=_num(trade.get("abs_delta")),
        data_fresh=True,
        data_timestamp_utc=fresh.data_timestamp_utc,
        paper_only=paper_only,
        freshness=fresh,
    )


def _extract_chain_rows(payload: Any) -> List[Dict[str, Any]]:
    rows = payload.get("data") if isinstance(payload, Mapping) else payload
    if not isinstance(rows, list):
        return []
    return [dict(r) for r in rows if isinstance(r, Mapping)]


def _row_put_delta(row: Mapping[str, Any]) -> Optional[float]:
    pd = _num(row.get("putDelta"))
    if pd is not None:
        return abs(pd)
    cd = _num(row.get("delta"))
    if cd is not None and 0.0 <= cd <= 1.0:
        return round(abs(1.0 - cd), 4)
    return None


def _row_call_delta(row: Mapping[str, Any]) -> Optional[float]:
    cd = _num(row.get("callDelta"))
    if cd is not None:
        return abs(cd)
    d = _num(row.get("delta"))
    if d is not None and 0.0 <= d <= 1.0:
        return round(abs(d), 4)
    return None


def _select_expiry_candidates(
    rows: List[Dict[str, Any]],
    ref_date: date,
    dte_min: int,
    dte_max: int,
    pref_min: int,
    pref_max: int,
) -> Dict[str, Tuple[int, List[Dict[str, Any]]]]:
    by_exp: Dict[str, Tuple[int, List[Dict[str, Any]]]] = {}
    for r in rows:
        exp_d = _parse_exp_date(r.get("expirDate") or r.get("exp"))
        if exp_d is None:
            continue
        dte = (exp_d - ref_date).days
        if dte_min <= dte <= dte_max:
            key = exp_d.isoformat()
            if key not in by_exp:
                by_exp[key] = (dte, [])
            by_exp[key][1].append(r)
    preferred = {k: v for k, v in by_exp.items() if pref_min <= v[0] <= pref_max}
    return preferred or by_exp


def select_xsp_bpcs(
    orats_payload: Any = None,
    *,
    as_of_date: Optional[date] = None,
    width: float = ROUND4_XSP_SPREAD_WIDTH,
    min_credit_pct: float = ROUND4_XSP_MIN_CREDIT_PCT_OF_WIDTH,
    max_spread_pct: float = DEFAULT_MAX_SPREAD_PCT,
    max_collateral: Optional[float] = None,
    max_age_sec: float = MAX_AGE_INTRADAY_SEC,
    now_utc: Optional[datetime] = None,
    xsp_permissions_verified: bool = False,
) -> SelectedOptionContract:
    """Select an XSP Bull Put Credit Spread (35-45 DTE, 0.15-0.20 delta, $5 wide, credit >= 25% width)."""
    paper_only = not bool(xsp_permissions_verified)
    if orats_payload is None:
        try:
            orats_payload = get_orats_live_strikes("XSP")
        except OratsUnavailableError:
            return _stale_contract("XSP", "xsp_bpcs", None, [CODE_ORATS_UNAVAILABLE], instrument="spread", paper_only=paper_only)

    fresh = validate_orats_payload_freshness(orats_payload, ticker="XSP", max_age_sec=max_age_sec, now_utc=now_utc)
    if not fresh.fresh:
        return _stale_contract("XSP", "xsp_bpcs", fresh, [CODE_ORATS_STALE_OR_INVALID], instrument="spread", paper_only=paper_only)

    win = get_round4_entry_window("xsp_bpcs")
    assert win is not None
    ref_d = as_of_date or (now_utc.date() if now_utc else date.today())
    rows = _extract_chain_rows(orats_payload)
    by_exp = _select_expiry_candidates(
        rows, ref_d, win.dte_min, win.dte_max, win.preferred_dte_min, win.preferred_dte_max
    )

    best: Optional[Tuple[float, Dict[str, Any]]] = None
    for exp_str, (dte, exp_rows) in sorted(by_exp.items()):
        by_strike: Dict[float, Dict[str, Any]] = {}
        for r in exp_rows:
            s = _num(r.get("strike"))
            if s is not None:
                by_strike[round(s, 2)] = r
        for s_strike, s_row in by_strike.items():
            s_delta = _row_put_delta(s_row)
            if s_delta is None or not (win.delta_lo <= s_delta <= win.delta_hi):
                continue
            l_strike = round(s_strike - width, 2)
            l_row = by_strike.get(l_strike)
            if l_row is None:
                continue
            s_bid, s_ask = _num(s_row.get("putBidPrice")), _num(s_row.get("putAskPrice"))
            l_bid, l_ask = _num(l_row.get("putBidPrice")), _num(l_row.get("putAskPrice"))
            s_mid, l_mid = _mid_price(s_bid, s_ask), _mid_price(l_bid, l_ask)
            if s_mid is None or l_mid is None or s_bid is None or s_ask is None or l_bid is None or l_ask is None:
                continue
            if _spread_pct(s_bid, s_ask) > max_spread_pct or _spread_pct(l_bid, l_ask) > max_spread_pct:
                continue
            net_credit = round(s_mid - l_mid, 2)
            if net_credit <= 0 or (net_credit / width) < min_credit_pct:
                continue
            score = net_credit - abs(s_delta - 0.175)
            cand = {
                "exp": exp_str,
                "dte": dte,
                "short_strike": s_strike,
                "long_strike": l_strike,
                "net_credit": net_credit,
                "short_delta": round(s_delta, 4),
            }
            if best is None or score > best[0]:
                best = (score, cand)

    if best is None:
        return SelectedOptionContract(
            symbol="XSP",
            strategy_id="xsp_bpcs",
            available=False,
            instrument="spread",
            option_type="PUT",
            data_fresh=True,
            data_timestamp_utc=fresh.data_timestamp_utc,
            paper_only=paper_only,
            reason_codes=[CODE_XSP_SPREAD_UNAVAILABLE],
            freshness=fresh,
        )

    c = best[1]
    per_contract_max_loss = round((width - c["net_credit"]) * 100.0, 2)
    qty = 1
    if max_collateral is not None and _num(max_collateral) is not None and per_contract_max_loss > 0:
        qty = max(0, int(float(max_collateral) // per_contract_max_loss))
    if qty <= 0:
        return _stale_contract("XSP", "xsp_bpcs", fresh, ["INSUFFICIENT_COLLATERAL_FOR_1_CONTRACT"], instrument="spread", paper_only=paper_only)

    max_loss = round(per_contract_max_loss * qty, 2)
    max_profit = round(c["net_credit"] * 100.0 * qty, 2)
    return SelectedOptionContract(
        symbol="XSP",
        strategy_id="xsp_bpcs",
        available=True,
        instrument="spread",
        option_type="PUT",
        order_side="Sell to open",
        expiration=c["exp"],
        dte=c["dte"],
        short_strike=c["short_strike"],
        long_strike=c["long_strike"],
        quantity=qty,
        limit_price=c["net_credit"],
        collateral=max_loss,
        max_loss=max_loss,
        max_profit=max_profit,
        width=round(width, 2),
        short_delta=c["short_delta"],
        data_fresh=True,
        data_timestamp_utc=fresh.data_timestamp_utc,
        paper_only=paper_only,
        freshness=fresh,
    )


def select_xsp_iron_condor(
    orats_payload: Any = None,
    *,
    as_of_date: Optional[date] = None,
    width: float = ROUND4_XSP_SPREAD_WIDTH,
    max_spread_pct: float = DEFAULT_MAX_SPREAD_PCT,
    max_collateral: Optional[float] = None,
    max_age_sec: float = MAX_AGE_INTRADAY_SEC,
    now_utc: Optional[datetime] = None,
    xsp_permissions_verified: bool = False,
) -> SelectedOptionContract:
    """Select an XSP Iron Condor (35-45 DTE, 0.12-0.16 delta each side, $5 wings)."""
    paper_only = not bool(xsp_permissions_verified)
    if orats_payload is None:
        try:
            orats_payload = get_orats_live_strikes("XSP")
        except OratsUnavailableError:
            return _stale_contract("XSP", "xsp_iron_condor", None, [CODE_ORATS_UNAVAILABLE], instrument="iron_condor", paper_only=paper_only)

    fresh = validate_orats_payload_freshness(orats_payload, ticker="XSP", max_age_sec=max_age_sec, now_utc=now_utc)
    if not fresh.fresh:
        return _stale_contract("XSP", "xsp_iron_condor", fresh, [CODE_ORATS_STALE_OR_INVALID], instrument="iron_condor", paper_only=paper_only)

    win = get_round4_entry_window("xsp_iron_condor")
    assert win is not None
    ref_d = as_of_date or (now_utc.date() if now_utc else date.today())
    rows = _extract_chain_rows(orats_payload)
    by_exp = _select_expiry_candidates(
        rows, ref_d, win.dte_min, win.dte_max, win.preferred_dte_min, win.preferred_dte_max
    )

    best: Optional[Tuple[float, Dict[str, Any]]] = None
    for exp_str, (dte, exp_rows) in sorted(by_exp.items()):
        by_strike: Dict[float, Dict[str, Any]] = {}
        for r in exp_rows:
            s = _num(r.get("strike"))
            if s is not None:
                by_strike[round(s, 2)] = r

        best_put: Optional[Tuple[float, Dict[str, Any]]] = None
        best_call: Optional[Tuple[float, Dict[str, Any]]] = None
        for s_strike, s_row in by_strike.items():
            p_delta = _row_put_delta(s_row)
            if p_delta is not None and win.delta_lo <= p_delta <= win.delta_hi:
                lp_strike = round(s_strike - width, 2)
                lp_row = by_strike.get(lp_strike)
                if lp_row is not None:
                    sb, sa = _num(s_row.get("putBidPrice")), _num(s_row.get("putAskPrice"))
                    lb, la = _num(lp_row.get("putBidPrice")), _num(lp_row.get("putAskPrice"))
                    sm, lm = _mid_price(sb, sa), _mid_price(lb, la)
                    if (
                        sm is not None and lm is not None
                        and sb is not None and sa is not None and lb is not None and la is not None
                        and _spread_pct(sb, sa) <= max_spread_pct and _spread_pct(lb, la) <= max_spread_pct
                        and (sm - lm) > 0
                    ):
                        p_credit = round(sm - lm, 2)
                        p_score = p_credit - abs(p_delta - 0.15)
                        if best_put is None or p_score > best_put[0]:
                            best_put = (p_score, {"short": s_strike, "long": lp_strike, "credit": p_credit, "delta": round(p_delta, 4)})
            c_delta = _row_call_delta(s_row)
            if c_delta is not None and win.delta_lo <= c_delta <= win.delta_hi:
                lc_strike = round(s_strike + width, 2)
                lc_row = by_strike.get(lc_strike)
                if lc_row is not None:
                    sb, sa = _num(s_row.get("callBidPrice")), _num(s_row.get("callAskPrice"))
                    lb, la = _num(lc_row.get("callBidPrice")), _num(lc_row.get("callAskPrice"))
                    sm, lm = _mid_price(sb, sa), _mid_price(lb, la)
                    if (
                        sm is not None and lm is not None
                        and sb is not None and sa is not None and lb is not None and la is not None
                        and _spread_pct(sb, sa) <= max_spread_pct and _spread_pct(lb, la) <= max_spread_pct
                        and (sm - lm) > 0
                    ):
                        c_credit = round(sm - lm, 2)
                        c_score = c_credit - abs(c_delta - 0.15)
                        if best_call is None or c_score > best_call[0]:
                            best_call = (c_score, {"short": s_strike, "long": lc_strike, "credit": c_credit, "delta": round(c_delta, 4)})

        if best_put and best_call and best_put[1]["short"] < best_call[1]["short"]:
            total_credit = round(best_put[1]["credit"] + best_call[1]["credit"], 2)
            if total_credit < width:
                cand = {
                    "exp": exp_str,
                    "dte": dte,
                    "put_short": best_put[1]["short"],
                    "put_long": best_put[1]["long"],
                    "call_short": best_call[1]["short"],
                    "call_long": best_call[1]["long"],
                    "net_credit": total_credit,
                    "put_delta": best_put[1]["delta"],
                    "call_delta": best_call[1]["delta"],
                }
                if best is None or total_credit > best[0]:
                    best = (total_credit, cand)

    if best is None:
        return SelectedOptionContract(
            symbol="XSP",
            strategy_id="xsp_iron_condor",
            available=False,
            instrument="iron_condor",
            option_type="IRON_CONDOR",
            data_fresh=True,
            data_timestamp_utc=fresh.data_timestamp_utc,
            paper_only=paper_only,
            reason_codes=[CODE_XSP_CONDOR_UNAVAILABLE],
            freshness=fresh,
        )

    c = best[1]
    per_contract_max_loss = round((width - c["net_credit"]) * 100.0, 2)
    qty = 1
    if max_collateral is not None and _num(max_collateral) is not None and per_contract_max_loss > 0:
        qty = max(0, int(float(max_collateral) // per_contract_max_loss))
    if qty <= 0:
        return _stale_contract("XSP", "xsp_iron_condor", fresh, ["INSUFFICIENT_COLLATERAL_FOR_1_CONTRACT"], instrument="iron_condor", paper_only=paper_only)

    max_loss = round(per_contract_max_loss * qty, 2)
    max_profit = round(c["net_credit"] * 100.0 * qty, 2)
    return SelectedOptionContract(
        symbol="XSP",
        strategy_id="xsp_iron_condor",
        available=True,
        instrument="iron_condor",
        option_type="IRON_CONDOR",
        order_side="Sell to open",
        expiration=c["exp"],
        dte=c["dte"],
        short_strike=c["put_short"],
        long_strike=c["put_long"],
        call_short_strike=c["call_short"],
        call_long_strike=c["call_long"],
        quantity=qty,
        limit_price=c["net_credit"],
        collateral=max_loss,
        max_loss=max_loss,
        max_profit=max_profit,
        width=round(width, 2),
        short_delta=c["put_delta"],
        call_short_delta=c["call_delta"],
        data_fresh=True,
        data_timestamp_utc=fresh.data_timestamp_utc,
        paper_only=paper_only,
        freshness=fresh,
    )


def select_contract_for_strategy(
    strategy_id: str,
    symbol: str,
    spot: Optional[float] = None,
    **kwargs: Any,
) -> SelectedOptionContract:
    """Dispatch contract selection for any Track 05 strategy."""
    sid = normalize_round4_strategy(strategy_id)
    if sid == "wheel_csp":
        if spot is None or _num(spot) is None or float(spot) <= 0:
            return _stale_contract(symbol, "wheel_csp", None, ["SPOT_MISSING"])
        return select_csp_contract(symbol, float(spot), **kwargs)
    if sid == "cc_overlay":
        if spot is None or _num(spot) is None or float(spot) <= 0:
            return _stale_contract(symbol, "cc_overlay", None, ["SPOT_MISSING"])
        return select_cc_contract(symbol, float(spot), **kwargs)
    if sid == "xsp_bpcs":
        return select_xsp_bpcs(**kwargs)
    if sid == "xsp_iron_condor":
        return select_xsp_iron_condor(**kwargs)
    return _stale_contract(symbol, str(strategy_id or ""), None, ["STRATEGY_UNKNOWN"])
