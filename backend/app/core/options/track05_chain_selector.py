# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR G: Live ORATS chain selector + freshness guard + XSP multi-leg spread/condor selector.

Hardened fail-closed invariants (NOR-5 fixes):
- P1-2: CSP & CC select directly from the exact freshness-verified ORATS payload
  (never an unchecked second HTTP fetch).
- P1-3: Crossed, zero, negative, NaN, or missing bid/ask quotes are rejected (no
  credit_estimate fallback). Missing/past/out-of-window expiries and out-of-band
  deltas are strictly rejected.
- P1-4: XSP BPCS & Iron Condor reject net_credit >= width and non-positive max_loss.
- P1-5: CC selector defaults held_shares=None (fails closed), deducts existing short
  calls for uncovered-share coverage, and requires verified positive cost_basis.
- P2-10: NaN / non-positive max_collateral fails closed.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from app.core.decision_engine.round4_rules import (
    CODE_DELTA_OUT_OF_BAND,
    CODE_DTE_OUT_OF_WINDOW,
    ROUND4_XSP_MIN_CREDIT_PCT_OF_WIDTH,
    ROUND4_XSP_SPREAD_WIDTH,
    get_round4_entry_window,
    normalize_round4_strategy,
)
from app.core.options.v2.cc_chain_v2 import Stage2V2Result as CcStage2Result
from app.core.options.v2.csp_chain_v2 import Stage2V2Result as CspStage2Result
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
CODE_QUOTE_INVALID = "ORATS_QUOTE_INVALID"
CODE_RUNNER_TRADE_NOT_IN_PAYLOAD = "ORATS_RUNNER_TRADE_NOT_IN_VERIFIED_PAYLOAD"
CODE_CC_BELOW_COST_BASIS = "CC_STRIKE_BELOW_COST_BASIS"
CODE_CC_BASIS_UNKNOWN = "CC_COST_BASIS_UNKNOWN"
CODE_CC_SHARES_REQUIRED = "CC_REQUIRES_100_SHARES"
CODE_CC_UNCOVERED_INSUFFICIENT = "CC_INSUFFICIENT_UNCOVERED_SHARES"
CODE_XSP_SPREAD_UNAVAILABLE = "XSP_SPREAD_NO_QUALIFYING_LEGS"
CODE_XSP_CONDOR_UNAVAILABLE = "XSP_IRON_CONDOR_NO_QUALIFYING_LEGS"
CODE_COLLATERAL_INVALID = "INSUFFICIENT_COLLATERAL_FOR_1_CONTRACT"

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


def _mid_price(bid: Any, ask: Any) -> Optional[float]:
    """Return finite mid only when bid > 0, ask > 0, and ask >= bid (never crossed)."""
    b = _num(bid)
    a = _num(ask)
    if b is None or a is None or b <= 0.0 or a <= 0.0 or a < b:
        return None
    return round((b + a) / 2.0, 2)


def _spread_pct(bid: float, ask: float) -> float:
    if bid <= 0.0 or ask < bid:
        return 999.0
    mid = (bid + ask) / 2.0
    if mid <= 0.0:
        return 999.0
    return (ask - bid) / mid


