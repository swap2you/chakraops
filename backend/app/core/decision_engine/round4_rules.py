# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR G: Quant Council Round 4 (30-45 DTE) entry windows & management checkpoints.

Implements the unanimous Round 4 consensus (Dec 17, 2026):
- Default entry DTE: 30-45 DTE (XSP preferred 35-45 DTE; CC Repair 21-35 DTE).
- Target short delta: 0.20-0.25 standard; tightened to 0.15-0.20 when VIX > 22
  or regime == CAUTION.
- XSP BPCS: 0.15-0.20 delta, $5 wide, credit >= 25% of width, mandatory 21 DTE exit.
- XSP Iron Condor: 0.12-0.16 delta each side (~0.15), mandatory 21 DTE exit.
- Management checkpoints (priority order P0 -> P1):
  - P0 STOP: closing debit >= 2.0x original credit -> SELL (CC: review/TRIM).
  - P0 BREACH: short |delta| >= 0.35 (CSP) / 0.30 (XSP) / 0.40 (CC), or short-strike
    breach, or CC ex-dividend early-assignment risk (ITM & extrinsic < dividend).
  - P1 PROFIT: >= 50% of original credit captured (50-65% band for CC) -> TRIM.
  - P1 TIME: <= 21 DTE -> TRIM/roll (XSP: mandatory close).

Hard controls: deterministic, advisory only, manual execution, PAPER / WATCHLIST.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

ROUND4_VIX_TIGHTEN_THRESHOLD = 22.0
ROUND4_PROFIT_TAKE_PCT = 0.50
ROUND4_CC_PROFIT_TAKE_UPPER_PCT = 0.65
ROUND4_TIME_CHECKPOINT_DTE = 21
ROUND4_STOP_LOSS_MULTIPLE = 2.0
ROUND4_XSP_SPREAD_WIDTH = 5.0
ROUND4_XSP_MIN_CREDIT_PCT_OF_WIDTH = 0.25

# Deterministic Round 4 reason codes
CODE_DTE_OUT_OF_WINDOW = "ROUND4_DTE_OUT_OF_WINDOW"
CODE_DELTA_OUT_OF_BAND = "ROUND4_DELTA_OUT_OF_BAND"
CODE_XSP_CREDIT_TOO_LOW = "ROUND4_XSP_CREDIT_TOO_LOW"
CODE_STOP_2X_CREDIT = "ROUND4_STOP_2X_CREDIT"
CODE_CC_STOP_2X_REVIEW = "ROUND4_CC_STOP_2X_REVIEW"
CODE_PROFIT_TAKE_50PCT = "ROUND4_PROFIT_TAKE_50PCT"
CODE_CC_PROFIT_TAKE_BAND = "ROUND4_CC_PROFIT_TAKE_BAND"
CODE_EXIT_21_DTE = "ROUND4_EXIT_21_DTE"
CODE_XSP_MANDATORY_21_DTE = "ROUND4_XSP_MANDATORY_21_DTE"
CODE_DELTA_BREACH = "ROUND4_DELTA_BREACH"
CODE_STRIKE_BREACH = "ROUND4_STRIKE_BREACH"
CODE_CC_EXDIV_ASSIGNMENT_RISK = "ROUND4_CC_EXDIV_ASSIGNMENT_RISK"
CODE_VIX_DELTA_TIGHTENED = "ROUND4_VIX_DELTA_TIGHTENED"
CODE_STRATEGY_UNKNOWN = "ROUND4_STRATEGY_UNKNOWN"

_STRATEGY_ALIASES: Dict[str, str] = {
    "wheel_csp": "wheel_csp",
    "csp": "wheel_csp",
    "cc_overlay": "cc_overlay",
    "covered_call_overlay": "cc_overlay",
    "cc": "cc_overlay",
    "covered_call": "cc_overlay",
    "cc_repair": "cc_overlay",
    "xsp_bpcs": "xsp_bpcs",
    "xsp_vertical_credit_spread": "xsp_bpcs",
    "xsp_iron_condor": "xsp_iron_condor",
}


