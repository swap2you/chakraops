# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR F: BUY / SELL / ADD / TRIM / HOLD signal engine (PAPER / WATCHLIST, manual only).

Aligned with Kai's strategy spec (KAI-3) and Ryo's technical spec (RYO-3) for the
TradingView ``ChakraOps Quant MTF v1`` layout (Pine v2 logic):

- Weekly trend: ``weeklyUp = wClose > wEma20`` (last closed week).
- Daily stack: ``eF > eM and eM > eS and (eM - eM[5]) > 0`` (EMA 20/50/200).
- ``trendOK = weeklyUp and dailyStack``.
- CSP gate: regime > 0, trendOK, 40 <= RSI <= 60, ADX >= 18, RS up, baseOK.
- SELL: close < eM - 1.5*ATR, weekly+daily trend broken, or RSI < 35 with eF < eM.
- TRIM: RISK_OFF and close < eM, or trailing-stop breach after +3 ATR.

Precedence (Kai §2): data block -> SELL -> TRIM -> portfolio gates -> ADD -> BUY.
Signals are evaluated only on confirmed daily closes. Fail-closed: any missing,
non-finite, stale, or unconfirmed input yields ``BLOCKED`` with size 0.

Hard controls: advisory only; brokers stay hard read-only; ``orders_enabled`` is
always False; mode is always ``PAPER / WATCHLIST`` in this phase.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.core.decision_engine.round4_rules import (
    check_round4_entry,
    evaluate_round4_management,
)
from app.core.decision_engine.round5_soft_bands import evaluate_round5_soft_bands
from app.core.decision_engine.signal_calibration import (
    CODE_GRADE_C_PAPER_ONLY,
    CODE_SCORE_BELOW_MIN,
    rank_daily_candidates,
    score_texture_0_100,
)

SCHEMA_VERSION = "signal.v1"
CANONICAL_MODE_LABEL = "PAPER / WATCHLIST"

ACTION_BUY = "BUY"
ACTION_SELL = "SELL"
ACTION_ADD = "ADD"
ACTION_TRIM = "TRIM"
ACTION_HOLD = "HOLD"
ACTION_BLOCKED = "BLOCKED"
SIGNAL_ACTIONS = frozenset(
    {ACTION_BUY, ACTION_SELL, ACTION_ADD, ACTION_TRIM, ACTION_HOLD, ACTION_BLOCKED}
)
RISK_REDUCING_ACTIONS = frozenset({ACTION_SELL, ACTION_TRIM})

REGIME_RISK_ON = "RISK_ON"
REGIME_CAUTION = "CAUTION"
REGIME_RISK_OFF = "RISK_OFF"
KNOWN_REGIMES = frozenset({REGIME_RISK_ON, REGIME_CAUTION, REGIME_RISK_OFF})

STATE_FLAT = "FLAT"
STATE_OPEN_SHARES = "OPEN_SHARES"
STATE_OPEN_SHORT_PUT = "OPEN_SHORT_PUT"
STATE_OPEN_COVERED_CALL = "OPEN_COVERED_CALL"
STATE_OPEN_SPREAD = "OPEN_SPREAD"
STATE_UNKNOWN = "UNKNOWN"
KNOWN_POSITION_STATES = frozenset(
    {STATE_FLAT, STATE_OPEN_SHARES, STATE_OPEN_SHORT_PUT, STATE_OPEN_COVERED_CALL, STATE_OPEN_SPREAD}
)
OPEN_POSITION_STATES = KNOWN_POSITION_STATES - {STATE_FLAT}


