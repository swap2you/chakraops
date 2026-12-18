# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR E: Multi-strategy registry for ChakraOps sleeves (fail-closed, paper-only).

Hard controls:
- Brokers remain hard read-only; ``orders_enabled`` is always False.
- Every strategy is ``paper_only=True`` by default (fail-closed).
- ORATS is the sole options data authority (``data_authority="ORATS"``).
- Zero live network calls; pure deterministic lookups over in-memory metadata.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Any, Dict, FrozenSet, List, Mapping, Optional

REGIME_RISK_ON = "RISK_ON"
REGIME_CAUTION = "CAUTION"
REGIME_RISK_OFF = "RISK_OFF"
KNOWN_REGIMES = frozenset({REGIME_RISK_ON, REGIME_CAUTION, REGIME_RISK_OFF})

NEW_RISK_ACTIONS = frozenset({"BUY", "ADD", "OPEN", "SELL_TO_OPEN"})
DEFENSIVE_ACTIONS = frozenset({"SELL", "TRIM", "CLOSE", "BUY_TO_CLOSE", "ROLL", "MANAGE"})

STRATEGY_WHEEL_CSP = "wheel_csp"
STRATEGY_COVERED_CALL_OVERLAY = "covered_call_overlay"
STRATEGY_XSP_VERTICAL_CREDIT_SPREAD = "xsp_vertical_credit_spread"
STRATEGY_XSP_IRON_CONDOR = "xsp_iron_condor"
STRATEGY_MOMENTUM_EQUITY = "momentum_equity"

# Aliases used by PR D candidates / legacy decision engine ids.
_STRATEGY_ALIASES: Mapping[str, str] = {
    "csp": STRATEGY_WHEEL_CSP,
    "short_put": STRATEGY_WHEEL_CSP,
    "wheel": STRATEGY_WHEEL_CSP,
    "cc": STRATEGY_COVERED_CALL_OVERLAY,
    "covered_call": STRATEGY_COVERED_CALL_OVERLAY,
    "credit_spread": STRATEGY_XSP_VERTICAL_CREDIT_SPREAD,
    "put_credit_spread": STRATEGY_XSP_VERTICAL_CREDIT_SPREAD,
    "call_credit_spread": STRATEGY_XSP_VERTICAL_CREDIT_SPREAD,
    "iron_condor": STRATEGY_XSP_IRON_CONDOR,
    "share_buy": STRATEGY_MOMENTUM_EQUITY,
    # PR F: Track 05 shortlist ids agreed by Ren & Kai (aliases only; registry entries unchanged).
    "cc_overlay": STRATEGY_COVERED_CALL_OVERLAY,
    "xsp_bpcs": STRATEGY_XSP_VERTICAL_CREDIT_SPREAD,
    "xsp_bull_put_spread": STRATEGY_XSP_VERTICAL_CREDIT_SPREAD,
}

CODE_STRATEGY_UNKNOWN = "STRATEGY_UNKNOWN"
CODE_STRATEGY_ACTION_UNKNOWN = "STRATEGY_ACTION_UNKNOWN"
CODE_STRATEGY_LEVEL3_UNVERIFIED = "STRATEGY_LEVEL3_UNVERIFIED"
CODE_STRATEGY_ORDERS_DISABLED = "STRATEGY_ORDERS_DISABLED"
CODE_REGIME_UNKNOWN = "REGIME_UNKNOWN"
CODE_REGIME_RISK_OFF = "REGIME_RISK_OFF"
CODE_REGIME_NOT_ALLOWED = "REGIME_NOT_ALLOWED"
CODE_REGIME_VIX_UNVERIFIED = "REGIME_VIX_UNVERIFIED"
CODE_REGIME_VIX_BACKWARDATION = "REGIME_VIX_BACKWARDATION"
CODE_REGIME_TREND_UNVERIFIED = "REGIME_TREND_UNVERIFIED"
CODE_REGIME_SPY_BELOW_EMA200 = "REGIME_SPY_BELOW_EMA200"


@dataclass(frozen=True)
class StrategyDefinition:
    """Typed, immutable metadata for one ChakraOps strategy sleeve."""

    strategy_id: str
    sleeve_type: str
    robinhood_level_required: int
    requires_level3_verified: bool
    allowed_regimes: FrozenSet[str]
    max_sleeve_nav_pct: float
    paper_only: bool = True
    orders_enabled: bool = False
    data_authority: str = "ORATS"
    defensive_in_risk_off: bool = False
    deploys_new_cash: bool = True

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["allowed_regimes"] = sorted(self.allowed_regimes)
        return data