def _compute_qty(per_contract_risk: float, max_collateral: Any) -> Optional[int]:
    """Return contract qty; None if max_collateral is invalid (NaN/neg/zero) or insufficient."""
    if per_contract_risk <= 0.0:
        return None
    if max_collateral is None:
        return 1
    mc = _num(max_collateral)
    if mc is None or mc <= 0.0:
        return None
    qty = int(mc // per_contract_risk)
    return qty if qty >= 1 else None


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
    sym = str(ticker or "").strip().upper()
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


def _fail_contract(
    symbol: str,
    strategy_id: str,
    freshness: Optional[OratsFreshnessResult],
    extra_codes: Sequence[str],
    *,
    instrument: str = "option",
    option_type: Optional[str] = None,
    data_fresh: bool = False,
    paper_only: bool = True,
) -> SelectedOptionContract:
    codes = list(extra_codes)
    if freshness is not None:
        for c in freshness.reason_codes:
            if c not in codes:
                codes.append(c)
    return SelectedOptionContract(
        symbol=str(symbol or "").upper(),
        strategy_id=strategy_id,
        available=False,
        instrument=instrument,
        option_type=option_type,
        data_fresh=data_fresh,
        data_timestamp_utc=freshness.data_timestamp_utc if freshness else None,
        paper_only=paper_only,
        reason_codes=codes,
        freshness=freshness,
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


def _runner_trade_in_verified_payload(trade: Mapping[str, Any], payload: Any, *, symbol: str) -> bool:
    """N3: an injected stage2_runner trade must reference a strike listed in the verified payload.

    Only identity (symbol + strike) is bound here; quote / expiry / delta validity of the
    runner trade is still enforced afterwards by the single-leg trade validation.
    """
    t_strike = _num(trade.get("strike"))
    if t_strike is None or t_strike <= 0.0:
        return False
    t_sym = str(trade.get("symbol") or trade.get("ticker") or "").strip().upper()
    if t_sym and t_sym != symbol:
        return False
    for r in _extract_chain_rows(payload):
        r_sym = str(r.get("ticker") or r.get("symbol") or "").strip().upper()
        if r_sym and r_sym != symbol:
            continue
        r_strike = _num(r.get("strike"))
        if r_strike is not None and abs(r_strike - t_strike) <= 1e-6:
            return True
    return False


def _select_single_leg_from_payload(
    payload: Any,
    *,
    option_type: str,
    spot: float,
    ref_date: date,
    dte_min: int,
    dte_max: int,
    delta_lo: float,
    delta_hi: float,
    max_spread_pct: float = DEFAULT_MAX_SPREAD_PCT,
    min_strike: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Select best OTM put/call directly from the freshness-verified ORATS payload (P1-2)."""
    rows = _extract_chain_rows(payload)
    best: Optional[Tuple[float, Dict[str, Any]]] = None
    for r in rows:
        exp_d = _parse_exp_date(r.get("expirDate") or r.get("exp"))
        if exp_d is None:
            continue
        dte = (exp_d - ref_date).days
        if not (dte_min <= dte <= dte_max):
            continue
        strike = _num(r.get("strike"))
        if strike is None or strike <= 0.0:
            continue
        if option_type == "PUT":
            if strike >= spot:
                continue
            d_abs = _row_put_delta(r)
            bid = _num(r.get("putBidPrice") if "putBidPrice" in r else r.get("bid"))
            ask = _num(r.get("putAskPrice") if "putAskPrice" in r else r.get("ask"))
        else:
            if strike <= spot:
                continue
            if min_strike is not None and strike < min_strike:
                continue
            d_abs = _row_call_delta(r)
            bid = _num(r.get("callBidPrice") if "callBidPrice" in r else r.get("bid"))
            ask = _num(r.get("callAskPrice") if "callAskPrice" in r else r.get("ask"))
        if d_abs is None or not (delta_lo <= d_abs <= delta_hi):
            continue
        mid = _mid_price(bid, ask)
        if mid is None or bid is None or ask is None:
            continue
        if _spread_pct(bid, ask) > max_spread_pct:
            continue
        score = mid - abs(d_abs - (delta_lo + delta_hi) / 2.0)
        cand = {
            "exp": exp_d.isoformat(),
            "strike": round(strike, 2),
            "abs_delta": round(d_abs, 4),
            "bid": bid,
            "ask": ask,
        }
        if best is None or score > best[0]:
            best = (score, cand)
    return best[1] if best is not None else None


def _validate_single_leg_trade(
    trade: Mapping[str, Any],
    *,
    ref_date: date,
    dte_min: int,
    dte_max: int,
    delta_lo: float,
    delta_hi: float,
    max_spread_pct: float = DEFAULT_MAX_SPREAD_PCT,
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Strictly validate strike, bid/ask (no crossed/zero/NaN, no fallback), expiry/DTE, and delta (P1-3)."""
    errors: List[str] = []
    strike = _num(trade.get("strike"))
    if strike is None or strike <= 0.0:
        errors.append(CODE_QUOTE_INVALID)
    bid = _num(trade.get("bid"))
    ask = _num(trade.get("ask"))
    mid = _mid_price(bid, ask)
    if mid is None or bid is None or ask is None or _spread_pct(bid, ask) > max_spread_pct:
        if CODE_QUOTE_INVALID not in errors:
            errors.append(CODE_QUOTE_INVALID)
    exp_d = _parse_exp_date(trade.get("exp"))
    dte: Optional[int] = None
    if exp_d is None:
        errors.append(CODE_DTE_OUT_OF_WINDOW)
    else:
        dte = (exp_d - ref_date).days
        if dte <= 0 or not (dte_min <= dte <= dte_max):
            errors.append(CODE_DTE_OUT_OF_WINDOW)
    d_abs = _num(trade.get("abs_delta"))
    if d_abs is None or not (delta_lo <= abs(d_abs) <= delta_hi):
        errors.append(CODE_DELTA_OUT_OF_BAND)
    if errors:
        return None, errors
    assert strike is not None and mid is not None and exp_d is not None and dte is not None and d_abs is not None
    return {
        "strike": round(strike, 2),
        "limit_price": mid,
        "expiration": exp_d.isoformat(),
        "dte": dte,
        "short_delta": round(abs(d_abs), 4),
    }, []


def select_csp_contract(
    symbol: str,
    spot: float,
    *,
    orats_payload: Any = None,
    as_of_date: Optional[date] = None,
    vix: Optional[float] = None,
    regime: Optional[str] = None,
    max_collateral: Optional[float] = None,
    max_spread_pct: float = DEFAULT_MAX_SPREAD_PCT,
    max_age_sec: float = MAX_AGE_INTRADAY_SEC,
    now_utc: Optional[datetime] = None,
    stage2_runner: Optional[Callable[..., CspStage2Result]] = None,
    paper_only: bool = True,
) -> SelectedOptionContract:
    """Select a Round-4-compliant CSP from the exact freshness-verified ORATS payload."""
    sym = str(symbol or "").strip().upper()
    spot_num = _num(spot)
    if not sym or spot_num is None or spot_num <= 0.0:
        return _fail_contract(sym, "wheel_csp", None, ["SPOT_MISSING"], option_type="PUT", paper_only=paper_only)

    if orats_payload is None:
        try:
            orats_payload = get_orats_live_strikes(sym)
        except OratsUnavailableError:
            return _fail_contract(sym, "wheel_csp", None, [CODE_ORATS_UNAVAILABLE], option_type="PUT", paper_only=paper_only)

    fresh = validate_orats_payload_freshness(orats_payload, ticker=sym, max_age_sec=max_age_sec, now_utc=now_utc)
    if not fresh.fresh:
        return _fail_contract(sym, "wheel_csp", fresh, [CODE_ORATS_STALE_OR_INVALID], option_type="PUT", paper_only=paper_only)

    win = get_round4_entry_window("wheel_csp", vix=vix, regime=regime)
    assert win is not None
    ref_d = as_of_date or (now_utc.date() if now_utc else date.today())

    trade: Optional[Mapping[str, Any]] = None
    if stage2_runner is not None:
        res = stage2_runner(
            sym,
            spot_num,
            dte_min=win.dte_min,
            dte_max=win.dte_max,
            delta_lo=win.delta_lo,
            delta_hi=win.delta_hi,
        )
        trade = res.selected_trade if (res and res.success and isinstance(res.selected_trade, Mapping)) else None
        if trade is not None and not _runner_trade_in_verified_payload(trade, orats_payload, symbol=sym):
            return _fail_contract(
                sym, "wheel_csp", fresh, [CODE_RUNNER_TRADE_NOT_IN_PAYLOAD],
                option_type="PUT", data_fresh=True, paper_only=paper_only,
            )
    else:
        # P1-2: select directly from the exact freshness-verified payload (no unchecked second fetch)
        trade = _select_single_leg_from_payload(
            orats_payload,
            option_type="PUT",
            spot=spot_num,
            ref_date=ref_d,
            dte_min=win.dte_min,
            dte_max=win.dte_max,
            delta_lo=win.delta_lo,
            delta_hi=win.delta_hi,
            max_spread_pct=max_spread_pct,
        )

    if not trade:
        return _fail_contract(
            sym, "wheel_csp", fresh, [CODE_NO_QUALIFYING_CONTRACT],
            option_type="PUT", data_fresh=True, paper_only=paper_only,
        )

    validated, val_errors = _validate_single_leg_trade(
        trade,
        ref_date=ref_d,
        dte_min=win.dte_min,
        dte_max=win.dte_max,
        delta_lo=win.delta_lo,
        delta_hi=win.delta_hi,
        max_spread_pct=max_spread_pct,
    )
    if validated is None:
        return _fail_contract(
            sym, "wheel_csp", fresh, val_errors,
            option_type="PUT", data_fresh=True, paper_only=paper_only,
        )

    strike = validated["strike"]
    limit_px = validated["limit_price"]
    per_contract_collateral = round(strike * 100.0, 2)
    qty = _compute_qty(per_contract_collateral, max_collateral)
    if qty is None:
        return _fail_contract(
            sym, "wheel_csp", fresh, [CODE_COLLATERAL_INVALID],
            option_type="PUT", data_fresh=True, paper_only=paper_only,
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
        expiration=validated["expiration"],
        dte=validated["dte"],
        short_strike=strike,
        quantity=qty,
        limit_price=limit_px,
        collateral=collateral,
        max_loss=max_loss,
        max_profit=max_profit,
        short_delta=validated["short_delta"],
        data_fresh=True,
        data_timestamp_utc=fresh.data_timestamp_utc,
        paper_only=paper_only,
        freshness=fresh,
    )


def select_cc_contract(
    symbol: str,
    spot: float,
    *,
    held_shares: Optional[int] = None,
    existing_short_call_contracts: Optional[int] = None,
    cost_basis: Optional[float] = None,
    is_repair: bool = False,
    orats_payload: Any = None,
    as_of_date: Optional[date] = None,
    vix: Optional[float] = None,
    regime: Optional[str] = None,
    max_spread_pct: float = DEFAULT_MAX_SPREAD_PCT,
    max_age_sec: float = MAX_AGE_INTRADAY_SEC,
    now_utc: Optional[datetime] = None,
    stage2_runner: Optional[Callable[..., CcStage2Result]] = None,
    paper_only: bool = True,
) -> SelectedOptionContract:
    """Select a Round-4-compliant CC from the exact freshness-verified ORATS payload.

    P1-5: Fails closed when held_shares is None/invalid/<100, when uncovered shares
    (held_shares - existing_short_call_contracts*100) < 100, or when cost_basis is unknown.
    """
    sym = str(symbol or "").strip().upper()
    spot_num = _num(spot)
    if not sym or spot_num is None or spot_num <= 0.0:
        return _fail_contract(sym, "cc_overlay", None, ["SPOT_MISSING"], option_type="CALL", paper_only=paper_only)

    hs = _num(held_shares)
    esc = _num(existing_short_call_contracts)
    if hs is None or hs < 100 or hs != int(hs):
        return _fail_contract(sym, "cc_overlay", None, [CODE_CC_SHARES_REQUIRED], option_type="CALL", paper_only=paper_only)
    if esc is None or esc < 0 or esc != int(esc):
        return _fail_contract(sym, "cc_overlay", None, [CODE_CC_UNCOVERED_INSUFFICIENT], option_type="CALL", paper_only=paper_only)
    uncovered_shares = int(hs) - int(esc) * 100
    qty = uncovered_shares // 100
    if qty <= 0:
        return _fail_contract(sym, "cc_overlay", None, [CODE_CC_UNCOVERED_INSUFFICIENT], option_type="CALL", paper_only=paper_only)

    basis = _num(cost_basis)
    if basis is None or basis <= 0.0:
        return _fail_contract(sym, "cc_overlay", None, [CODE_CC_BASIS_UNKNOWN], option_type="CALL", paper_only=paper_only)

    if orats_payload is None:
        try:
            orats_payload = get_orats_live_strikes(sym)
        except OratsUnavailableError:
            return _fail_contract(sym, "cc_overlay", None, [CODE_ORATS_UNAVAILABLE], option_type="CALL", paper_only=paper_only)

    fresh = validate_orats_payload_freshness(orats_payload, ticker=sym, max_age_sec=max_age_sec, now_utc=now_utc)
    if not fresh.fresh:
        return _fail_contract(sym, "cc_overlay", fresh, [CODE_ORATS_STALE_OR_INVALID], option_type="CALL", paper_only=paper_only)

    win = get_round4_entry_window("cc_overlay", vix=vix, regime=regime, is_repair=is_repair)
    assert win is not None
    ref_d = as_of_date or (now_utc.date() if now_utc else date.today())

    trade: Optional[Mapping[str, Any]] = None
    if stage2_runner is not None:
        res = stage2_runner(
            sym,
            spot_num,
            dte_min=win.dte_min,
            dte_max=win.dte_max,
            delta_lo=win.delta_lo,
            delta_hi=win.delta_hi,
        )
        trade = res.selected_trade if (res and res.success and isinstance(res.selected_trade, Mapping)) else None
        if trade is not None and not _runner_trade_in_verified_payload(trade, orats_payload, symbol=sym):
            return _fail_contract(
                sym, "cc_overlay", fresh, [CODE_RUNNER_TRADE_NOT_IN_PAYLOAD],
                option_type="CALL", data_fresh=True, paper_only=paper_only,
            )
    else:
        trade = _select_single_leg_from_payload(
            orats_payload,
            option_type="CALL",
            spot=spot_num,
            ref_date=ref_d,
            dte_min=win.dte_min,
            dte_max=win.dte_max,
            delta_lo=win.delta_lo,
            delta_hi=win.delta_hi,
            max_spread_pct=max_spread_pct,
            min_strike=basis,
        )

    if not trade:
        return _fail_contract(
            sym, "cc_overlay", fresh, [CODE_NO_QUALIFYING_CONTRACT],
            option_type="CALL", data_fresh=True, paper_only=paper_only,
        )

    validated, val_errors = _validate_single_leg_trade(
        trade,
        ref_date=ref_d,
        dte_min=win.dte_min,
        dte_max=win.dte_max,
        delta_lo=win.delta_lo,
        delta_hi=win.delta_hi,
        max_spread_pct=max_spread_pct,
    )
    if validated is None:
        return _fail_contract(
            sym, "cc_overlay", fresh, val_errors,
            option_type="CALL", data_fresh=True, paper_only=paper_only,
        )

    strike = validated["strike"]
    if strike < basis:
        return _fail_contract(
            sym, "cc_overlay", fresh, [CODE_CC_BELOW_COST_BASIS],
            option_type="CALL", data_fresh=True, paper_only=paper_only,
        )

    limit_px = validated["limit_price"]
    max_profit = round(limit_px * 100.0 * qty, 2)
    # P2-8: realistic share downside risk net of call premium (never misleading $0.00)
    share_downside = round(max(0.0, (basis - limit_px) * 100.0 * qty), 2)
    return SelectedOptionContract(
        symbol=sym,
        strategy_id="cc_overlay",
        available=True,
        instrument="option",
        option_type="CALL",
        order_side="Sell to open",
        expiration=validated["expiration"],
        dte=validated["dte"],
        short_strike=strike,
        quantity=qty,
        limit_price=limit_px,
        collateral=0.0,
        max_loss=share_downside,
        max_profit=max_profit,
        short_delta=validated["short_delta"],
        data_fresh=True,
        data_timestamp_utc=fresh.data_timestamp_utc,
        paper_only=paper_only,
        freshness=fresh,
    )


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
    w_num = _num(width)
    if w_num is None or w_num <= 0.0:
        return _fail_contract("XSP", "xsp_bpcs", None, [CODE_XSP_SPREAD_UNAVAILABLE], instrument="spread", option_type="PUT", paper_only=paper_only)

    if orats_payload is None:
        try:
            orats_payload = get_orats_live_strikes("XSP")
        except OratsUnavailableError:
            return _fail_contract("XSP", "xsp_bpcs", None, [CODE_ORATS_UNAVAILABLE], instrument="spread", option_type="PUT", paper_only=paper_only)

    fresh = validate_orats_payload_freshness(orats_payload, ticker="XSP", max_age_sec=max_age_sec, now_utc=now_utc)
    if not fresh.fresh:
        return _fail_contract("XSP", "xsp_bpcs", fresh, [CODE_ORATS_STALE_OR_INVALID], instrument="spread", option_type="PUT", paper_only=paper_only)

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
            l_strike = round(s_strike - w_num, 2)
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
            # P1-4: strictly reject credit >= width or non-positive max loss
            if net_credit <= 0.0 or net_credit >= w_num or (net_credit / w_num) < min_credit_pct:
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
        return _fail_contract(
            "XSP", "xsp_bpcs", fresh, [CODE_XSP_SPREAD_UNAVAILABLE],
            instrument="spread", option_type="PUT", data_fresh=True, paper_only=paper_only,
        )

    c = best[1]
    per_contract_max_loss = round((w_num - c["net_credit"]) * 100.0, 2)
    if per_contract_max_loss <= 0.0:
        return _fail_contract(
            "XSP", "xsp_bpcs", fresh, [CODE_XSP_SPREAD_UNAVAILABLE],
            instrument="spread", option_type="PUT", data_fresh=True, paper_only=paper_only,
        )
    qty = _compute_qty(per_contract_max_loss, max_collateral)
    if qty is None:
        return _fail_contract(
            "XSP", "xsp_bpcs", fresh, [CODE_COLLATERAL_INVALID],
            instrument="spread", option_type="PUT", data_fresh=True, paper_only=paper_only,
        )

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
        width=round(w_num, 2),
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
    w_num = _num(width)
    if w_num is None or w_num <= 0.0:
        return _fail_contract("XSP", "xsp_iron_condor", None, [CODE_XSP_CONDOR_UNAVAILABLE], instrument="iron_condor", option_type="IRON_CONDOR", paper_only=paper_only)

    if orats_payload is None:
        try:
            orats_payload = get_orats_live_strikes("XSP")
        except OratsUnavailableError:
            return _fail_contract("XSP", "xsp_iron_condor", None, [CODE_ORATS_UNAVAILABLE], instrument="iron_condor", option_type="IRON_CONDOR", paper_only=paper_only)

    fresh = validate_orats_payload_freshness(orats_payload, ticker="XSP", max_age_sec=max_age_sec, now_utc=now_utc)
    if not fresh.fresh:
        return _fail_contract("XSP", "xsp_iron_condor", fresh, [CODE_ORATS_STALE_OR_INVALID], instrument="iron_condor", option_type="IRON_CONDOR", paper_only=paper_only)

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
                lp_strike = round(s_strike - w_num, 2)
                lp_row = by_strike.get(lp_strike)
                if lp_row is not None:
                    sb, sa = _num(s_row.get("putBidPrice")), _num(s_row.get("putAskPrice"))
                    lb, la = _num(lp_row.get("putBidPrice")), _num(lp_row.get("putAskPrice"))
                    sm, lm = _mid_price(sb, sa), _mid_price(lb, la)
                    if (
                        sm is not None and lm is not None
                        and sb is not None and sa is not None and lb is not None and la is not None
                        and _spread_pct(sb, sa) <= max_spread_pct and _spread_pct(lb, la) <= max_spread_pct
                        and 0.0 < (sm - lm) < w_num
                    ):
                        p_credit = round(sm - lm, 2)
                        p_score = p_credit - abs(p_delta - 0.15)
                        if best_put is None or p_score > best_put[0]:
                            best_put = (p_score, {"short": s_strike, "long": lp_strike, "credit": p_credit, "delta": round(p_delta, 4)})
            c_delta = _row_call_delta(s_row)
            if c_delta is not None and win.delta_lo <= c_delta <= win.delta_hi:
                lc_strike = round(s_strike + w_num, 2)
                lc_row = by_strike.get(lc_strike)
                if lc_row is not None:
                    sb, sa = _num(s_row.get("callBidPrice")), _num(s_row.get("callAskPrice"))
                    lb, la = _num(lc_row.get("callBidPrice")), _num(lc_row.get("callAskPrice"))
                    sm, lm = _mid_price(sb, sa), _mid_price(lb, la)
                    if (
                        sm is not None and lm is not None
                        and sb is not None and sa is not None and lb is not None and la is not None
                        and _spread_pct(sb, sa) <= max_spread_pct and _spread_pct(lb, la) <= max_spread_pct
                        and 0.0 < (sm - lm) < w_num
                    ):
                        c_credit = round(sm - lm, 2)
                        c_score = c_credit - abs(c_delta - 0.15)
                        if best_call is None or c_score > best_call[0]:
                            best_call = (c_score, {"short": s_strike, "long": lc_strike, "credit": c_credit, "delta": round(c_delta, 4)})

        if best_put and best_call and best_put[1]["short"] < best_call[1]["short"]:
            total_credit = round(best_put[1]["credit"] + best_call[1]["credit"], 2)
            if 0.0 < total_credit < w_num:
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
        return _fail_contract(
            "XSP", "xsp_iron_condor", fresh, [CODE_XSP_CONDOR_UNAVAILABLE],
            instrument="iron_condor", option_type="IRON_CONDOR", data_fresh=True, paper_only=paper_only,
        )

    c = best[1]
    per_contract_max_loss = round((w_num - c["net_credit"]) * 100.0, 2)
    if per_contract_max_loss <= 0.0:
        return _fail_contract(
            "XSP", "xsp_iron_condor", fresh, [CODE_XSP_CONDOR_UNAVAILABLE],
            instrument="iron_condor", option_type="IRON_CONDOR", data_fresh=True, paper_only=paper_only,
        )
    qty = _compute_qty(per_contract_max_loss, max_collateral)
    if qty is None:
        return _fail_contract(
            "XSP", "xsp_iron_condor", fresh, [CODE_COLLATERAL_INVALID],
            instrument="iron_condor", option_type="IRON_CONDOR", data_fresh=True, paper_only=paper_only,
        )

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
        width=round(w_num, 2),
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
            return _fail_contract(symbol, "wheel_csp", None, ["SPOT_MISSING"])
        return select_csp_contract(symbol, float(spot), **kwargs)
    if sid == "cc_overlay":
        if spot is None or _num(spot) is None or float(spot) <= 0:
            return _fail_contract(symbol, "cc_overlay", None, ["SPOT_MISSING"])
        return select_cc_contract(symbol, float(spot), **kwargs)
    if sid == "xsp_bpcs":
        return select_xsp_bpcs(**kwargs)
    if sid == "xsp_iron_condor":
        return select_xsp_iron_condor(**kwargs)
    return _fail_contract(symbol, str(strategy_id or ""), None, ["STRATEGY_UNKNOWN"])