@dataclass(frozen=True)
class SignalEngineConfig:
    """Thresholds copied from the Pine v2 inputs / Kai spec v1."""

    rsi_csp_min: float = 40.0
    rsi_csp_max: float = 60.0
    adx_min: float = 18.0
    atr_pct_max: float = 5.0
    hv_ratio_max: float = 1.25
    ivr_min: float = 30.0
    stop_atr_mult: float = 1.5
    rsi_risk_alert: float = 35.0
    support_proximity_atr: float = 1.5
    max_data_age_seconds: float = 86_400.0
    max_future_skew_seconds: float = 0.0  # any future-dated input fails closed
    # Calibration hook (Ren 06-signal-calibration-proposal): hard risk guardrails stay
    # mandatory while soft-warning / tiered grading can be tuned without bypassing gates.
    tiered_grading: bool = True
    soft_warning_mode: bool = False
    use_calibrated_scoring: bool = False
    allow_quick_partial_band: bool = False
    require_round4_entry: bool = False


@dataclass(frozen=True)
class MtfSignalInput:
    """Per-ticker inputs computed from confirmed daily/weekly candles (Pine v2 names)."""

    symbol: str
    position_state: Optional[str] = None
    bar_confirmed: Optional[bool] = None
    data_age_seconds: Optional[float] = None
    regime: Optional[str] = None
    close: Optional[float] = None
    ema_fast: Optional[float] = None  # eF (EMA20)
    ema_mid: Optional[float] = None  # eM (EMA50)
    ema_slow: Optional[float] = None  # eS (EMA200)
    ema_mid_prev: Optional[float] = None  # eM[slopeBars=5]
    weekly_close: Optional[float] = None  # wClose (last closed week)
    weekly_ema: Optional[float] = None  # wEma (EMA20 weekly, last closed week)
    rsi: Optional[float] = None
    adx: Optional[float] = None
    atr: Optional[float] = None
    atr_pct: Optional[float] = None
    hv_ratio: Optional[float] = None
    rs_up: Optional[bool] = None
    iv_rank: Optional[float] = None  # ORATS IVR; unknown blocks short premium
    support: Optional[float] = None  # 90-bar support (optional for grading)
    resistance: Optional[float] = None
    at_or_above_cost: Optional[bool] = None  # ADD precondition (no averaging down)
    added_within_5d: Optional[bool] = None
    trailing_stop_breached: Optional[bool] = None
    short_put_tested: Optional[bool] = None  # spot <= short strike
    short_put_stop_hit: Optional[bool] = None  # buy-back >= 2.0x credit
    profit_target_hit: Optional[bool] = None  # >= 50% of credit captured
    dte: Optional[int] = None
    strategy_id: str = "wheel_csp"
    # PR G: Round 4 optional entry & management fields (all optional for backward compat)
    vix: Optional[float] = None
    original_credit: Optional[float] = None
    current_debit: Optional[float] = None
    short_abs_delta: Optional[float] = None
    short_strike: Optional[float] = None
    is_repair: bool = False
    proposed_dte: Optional[int] = None
    proposed_delta: Optional[float] = None
    call_extrinsic: Optional[float] = None
    upcoming_dividend: Optional[float] = None
    short_call_itm: bool = False
    share_retention_required: bool = False
    # PR G: REN-6 calibration & CC/XSP fields
    vrp_ratio: Optional[float] = None
    held_shares: Optional[int] = None
    existing_short_calls: Optional[int] = None
    cost_basis: Optional[float] = None
    proposed_strike: Optional[float] = None
    allow_quick_partial: bool = False