def _enforced(defn: StrategyDefinition) -> StrategyDefinition:
    """Hard read-only enforcement: never allow orders or non-paper defaults."""
    return replace(defn, paper_only=True, orders_enabled=False, data_authority="ORATS")


_REGISTRY: Dict[str, StrategyDefinition] = {
    d.strategy_id: _enforced(d)
    for d in (
        StrategyDefinition(
            strategy_id=STRATEGY_WHEEL_CSP,
            sleeve_type="CASH_SECURED_PUT",
            robinhood_level_required=2,
            requires_level3_verified=False,
            allowed_regimes=frozenset({REGIME_RISK_ON, REGIME_CAUTION}),
            max_sleeve_nav_pct=40_000.0 / 180_000.0,
        ),
        StrategyDefinition(
            strategy_id=STRATEGY_COVERED_CALL_OVERLAY,
            sleeve_type="COVERED_CALL",
            robinhood_level_required=2,
            requires_level3_verified=False,
            allowed_regimes=frozenset({REGIME_RISK_ON, REGIME_CAUTION, REGIME_RISK_OFF}),
            max_sleeve_nav_pct=50_000.0 / 180_000.0,
            defensive_in_risk_off=True,
            deploys_new_cash=False,
        ),
        StrategyDefinition(
            strategy_id=STRATEGY_XSP_VERTICAL_CREDIT_SPREAD,
            sleeve_type="DEFINED_RISK_SPREAD",
            robinhood_level_required=3,
            requires_level3_verified=True,
            allowed_regimes=frozenset({REGIME_RISK_ON, REGIME_CAUTION}),
            max_sleeve_nav_pct=9_000.0 / 180_000.0,
        ),
        StrategyDefinition(
            strategy_id=STRATEGY_XSP_IRON_CONDOR,
            sleeve_type="DEFINED_RISK_SPREAD",
            robinhood_level_required=3,
            requires_level3_verified=True,
            allowed_regimes=frozenset({REGIME_RISK_ON}),
            max_sleeve_nav_pct=9_000.0 / 180_000.0,
        ),
        StrategyDefinition(
            strategy_id=STRATEGY_MOMENTUM_EQUITY,
            sleeve_type="EQUITY_MOMENTUM",
            robinhood_level_required=0,
            requires_level3_verified=False,
            allowed_regimes=frozenset({REGIME_RISK_ON}),
            max_sleeve_nav_pct=9_000.0 / 180_000.0,
        ),
    )
}


@dataclass(frozen=True)
class EligibilityReason:
    code: str
    stage: str
    message: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class StrategyEligibility:
    """Fail-closed eligibility verdict. Never authorizes order placement."""

    strategy_id: str
    action: str
    eligible: bool
    effective_regime: str
    reasons: List[EligibilityReason]
    paper_only: bool = True
    orders_enabled: bool = False
    mode_label: str = "PAPER / WATCHLIST"

    @property
    def reason_codes(self) -> List[str]:
        return [r.code for r in self.reasons]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "action": self.action,
            "eligible": bool(self.eligible),
            "effective_regime": self.effective_regime,
            "reasons": [r.to_dict() for r in self.reasons],
            "reason_codes": self.reason_codes,
            "paper_only": True,
            "orders_enabled": False,
            "mode_label": self.mode_label,
        }


def normalize_strategy_id(strategy_id: Optional[str]) -> str:
    raw = str(strategy_id or "").strip().lower()
    if raw in _REGISTRY:
        return raw
    return _STRATEGY_ALIASES.get(raw, raw)


def list_strategies() -> List[StrategyDefinition]:
    return [_REGISTRY[k] for k in sorted(_REGISTRY)]


def get_strategy(strategy_id: Optional[str]) -> Optional[StrategyDefinition]:
    """Fail-closed lookup: unknown ids return None (never a permissive default)."""
    return _REGISTRY.get(normalize_strategy_id(strategy_id))


def resolve_effective_regime(
    regime: Optional[str],
    vix_ratio: Optional[float] = None,
    spy_above_ema200: Optional[bool] = None,
    *,
    max_vix_ratio: float = 1.0,
) -> str:
    """Downgrade to RISK_OFF on VIX/VIX3M >= 1.0 or SPY < EMA200; UNKNOWN if label unknown."""
    label = str(regime or "").strip().upper()
    if label not in KNOWN_REGIMES:
        return "UNKNOWN"
    if vix_ratio is not None and float(vix_ratio) >= float(max_vix_ratio):
        return REGIME_RISK_OFF
    if spy_above_ema200 is False:
        return REGIME_RISK_OFF
    return label


