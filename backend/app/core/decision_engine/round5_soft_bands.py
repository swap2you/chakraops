# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR G: Quant Council Round 5 4/4 consensus soft bands & per-lot envelope tracking.

Implements round5-flexible-bands-synthesis.md:
- Hard gates remain strictly non-negotiable: $40K net-new-risk cap, $72K permanent
  cash reserve floor, $0 margin borrowing, reconciled holdings, event blackouts.
- Soft management bands (advisory):
  - 20-30% quick partial exit band (ROUND5_QUICK_PROFIT_20_30PCT)
  - 50% standard profit take (ROUND4_PROFIT_TAKE_50PCT)
  - 21-28 DTE soft review window (ROUND5_DTE_SOFT_REVIEW_BAND)
- Per-lot envelope tracking inside the $40K cap: supports scaling across N smaller
  child lots (e.g. up to 5 lots) and recording partial exits that free proportional
  capacity without ever raising the $40K cap or allowing margin borrowing.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

MAX_NET_NEW_RISK_CAP = 40_000.0
PERMANENT_CASH_FLOOR = 72_000.0

QUICK_PROFIT_MIN_PCT = 0.20
QUICK_PROFIT_MAX_PCT = 0.30
STANDARD_PROFIT_TAKE_PCT = 0.50
SOFT_DTE_REVIEW_MAX = 28
HARD_DTE_CHECKPOINT = 21

CODE_QUICK_PROFIT_20_30PCT = "ROUND5_QUICK_PROFIT_20_30PCT"
CODE_STANDARD_PROFIT_50PCT = "ROUND4_PROFIT_TAKE_50PCT"
CODE_DTE_SOFT_REVIEW_BAND = "ROUND5_DTE_SOFT_REVIEW_BAND"
CODE_ENVELOPE_CAP_EXCEEDED = "LOT_ENVELOPE_CAP_EXCEEDED"
CODE_MAX_LOTS_REACHED = "LOT_ENVELOPE_MAX_LOTS_REACHED"
CODE_MARGIN_FORBIDDEN = "MARGIN_BORROWING_FORBIDDEN"
CODE_HARD_GATES_REQUIRED = "HARD_GATES_NOT_PASSED"
CODE_NO_AUTO_AVERAGE_DOWN = "NO_AUTO_AVERAGE_DOWN"
CODE_CASH_FLOOR_BREACH = "CASH_FLOOR_72K_BREACH"
CODE_LOT_ID_DUPLICATE = "LOT_ID_DUPLICATE"
CODE_RESERVED_RISK_INVALID = "LOT_RESERVED_RISK_INVALID"