@dataclass
class SignalDecision:
    """Advisory signal (schema ``signal.v1`` subset). Never authorizes orders."""

    symbol: str
    action: str
    strategy_id: str
    position_state: str
    raw_entry_action: Optional[str] = None
    gates_allowed: Optional[bool] = None
    score: int = 0
    score_components: Dict[str, int] = field(default_factory=dict)
    reason_codes: List[str] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)
    invalidation_price: Optional[float] = None
    invalidation_rule: str = ""
    action_detail: str = ""
    grade: str = ""
    trend_ok: Optional[bool] = None
    warnings: List[str] = field(default_factory=list)
    management_priority: Optional[str] = None
    size_multiplier: float = 1.0
    mode_label: str = CANONICAL_MODE_LABEL
    manual_only: bool = True
    orders_enabled: bool = False
    trade_execution: bool = False
    broker_writes: bool = False
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "symbol": self.symbol,
            "action": self.action,
            "strategy_id": self.strategy_id,
            "position_state": self.position_state,
            "raw_entry_action": self.raw_entry_action,
            "gates_allowed": self.gates_allowed,
            "score": self.score,
            "score_components": dict(self.score_components),
            "reason_codes": list(self.reason_codes),
            "reasons": list(self.reasons),
            "invalidation": {"price": self.invalidation_price, "rule": self.invalidation_rule},
            "action_detail": self.action_detail,
            "grade": self.grade,
            "trend_ok": self.trend_ok,
            "warnings": list(self.warnings),
            "management_priority": self.management_priority,
            "size_multiplier": self.size_multiplier,
            "mode": CANONICAL_MODE_LABEL,
            "manual_only": True,
            "orders_enabled": False,
            "trade_execution": False,
            "broker_writes": False,
        }


def _num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out):
        return None
    return out


_REQUIRED_NUMERIC = (
    "close",
    "ema_fast",
    "ema_mid",
    "ema_slow",
    "ema_mid_prev",
    "weekly_close",
    "weekly_ema",
    "rsi",
    "adx",
    "atr",
    "atr_pct",
    "hv_ratio",
)


def _data_block_reasons(inp: MtfSignalInput, cfg: SignalEngineConfig) -> List[str]:
    codes: List[str] = []
    if not str(inp.symbol or "").strip():
        codes.append("SYMBOL_MISSING")
    if inp.bar_confirmed is not True:
        codes.append("BAR_UNCONFIRMED")
    age = _num(inp.data_age_seconds)
    if age is None:
        codes.append("DATA_AGE_UNKNOWN")
    elif age < -cfg.max_future_skew_seconds:
        codes.append("DATA_TIMESTAMP_FUTURE")
    elif age > cfg.max_data_age_seconds:
        codes.append("DATA_STALE")
    missing = [name for name in _REQUIRED_NUMERIC if _num(getattr(inp, name)) is None]
    if missing:
        codes.append("DATA_MISSING")
    else:
        if _num(inp.close) <= 0 or _num(inp.atr) <= 0:
            codes.append("DATA_INVALID")
    if inp.rs_up is None:
        codes.append("DATA_MISSING")
    if inp.dte is not None and _dte(inp.dte) is None:
        codes.append("DATA_INVALID")
    regime = str(inp.regime or "").strip().upper()
    if regime not in KNOWN_REGIMES:
        codes.append("REGIME_UNKNOWN")
    state = str(inp.position_state or "").strip().upper()
    if state not in KNOWN_POSITION_STATES:
        codes.append("POSITION_STATE_UNKNOWN")
    # de-duplicate, preserving order
    seen: List[str] = []
    for c in codes:
        if c not in seen:
            seen.append(c)
    return seen


_COVERED_CALL_IDS = frozenset({"cc_overlay", "covered_call_overlay", "cc", "covered_call", "cc_repair"})
_XSP_BPCS_IDS = frozenset({"xsp_bpcs", "xsp_vertical_credit_spread"})
_XSP_IC_IDS = frozenset({"xsp_iron_condor"})