def _num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def normalize_round4_strategy(strategy_id: Optional[str]) -> Optional[str]:
    key = str(strategy_id or "").strip().lower()
    return _STRATEGY_ALIASES.get(key)


@dataclass(frozen=True)
class Round4EntryWindow:
    strategy_id: str
    dte_min: int
    dte_max: int
    preferred_dte_min: int
    preferred_dte_max: int
    delta_lo: float
    delta_hi: float
    vix_tightened: bool = False
    is_repair: bool = False
    spread_width: Optional[float] = None
    min_credit_pct_of_width: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "dte_min": self.dte_min,
            "dte_max": self.dte_max,
            "preferred_dte_min": self.preferred_dte_min,
            "preferred_dte_max": self.preferred_dte_max,
            "delta_lo": self.delta_lo,
            "delta_hi": self.delta_hi,
            "vix_tightened": self.vix_tightened,
            "is_repair": self.is_repair,
            "spread_width": self.spread_width,
            "min_credit_pct_of_width": self.min_credit_pct_of_width,
        }


@dataclass(frozen=True)
class Round4EntryCheck:
    allowed: bool
    window: Optional[Round4EntryWindow]
    reason_codes: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "window": self.window.to_dict() if self.window else None,
            "reason_codes": list(self.reason_codes),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class Round4ManagementDecision:
    """Deterministic management checkpoint evaluation for an open option position."""

    action: Optional[str]  # "SELL" | "TRIM" | "REVIEW" | None
    priority: Optional[str]  # "P0" | "P1" | None
    reason_codes: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    profit_captured_pct: Optional[float] = None
    stop_multiple_current: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action": self.action,
            "priority": self.priority,
            "reason_codes": list(self.reason_codes),
            "warnings": list(self.warnings),
            "profit_captured_pct": self.profit_captured_pct,
            "stop_multiple_current": self.stop_multiple_current,
        }


def get_round4_entry_window(
    strategy_id: str,
    *,
    vix: Optional[float] = None,
    regime: Optional[str] = None,
    is_repair: bool = False,
) -> Optional[Round4EntryWindow]:
    """Return Round 4 entry DTE and delta bounds for a strategy (None if unknown)."""
    sid = normalize_round4_strategy(strategy_id)
    if sid is None:
        return None
    repair = bool(is_repair or str(strategy_id or "").strip().lower() == "cc_repair")
    vix_num = _num(vix)
    reg_up = str(regime or "").strip().upper()
    vix_tight = (vix_num is not None and vix_num > ROUND4_VIX_TIGHTEN_THRESHOLD) or reg_up == "CAUTION"

    if sid == "wheel_csp":
        lo, hi = (0.15, 0.20) if vix_tight else (0.20, 0.25)
        return Round4EntryWindow(
            strategy_id=sid,
            dte_min=30,
            dte_max=45,
            preferred_dte_min=30,
            preferred_dte_max=45,
            delta_lo=lo,
            delta_hi=hi,
            vix_tightened=vix_tight,
        )
    if sid == "cc_overlay":
        if repair:
            return Round4EntryWindow(
                strategy_id=sid,
                dte_min=21,
                dte_max=35,
                preferred_dte_min=21,
                preferred_dte_max=35,
                delta_lo=0.10,
                delta_hi=0.20,
                vix_tightened=vix_tight,
                is_repair=True,
            )
        lo, hi = (0.15, 0.20) if vix_tight else (0.15, 0.25)
        return Round4EntryWindow(
            strategy_id=sid,
            dte_min=30,
            dte_max=45,
            preferred_dte_min=30,
            preferred_dte_max=45,
            delta_lo=lo,
            delta_hi=hi,
            vix_tightened=vix_tight,
            is_repair=False,
        )
    if sid == "xsp_bpcs":
        return Round4EntryWindow(
            strategy_id=sid,
            dte_min=30,
            dte_max=45,
            preferred_dte_min=35,
            preferred_dte_max=45,
            delta_lo=0.15,
            delta_hi=0.20,
            vix_tightened=vix_tight,
            spread_width=ROUND4_XSP_SPREAD_WIDTH,
            min_credit_pct_of_width=ROUND4_XSP_MIN_CREDIT_PCT_OF_WIDTH,
        )
    # xsp_iron_condor
    return Round4EntryWindow(
        strategy_id=sid,
        dte_min=30,
        dte_max=45,
        preferred_dte_min=35,
        preferred_dte_max=45,
        delta_lo=0.12,
        delta_hi=0.16,
        vix_tightened=vix_tight,
        spread_width=ROUND4_XSP_SPREAD_WIDTH,
    )


