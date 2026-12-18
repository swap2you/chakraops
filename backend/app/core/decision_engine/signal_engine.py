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


_COVERED_CALL_IDS = frozenset({"cc_overlay", "covered_call_overlay", "cc", "covered_call"})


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

    # 2) SELL (risk signal wins)
    if has_position:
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
        if trim_codes:
            decision.action = ACTION_TRIM
            decision.reason_codes = trim_codes
            decision.reasons = [f"{c}: partial reduction / profit management." for c in trim_codes]
            return decision

    # 5/6) Entry setups
    entry_action: Optional[str] = None
    entry_codes: List[str] = []
    ivr = _num(inp.iv_rank)
    strat = str(inp.strategy_id or "").strip().lower()
    if state == STATE_FLAT and strat in _COVERED_CALL_IDS:
        # Covered-call overlay needs verified held shares; never a FLAT CSP-style BUY.
        entry_codes.append("CC_REQUIRES_HELD_SHARES")
    elif state == STATE_FLAT:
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