def _dte(value: Any) -> Optional[int]:
    """Parse DTE as a non-negative integer; None if absent/invalid (never raises)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw.isdigit():
            return None
        return int(raw)
    n = _num(value)
    if n is None or n < 0 or float(n) != int(n):
        return None
    return int(n)


def compute_trend_flags(inp: MtfSignalInput) -> Dict[str, bool]:
    """Pine v2 trend flags (callers must ensure required inputs are present)."""
    weekly_up = float(inp.weekly_close) > float(inp.weekly_ema)
    daily_stack = (
        float(inp.ema_fast) > float(inp.ema_mid)
        and float(inp.ema_mid) > float(inp.ema_slow)
        and (float(inp.ema_mid) - float(inp.ema_mid_prev)) > 0
    )
    return {"weekly_up": weekly_up, "daily_stack": daily_stack, "trend_ok": weekly_up and daily_stack}


def score_setup(inp: MtfSignalInput, cfg: Optional[SignalEngineConfig] = None) -> Dict[str, int]:
    """Multi-timeframe trend / RSI / structure / support-resistance score (0-100)."""
    c = cfg or SignalEngineConfig()
    flags = compute_trend_flags(inp)
    close = float(inp.close)
    atr = float(inp.atr)
    components: Dict[str, int] = {
        "weekly_trend": 20 if flags["weekly_up"] else 0,
        "daily_stack": 25 if flags["daily_stack"] else 0,
        "regime": {REGIME_RISK_ON: 15, REGIME_CAUTION: 7}.get(str(inp.regime or "").upper(), 0),
        "rsi": 10 if c.rsi_csp_min <= float(inp.rsi) <= c.rsi_csp_max else 0,
        "adx": 10 if float(inp.adx) >= c.adx_min else 0,
        "relative_strength": 10 if inp.rs_up is True else 0,
        "base": 5 if float(inp.atr_pct) < c.atr_pct_max and float(inp.hv_ratio) <= c.hv_ratio_max else 0,
    }
    support = _num(inp.support)
    components["support"] = (
        5 if support is not None and 0 <= (close - support) <= c.support_proximity_atr * atr else 0
    )
    return components


def evaluate_signal(
    inp: MtfSignalInput,
    *,
    gates_allowed: Optional[bool] = None,
    gate_reason_codes: Optional[List[str]] = None,
    config: Optional[SignalEngineConfig] = None,
) -> SignalDecision:
    """Evaluate one ticker on a confirmed daily close (advisory, fail-closed).

    ``gates_allowed`` is the portfolio-level ``GateEvaluation.allowed`` result.
    When it is not True, entry actions (BUY/ADD) are downgraded to HOLD with
    reason ``PORTFOLIO_GATES_BLOCKED``; SELL/TRIM risk-reduction is never blocked
    by portfolio budget/regime gates.
    """
    cfg = config or SignalEngineConfig()
    symbol = str(inp.symbol or "").strip().upper() or "UNKNOWN"
    state = str(inp.position_state or "").strip().upper() or STATE_UNKNOWN
    decision = SignalDecision(
        symbol=symbol,
        action=ACTION_BLOCKED,
        strategy_id=str(inp.strategy_id or "").strip() or "UNKNOWN",
        position_state=state,
        gates_allowed=gates_allowed,
    )

    blocks = _data_block_reasons(inp, cfg)
    if blocks:
        decision.reason_codes = blocks
        decision.reasons = [f"{code}: fail-closed (no signal on missing/stale/unconfirmed data)." for code in blocks]
        return decision

    flags = compute_trend_flags(inp)
    decision.trend_ok = flags["trend_ok"]
    components = score_setup(inp, cfg)
    decision.score_components = components
    decision.score = int(sum(components.values()))

    close = float(inp.close)
    atr = float(inp.atr)
    ema_mid = float(inp.ema_mid)
    regime = str(inp.regime).strip().upper()
    stop_level = ema_mid - cfg.stop_atr_mult * atr
    decision.invalidation_price = round(stop_level, 2)
    decision.invalidation_rule = f"daily close < EMA50 - {cfg.stop_atr_mult} x ATR (${stop_level:,.2f})"
    has_position = state in OPEN_POSITION_STATES

    # 2) SELL (risk signal wins) + PR G Round 4 management checkpoints
    if has_position:
        r4_mgmt = None
        if state in {STATE_OPEN_SHORT_PUT, STATE_OPEN_SPREAD, STATE_OPEN_COVERED_CALL} and any(
            x is not None
            for x in (
                inp.original_credit,
                inp.current_debit,
                inp.short_abs_delta,
                inp.short_strike,
                inp.call_extrinsic,
            )
        ):
            r4_mgmt = evaluate_round4_management(
                inp.strategy_id,
                dte=_dte(inp.dte),
                original_credit=inp.original_credit,
                current_debit=inp.current_debit,
                short_abs_delta=inp.short_abs_delta,
                spot=close,
                short_strike=inp.short_strike,
                option_type="CALL" if state == STATE_OPEN_COVERED_CALL else "PUT",
                call_extrinsic=inp.call_extrinsic,
                upcoming_dividend=inp.upcoming_dividend,
                is_itm=bool(inp.short_call_itm),
                share_retention_required=bool(inp.share_retention_required),
            )
        sell_codes: List[str] = []
        if state in {STATE_OPEN_SHARES, STATE_OPEN_COVERED_CALL}:
            if close < stop_level:
                sell_codes.append("STOP_BREACH")
            if (not flags["weekly_up"]) and (not flags["daily_stack"]):
                sell_codes.append("TREND_BROKEN")
            if float(inp.rsi) < cfg.rsi_risk_alert and float(inp.ema_fast) < ema_mid:
                sell_codes.append("RISK_ALERT")
        if state in {STATE_OPEN_SHORT_PUT, STATE_OPEN_SPREAD}:
            if inp.short_put_stop_hit is True:
                sell_codes.append("SHORT_PREMIUM_STOP")
            support = _num(inp.support)
            if support is not None and close < support:
                sell_codes.append("SUPPORT_BREAK")
            if regime == REGIME_RISK_OFF and inp.short_put_tested is True:
                sell_codes.append("RISK_OFF_AND_TESTED")
        if r4_mgmt is not None and r4_mgmt.action == ACTION_SELL:
            for code in r4_mgmt.reason_codes:
                if code not in sell_codes:
                    sell_codes.append(code)
            decision.management_priority = r4_mgmt.priority
        if sell_codes:
            decision.action = ACTION_SELL
            decision.reason_codes = sell_codes
            decision.reasons = [f"{c}: full exit / invalidation." for c in sell_codes]
            return decision

        # 3) TRIM
        trim_codes: List[str] = []
        if state in {STATE_OPEN_SHARES, STATE_OPEN_COVERED_CALL}:
            if regime == REGIME_RISK_OFF and close < ema_mid:
                trim_codes.append("RISK_OFF_BELOW_EMA50")
            if inp.trailing_stop_breached is True:
                trim_codes.append("TRAIL_BREACH")
        if state in {STATE_OPEN_SHORT_PUT, STATE_OPEN_SPREAD, STATE_OPEN_COVERED_CALL}:
            if inp.profit_target_hit is True:
                trim_codes.append("PROFIT_TARGET_50PCT")
            dte_val = _dte(inp.dte)
            if dte_val is not None and dte_val <= 21:
                trim_codes.append("MANAGE_21_DTE")
        if r4_mgmt is not None and r4_mgmt.action == ACTION_TRIM:
            for code in r4_mgmt.reason_codes:
                if code not in trim_codes:
                    trim_codes.append(code)
            decision.management_priority = r4_mgmt.priority
        if (
            (cfg.allow_quick_partial_band or inp.allow_quick_partial)
            and state in {STATE_OPEN_SHORT_PUT, STATE_OPEN_SPREAD, STATE_OPEN_COVERED_CALL}
            and inp.original_credit is not None
            and inp.current_debit is not None
        ):
            r5_soft = evaluate_round5_soft_bands(
                original_credit=inp.original_credit,
                current_debit=inp.current_debit,
                dte=_dte(inp.dte),
                allow_quick_partial=True,
            )
            decision.warnings.extend(w for w in r5_soft.warnings if w not in decision.warnings)
            if r5_soft.suggested_action == ACTION_TRIM:
                for code in r5_soft.reason_codes:
                    if code not in trim_codes:
                        trim_codes.append(code)
        if trim_codes:
            decision.action = ACTION_TRIM
            decision.reason_codes = trim_codes
            decision.reasons = [f"{c}: partial reduction / profit management." for c in trim_codes]
            return decision

    # 5/6) Entry setups (PR G: fixes cc_overlay entry path & XSP routing; supports REN-6 0-100 scoring)
    entry_action: Optional[str] = None
    entry_codes: List[str] = []
    ivr = _num(inp.iv_rank)
    strat = str(inp.strategy_id or "").strip().lower()
    if state == STATE_FLAT and strat in _COVERED_CALL_IDS:
        # Covered-call overlay needs verified held shares; never a FLAT CSP-style BUY.
        entry_codes.append("CC_REQUIRES_HELD_SHARES")
    elif state == STATE_OPEN_SHARES and strat in _COVERED_CALL_IDS:
        # Bug fix 1 (Ren REN-6): dedicated cc_overlay entry path (never falls into share-ADD)
        tex = score_texture_0_100(
            inp,
            strategy_id="cc_overlay",
            held_shares=inp.held_shares,
            existing_short_calls=inp.existing_short_calls,
            proposed_strike=inp.proposed_strike,
            cost_basis=inp.cost_basis,
        )
        decision.score = int(round(tex.score))
        decision.score_components = {k: int(round(v)) for k, v in tex.components.items()}
        decision.grade = tex.grade
        decision.size_multiplier = tex.effective_size_multiplier
        if not tex.floor_passed:
            entry_codes.extend(tex.floor_reasons)
        elif tex.actionable:
            entry_action = ACTION_BUY
            entry_codes.append("CC_REPAIR_SETUP" if inp.is_repair else "CC_INCOME_SETUP")
        elif tex.grade == "C":
            entry_codes.append(CODE_GRADE_C_PAPER_ONLY)
        else:
            entry_codes.append(CODE_SCORE_BELOW_MIN)
    elif state == STATE_FLAT and strat in (_XSP_BPCS_IDS | _XSP_IC_IDS):
        # Bug fix 2 (Ren REN-6): XSP strategies bypass single-stock CSP gate & use XSP rubrics
        xsp_sid = "xsp_iron_condor" if strat in _XSP_IC_IDS else "xsp_bpcs"
        tex = score_texture_0_100(inp, strategy_id=xsp_sid)
        decision.score = int(round(tex.score))
        decision.score_components = {k: int(round(v)) for k, v in tex.components.items()}
        decision.grade = tex.grade
        decision.size_multiplier = tex.effective_size_multiplier
        if not tex.floor_passed:
            entry_codes.extend(tex.floor_reasons)
        elif tex.actionable:
            entry_action = ACTION_BUY
            entry_codes.append("XSP_IRON_CONDOR_SETUP" if xsp_sid == "xsp_iron_condor" else "XSP_BPCS_SETUP")
        elif tex.grade == "C":
            entry_codes.append(CODE_GRADE_C_PAPER_ONLY)
        else:
            entry_codes.append(CODE_SCORE_BELOW_MIN)
    elif state == STATE_FLAT:
        if cfg.use_calibrated_scoring:
            tex = score_texture_0_100(inp, strategy_id="wheel_csp")
            decision.score = int(round(tex.score))
            decision.score_components = {k: int(round(v)) for k, v in tex.components.items()}
            decision.grade = tex.grade
            decision.size_multiplier = tex.effective_size_multiplier
            if not tex.floor_passed:
                entry_codes.extend(tex.floor_reasons)
            elif tex.actionable:
                entry_action = ACTION_BUY
                entry_codes.append("CSP_SETUP")
            elif tex.grade == "C":
                entry_codes.append(CODE_GRADE_C_PAPER_ONLY)
            else:
                entry_codes.append(CODE_SCORE_BELOW_MIN)
        else:
            csp_gate = (
                regime != REGIME_RISK_OFF
                and flags["trend_ok"]
                and cfg.rsi_csp_min <= float(inp.rsi) <= cfg.rsi_csp_max
                and float(inp.adx) >= cfg.adx_min
                and inp.rs_up is True
                and float(inp.atr_pct) < cfg.atr_pct_max
                and float(inp.hv_ratio) <= cfg.hv_ratio_max
                and ivr is not None
                and ivr >= cfg.ivr_min
            )
            if csp_gate:
                entry_action = ACTION_BUY
                support = _num(inp.support)
                grade_a = (
                    support is not None and 0 <= (close - support) <= cfg.support_proximity_atr * atr
                )
                decision.grade = "A" if grade_a else "B"
                decision.size_multiplier = 1.0 if grade_a else 0.60
                entry_codes.append("CSP_SETUP")
            elif ivr is None:
                entry_codes.append("IVR_UNKNOWN")
    elif state in {STATE_OPEN_SHARES, STATE_OPEN_SHORT_PUT}:
        add_ok = (
            regime == REGIME_RISK_ON
            and flags["trend_ok"]
            and float(inp.adx) >= cfg.adx_min
            and inp.rs_up is True
            and float(inp.atr_pct) < cfg.atr_pct_max
            and float(inp.hv_ratio) <= cfg.hv_ratio_max
            and inp.at_or_above_cost is True
            and inp.added_within_5d is False
        )
        if state == STATE_OPEN_SHORT_PUT:
            add_ok = add_ok and inp.short_put_tested is False
        if add_ok:
            entry_action = ACTION_ADD
            entry_codes.append("ADD_SETUP")
        elif inp.at_or_above_cost is None or inp.added_within_5d is None:
            entry_codes.append("ADD_PRECONDITION_UNKNOWN")

    # PR G: Round 4 entry window validation when contract DTE/delta is provided
    if entry_action is not None and (cfg.require_round4_entry or inp.proposed_dte is not None or inp.proposed_delta is not None):
        r4_entry = check_round4_entry(
            inp.strategy_id,
            dte=_dte(inp.proposed_dte),
            abs_delta=inp.proposed_delta,
            vix=inp.vix,
            regime=regime,
            is_repair=bool(inp.is_repair),
        )
        decision.warnings.extend(w for w in r4_entry.warnings if w not in decision.warnings)
        if not r4_entry.allowed:
            entry_action = None
            entry_codes = list(r4_entry.reason_codes)

    decision.raw_entry_action = entry_action
    if entry_action is None:
        decision.action = ACTION_HOLD
        decision.reason_codes = entry_codes or ["NO_TRIGGER"]
        decision.reasons = ["No BUY/SELL/ADD/TRIM trigger on this confirmed close."]
        return decision

    # 4) Portfolio gates sit between TRIM and ADD/BUY.
    if gates_allowed is not True:
        decision.action = ACTION_HOLD
        decision.reason_codes = ["PORTFOLIO_GATES_BLOCKED"] + list(gate_reason_codes or [])
        decision.reasons = [f"{entry_action} setup present but portfolio gates block new risk (paper/watchlist)."]
        return decision

    decision.action = entry_action
    decision.reason_codes = entry_codes
    decision.reasons = [f"{entry_action} setup and all portfolio gates pass (advisory, manual only)."]
    return decision


def evaluate_calibrated_signal(
    inp: MtfSignalInput,
    *,
    gates_allowed: Optional[bool] = None,
    gate_reason_codes: Optional[List[str]] = None,
    allow_quick_partial_band: bool = False,
) -> SignalDecision:
    """Evaluate one ticker with Ren REN-6 0-100 calibrated texture scoring enabled."""
    cfg = SignalEngineConfig(
        use_calibrated_scoring=True,
        allow_quick_partial_band=allow_quick_partial_band,
    )
    return evaluate_signal(
        inp,
        gates_allowed=gates_allowed,
        gate_reason_codes=gate_reason_codes,
        config=cfg,
    )


__all__ = ["evaluate_signal", "evaluate_calibrated_signal", "rank_daily_candidates"]