def is_strategy_eligible(
    strategy_id: Optional[str],
    regime: Optional[str],
    *,
    action: str = "OPEN",
    level3_verified: bool = False,
    vix_ratio: Optional[float] = None,
    spy_above_ema200: Optional[bool] = None,
    request_orders: bool = False,
) -> StrategyEligibility:
    """Fail-closed eligibility check for a strategy / action / regime combination.

    - Unknown strategy, unknown action, or unknown regime -> blocked.
    - Level 3 strategies blocked unless ``level3_verified`` is True.
    - New-risk actions blocked in RISK_OFF (label, VIX/VIX3M >= 1.0, or SPY < EMA200),
      and when VIX ratio / SPY trend are unverified.
    - Defensive actions (SELL/TRIM/...) and covered_call_overlay management stay
      allowed in RISK_OFF.
    - ``request_orders=True`` is always blocked (hard read-only).
    """
    sid = normalize_strategy_id(strategy_id)
    act = str(action or "").strip().upper()
    reasons: List[EligibilityReason] = []
    defn = _REGISTRY.get(sid)

    if defn is None:
        reasons.append(
            EligibilityReason(CODE_STRATEGY_UNKNOWN, "SELECTION", f"Strategy '{sid or 'MISSING'}' is not registered.")
        )
    if act not in NEW_RISK_ACTIONS and act not in DEFENSIVE_ACTIONS:
        reasons.append(
            EligibilityReason(CODE_STRATEGY_ACTION_UNKNOWN, "SELECTION", f"Action '{act or 'MISSING'}' is unknown.")
        )
    if request_orders:
        reasons.append(
            EligibilityReason(CODE_STRATEGY_ORDERS_DISABLED, "SELECTION", "Order placement is disabled (hard read-only).")
        )

    label = str(regime or "").strip().upper()
    effective = resolve_effective_regime(regime, vix_ratio, spy_above_ema200)
    if defn is None or reasons:
        return StrategyEligibility(sid or "UNKNOWN", act or "UNKNOWN", False, effective, reasons)

    is_defensive_action = act in DEFENSIVE_ACTIONS

    if defn.requires_level3_verified and not bool(level3_verified) and not is_defensive_action:
        reasons.append(
            EligibilityReason(
                CODE_STRATEGY_LEVEL3_UNVERIFIED,
                "SELECTION",
                f"{sid} requires verified Robinhood Level 3 (spreads); not verified.",
            )
        )

    if is_defensive_action:
        return StrategyEligibility(sid, act, len(reasons) == 0, effective, reasons)

    if label not in KNOWN_REGIMES:
        reasons.append(
            EligibilityReason(CODE_REGIME_UNKNOWN, "REGIME", f"Market regime '{label or 'MISSING'}'; fail-closed.")
        )
        return StrategyEligibility(sid, act, False, effective, reasons)

    if defn.defensive_in_risk_off:
        # Covered-call overlay on already-held shares is defensive income management.
        return StrategyEligibility(sid, act, len(reasons) == 0, effective, reasons)

    if vix_ratio is None:
        reasons.append(EligibilityReason(CODE_REGIME_VIX_UNVERIFIED, "REGIME", "VIX/VIX3M ratio missing; fail-closed."))
    elif float(vix_ratio) >= 1.0:
        reasons.append(
            EligibilityReason(
                CODE_REGIME_VIX_BACKWARDATION,
                "REGIME",
                f"VIX/VIX3M {float(vix_ratio):.2f} >= 1.00 blocks new risk.",
            )
        )
    if spy_above_ema200 is None:
        reasons.append(
            EligibilityReason(CODE_REGIME_TREND_UNVERIFIED, "REGIME", "SPY vs EMA200 unverified; fail-closed.")
        )
    elif spy_above_ema200 is False:
        reasons.append(EligibilityReason(CODE_REGIME_SPY_BELOW_EMA200, "REGIME", "SPY below EMA200 blocks new risk."))
    if label == REGIME_RISK_OFF:
        reasons.append(EligibilityReason(CODE_REGIME_RISK_OFF, "REGIME", "Market regime is RISK_OFF; new risk blocked."))
    elif label not in defn.allowed_regimes:
        reasons.append(
            EligibilityReason(
                CODE_REGIME_NOT_ALLOWED,
                "REGIME",
                f"{sid} is not allowed in {label} (allowed: {', '.join(sorted(defn.allowed_regimes))}).",
            )
        )

    return StrategyEligibility(sid, act, len(reasons) == 0, effective, reasons)