def _num(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


@dataclass(frozen=True)
class SoftBandExitEvaluation:
    """Advisory evaluation of Round 5 soft profit & DTE bands."""

    band: str  # "STANDARD_50PCT" | "QUICK_20_30PCT" | "HOLD" | "UNKNOWN"
    suggested_action: Optional[str]  # "TRIM" | None
    profit_captured_pct: Optional[float]
    reason_codes: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def evaluate_round5_soft_bands(
    *,
    original_credit: Optional[float],
    current_debit: Optional[float],
    dte: Optional[int] = None,
    allow_quick_partial: bool = True,
) -> SoftBandExitEvaluation:
    """Evaluate Round 5 soft profit bands (20-30% quick partial, 50% standard) + 21-28 DTE review."""
    orig = _num(original_credit)
    curr = _num(current_debit)
    if orig is None or orig <= 0 or curr is None or curr < 0:
        return SoftBandExitEvaluation(band="UNKNOWN", suggested_action=None, profit_captured_pct=None)

    profit_pct = round((orig - curr) / orig, 4)
    reasons: List[str] = []
    warnings: List[str] = []

    dte_num = _num(dte)
    if dte_num is not None and HARD_DTE_CHECKPOINT < int(dte_num) <= SOFT_DTE_REVIEW_MAX:
        warnings.append(CODE_DTE_SOFT_REVIEW_BAND)

    if profit_pct >= STANDARD_PROFIT_TAKE_PCT:
        reasons.append(CODE_STANDARD_PROFIT_50PCT)
        return SoftBandExitEvaluation(
            band="STANDARD_50PCT",
            suggested_action="TRIM",
            profit_captured_pct=profit_pct,
            reason_codes=reasons,
            warnings=warnings,
        )
    if allow_quick_partial and QUICK_PROFIT_MIN_PCT <= profit_pct <= QUICK_PROFIT_MAX_PCT:
        reasons.append(CODE_QUICK_PROFIT_20_30PCT)
        return SoftBandExitEvaluation(
            band="QUICK_20_30PCT",
            suggested_action="TRIM",
            profit_captured_pct=profit_pct,
            reason_codes=reasons,
            warnings=warnings,
        )
    if allow_quick_partial and QUICK_PROFIT_MAX_PCT < profit_pct < STANDARD_PROFIT_TAKE_PCT:
        warnings.append(CODE_QUICK_PROFIT_20_30PCT)
    return SoftBandExitEvaluation(
        band="HOLD",
        suggested_action=None,
        profit_captured_pct=profit_pct,
        reason_codes=reasons,
        warnings=warnings,
    )


@dataclass
class LotPosition:
    lot_id: str
    symbol: str
    strategy_id: str
    initial_max_loss: float
    entry_credit: float = 0.0
    remaining_fraction: float = 1.0  # 1.0 = full open; 0.0 = closed
    status: str = "OPEN"  # "OPEN" | "PARTIAL_CLOSED" | "CLOSED"
    realized_profit_pcts: List[float] = field(default_factory=list)

    @property
    def active_risk(self) -> float:
        return round(max(0.0, self.initial_max_loss * self.remaining_fraction), 2)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["active_risk"] = self.active_risk
        return d


@dataclass(frozen=True)
class LotCheckDecision:
    approved: bool
    remaining_envelope: float
    active_risk_total: float
    reason_codes: List[str] = field(default_factory=list)


class LotEnvelopeTracker:
    """Per-lot risk envelope tracker strictly bounded by the $40K net-new-risk cap."""

    def __init__(
        self,
        *,
        envelope_cap: float = MAX_NET_NEW_RISK_CAP,
        max_lots: int = 5,
        reserved_risk: float = 0.0,
    ) -> None:
        cap = _num(envelope_cap)
        if cap is None or cap <= 0:
            cap = 0.0
        # Hard invariant: envelope can NEVER exceed $40K net-new-risk cap
        self.envelope_cap: float = min(float(cap), MAX_NET_NEW_RISK_CAP)
        self.max_lots: int = max(1, int(max_lots))
        res_num = _num(reserved_risk)
        self._reserved_invalid: bool = res_num is None or res_num < 0.0
        self.reserved_risk: float = 0.0 if self._reserved_invalid else float(res_num)
        self._lots: Dict[str, LotPosition] = {}

    @property
    def open_lots(self) -> List[LotPosition]:
        return [lot for lot in self._lots.values() if lot.status != "CLOSED" and lot.remaining_fraction > 0]

    @property
    def active_risk_total(self) -> float:
        if self._reserved_invalid:
            return self.envelope_cap
        return round(self.reserved_risk + sum(lot.active_risk for lot in self.open_lots), 2)

    @property
    def remaining_envelope(self) -> float:
        return round(max(0.0, self.envelope_cap - self.active_risk_total), 2)

    def check_add_lot(
        self,
        lot_max_loss: float,
        *,
        symbol: str,
        hard_gates_passed: Any,
        margin_borrowed: Optional[float] = None,
        unencumbered_cash: Optional[float] = None,
        at_or_above_cost: Optional[bool] = None,
    ) -> LotCheckDecision:
        reasons: List[str] = []
        risk = _num(lot_max_loss)
        if self._reserved_invalid:
            reasons.append(CODE_RESERVED_RISK_INVALID)
        if hard_gates_passed is not True:
            reasons.append(CODE_HARD_GATES_REQUIRED)
        mb = _num(margin_borrowed)
        if mb is None or mb != 0.0:
            reasons.append(CODE_MARGIN_FORBIDDEN)
        if len(self.open_lots) >= self.max_lots:
            reasons.append(CODE_MAX_LOTS_REACHED)
        if risk is None or risk <= 0 or (self.active_risk_total + risk) > self.envelope_cap + 1e-6:
            reasons.append(CODE_ENVELOPE_CAP_EXCEEDED)
        sym_up = str(symbol or "").strip().upper()
        has_open_same_symbol = any(lot.symbol == sym_up for lot in self.open_lots)
        if has_open_same_symbol and at_or_above_cost is not True:
            reasons.append(CODE_NO_AUTO_AVERAGE_DOWN)
        uc = _num(unencumbered_cash)
        if uc is None or risk is None or (uc - risk) < PERMANENT_CASH_FLOOR - 1e-6:
            reasons.append(CODE_CASH_FLOOR_BREACH)
        return LotCheckDecision(
            approved=not reasons,
            remaining_envelope=self.remaining_envelope,
            active_risk_total=self.active_risk_total,
            reason_codes=reasons,
        )

    def open_lot(
        self,
        lot: LotPosition,
        *,
        hard_gates_passed: Any,
        margin_borrowed: Optional[float] = None,
        unencumbered_cash: Optional[float] = None,
        at_or_above_cost: Optional[bool] = None,
    ) -> LotCheckDecision:
        if not str(lot.lot_id or "").strip() or lot.lot_id in self._lots:
            return LotCheckDecision(
                approved=False,
                remaining_envelope=self.remaining_envelope,
                active_risk_total=self.active_risk_total,
                reason_codes=[CODE_LOT_ID_DUPLICATE],
            )
        check = self.check_add_lot(
            lot.initial_max_loss,
            symbol=lot.symbol,
            hard_gates_passed=hard_gates_passed,
            margin_borrowed=margin_borrowed,
            unencumbered_cash=unencumbered_cash,
            at_or_above_cost=at_or_above_cost,
        )
        if not check.approved:
            return check
        lot.symbol = lot.symbol.strip().upper()
        self._lots[lot.lot_id] = lot
        return LotCheckDecision(
            approved=True,
            remaining_envelope=self.remaining_envelope,
            active_risk_total=self.active_risk_total,
            reason_codes=[],
        )

    def record_partial_exit(
        self,
        lot_id: str,
        *,
        exit_fraction: float,
        realized_profit_pct: Optional[float] = None,
    ) -> Optional[LotPosition]:
        lot = self._lots.get(lot_id)
        if lot is None:
            return None
        frac = _num(exit_fraction)
        if frac is None or frac <= 0:
            return lot
        lot.remaining_fraction = round(max(0.0, lot.remaining_fraction - frac), 4)
        if realized_profit_pct is not None and _num(realized_profit_pct) is not None:
            lot.realized_profit_pcts.append(round(float(realized_profit_pct), 4))
        lot.status = "CLOSED" if lot.remaining_fraction <= 0.0 else "PARTIAL_CLOSED"
        return lot

    def snapshot(self) -> Dict[str, Any]:
        return {
            "envelope_cap": self.envelope_cap,
            "reserved_risk": self.reserved_risk,
            "active_risk_total": self.active_risk_total,
            "remaining_envelope": self.remaining_envelope,
            "open_lot_count": len(self.open_lots),
            "max_lots": self.max_lots,
            "lots": [lot.to_dict() for lot in self._lots.values()],
        }