def check_round4_entry(
    strategy_id: str,
    *,
    dte: Optional[int],
    abs_delta: Optional[float],
    vix: Optional[float] = None,
    regime: Optional[str] = None,
    is_repair: bool = False,
    credit: Optional[float] = None,
    width: Optional[float] = None,
) -> Round4EntryCheck:
    """Validate candidate DTE, short |delta|, and XSP credit/width against Round 4."""
    window = get_round4_entry_window(strategy_id, vix=vix, regime=regime, is_repair=is_repair)
    if window is None:
        return Round4EntryCheck(allowed=False, window=None, reason_codes=[CODE_STRATEGY_UNKNOWN])

    reasons: List[str] = []
    warnings: List[str] = []
    if window.vix_tightened:
        warnings.append(CODE_VIX_DELTA_TIGHTENED)

    dte_num = _num(dte)
    if dte_num is None or dte_num != int(dte_num) or not (window.dte_min <= int(dte_num) <= window.dte_max):
        reasons.append(CODE_DTE_OUT_OF_WINDOW)

    delta_num = _num(abs_delta)
    if delta_num is None or not (window.delta_lo <= abs(delta_num) <= window.delta_hi):
        reasons.append(CODE_DELTA_OUT_OF_BAND)

    if window.strategy_id == "xsp_bpcs" and credit is not None and width is not None:
        c_num, w_num = _num(credit), _num(width)
        if c_num is None or w_num is None or w_num <= 0 or (c_num / w_num) < ROUND4_XSP_MIN_CREDIT_PCT_OF_WIDTH:
            reasons.append(CODE_XSP_CREDIT_TOO_LOW)

    return Round4EntryCheck(
        allowed=not reasons,
        window=window,
        reason_codes=reasons,
        warnings=warnings,
    )


def _delta_breach_threshold(strategy_id: str) -> float:
    if strategy_id in {"xsp_bpcs", "xsp_iron_condor"}:
        return 0.30
    if strategy_id == "cc_overlay":
        return 0.40
    return 0.35


def evaluate_round4_management(
    strategy_id: str,
    *,
    dte: Optional[int] = None,
    original_credit: Optional[float] = None,
    current_debit: Optional[float] = None,
    short_abs_delta: Optional[float] = None,
    spot: Optional[float] = None,
    short_strike: Optional[float] = None,
    option_type: Optional[str] = None,
    call_extrinsic: Optional[float] = None,
    upcoming_dividend: Optional[float] = None,
    is_itm: bool = False,
    share_retention_required: bool = False,
) -> Round4ManagementDecision:
    """Evaluate Round 4 open-position management checkpoints (P0 before P1).

    Returns action=None when no checkpoint has tripped.
    """
    sid = normalize_round4_strategy(strategy_id) or "wheel_csp"
    orig = _num(original_credit)
    curr = _num(current_debit)
    dte_num = _num(dte)
    delta_num = _num(short_abs_delta)
    spot_num = _num(spot)
    strike_num = _num(short_strike)

    profit_pct: Optional[float] = None
    stop_mult: Optional[float] = None
    if orig is not None and orig > 0 and curr is not None and curr >= 0:
        profit_pct = round((orig - curr) / orig, 4)
        stop_mult = round(curr / orig, 4)

    # 1) P0 STOP: buyback >= 2.0x original credit
    stop_codes: List[str] = []
    if stop_mult is not None and stop_mult >= ROUND4_STOP_LOSS_MULTIPLE:
        if sid == "cc_overlay":
            stop_codes.append(CODE_CC_STOP_2X_REVIEW)
        else:
            stop_codes.append(CODE_STOP_2X_CREDIT)

    # 2) P0 BREACH / DELTA / EX-DIV
    breach_codes: List[str] = []
    if delta_num is not None and abs(delta_num) >= _delta_breach_threshold(sid):
        breach_codes.append(CODE_DELTA_BREACH)

    if spot_num is not None and strike_num is not None and strike_num > 0:
        opt = str(option_type or "").strip().upper()
        if not opt:
            opt = "CALL" if sid == "cc_overlay" else "PUT"
        if opt == "PUT" and spot_num <= strike_num:
            breach_codes.append(CODE_STRIKE_BREACH)
        elif opt == "CALL" and spot_num >= strike_num:
            breach_codes.append(CODE_STRIKE_BREACH)

    if sid == "cc_overlay":
        ext = _num(call_extrinsic)
        div = _num(upcoming_dividend)
        if is_itm and ext is not None and div is not None and div > 0 and ext < div:
            breach_codes.append(CODE_CC_EXDIV_ASSIGNMENT_RISK)

    if stop_codes:
        action = "SELL" if (sid != "cc_overlay" or share_retention_required) else "TRIM"
        return Round4ManagementDecision(
            action=action,
            priority="P0",
            reason_codes=stop_codes + breach_codes,
            profit_captured_pct=profit_pct,
            stop_multiple_current=stop_mult,
        )

    # 3) P1 PROFIT & TIME checkpoints
    p1_codes: List[str] = []
    if profit_pct is not None and profit_pct >= ROUND4_PROFIT_TAKE_PCT:
        if sid == "cc_overlay" and profit_pct <= ROUND4_CC_PROFIT_TAKE_UPPER_PCT:
            p1_codes.append(CODE_CC_PROFIT_TAKE_BAND)
        else:
            p1_codes.append(CODE_PROFIT_TAKE_50PCT)

    if dte_num is not None and dte_num == int(dte_num) and int(dte_num) <= ROUND4_TIME_CHECKPOINT_DTE:
        if sid in {"xsp_bpcs", "xsp_iron_condor"}:
            p1_codes.append(CODE_XSP_MANDATORY_21_DTE)
        else:
            p1_codes.append(CODE_EXIT_21_DTE)

    if breach_codes:
        action = "SELL" if sid in {"xsp_bpcs", "xsp_iron_condor"} else "TRIM"
        return Round4ManagementDecision(
            action=action,
            priority="P0",
            reason_codes=breach_codes + p1_codes,
            profit_captured_pct=profit_pct,
            stop_multiple_current=stop_mult,
        )

    if p1_codes:
        action = "SELL" if CODE_XSP_MANDATORY_21_DTE in p1_codes else "TRIM"
        return Round4ManagementDecision(
            action=action,
            priority="P1",
            reason_codes=p1_codes,
            profit_captured_pct=profit_pct,
            stop_multiple_current=stop_mult,
        )

    return Round4ManagementDecision(
        action=None,
        priority=None,
        profit_captured_pct=profit_pct,
        stop_multiple_current=stop_mult,
    )


def round4_summary_rules() -> Dict[str, Tuple[int, int]]:
    """Return canonical DTE ranges for each Track 05 strategy."""
    return {
        "wheel_csp": (30, 45),
        "cc_overlay": (30, 45),
        "cc_repair": (21, 35),
        "xsp_bpcs": (35, 45),
        "xsp_iron_condor": (35, 45),
    }
