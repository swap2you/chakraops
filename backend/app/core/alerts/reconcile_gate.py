# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR D: Fail-closed reconcile-gated signal & alert pipeline.

Hard controls:
- Brokers remain hard read-only; no orders, no writes, manual execution only.
- Zero live network calls; pure deterministic evaluation over fixtures/snapshots.
- Every passing signal/alert carries an explicit honest PAPER / WATCHLIST label.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from app.core.broker.reconcile import FullReconcileReport, RECONCILE_SCHEMA_V2
from app.core.observability.rejection_analytics import summarize_rejections

CANONICAL_MODE_LABEL = "PAPER / WATCHLIST"
ALLOWED_HONEST_MODES = frozenset({"PAPER", "WATCHLIST", "PAPER / WATCHLIST"})

SHORT_PREMIUM_STRATEGIES = frozenset(
    {
        "CSP",
        "SHORT_PUT",
        "CREDIT_SPREAD",
        "PUT_CREDIT_SPREAD",
        "CALL_CREDIT_SPREAD",
        "IRON_CONDOR",
    }
)

# Machine-safe block codes aligned with rejection_analytics stages.
CODE_RECONCILE_MISSING = "RECONCILE_MISSING"
CODE_RECONCILE_SCHEMA_INVALID = "RECONCILE_SCHEMA_INVALID"
CODE_RECONCILE_STALE = "RECONCILE_STALE"
CODE_RECONCILE_NOT_OK = "RECONCILE_NOT_OK"
CODE_RECONCILE_COLLATERAL_UNVERIFIED = "RECONCILE_COLLATERAL_UNVERIFIED"
CODE_RISK_BUDGET = "RISK_BUDGET"
CODE_SECTOR_CAP = "SECTOR_CAP"

CODE_REGIME_UNKNOWN = "REGIME_UNKNOWN"
CODE_REGIME_RISK_OFF = "REGIME_RISK_OFF"
CODE_REGIME_VIX_UNVERIFIED = "REGIME_VIX_UNVERIFIED"
CODE_REGIME_VIX_BACKWARDATION = "REGIME_VIX_BACKWARDATION"

CODE_EVENT_CLEARANCE_UNVERIFIED = "EVENT_CLEARANCE_UNVERIFIED"
CODE_EVENT_TRAP_BLOCKED = "EVENT_TRAP_BLOCKED"
CODE_EARNINGS_WINDOW = "EARNINGS_WINDOW"
CODE_EX_DIVIDEND_WINDOW = "EX_DIVIDEND_WINDOW"

CODE_LIQUIDITY_UNVERIFIED = "LIQUIDITY_UNVERIFIED"
CODE_LIQUIDITY_INVALID_QUOTES = "LIQUIDITY_INVALID_QUOTES"
CODE_LIQUIDITY_SPREAD_TOO_WIDE = "LIQUIDITY_SPREAD_TOO_WIDE"
CODE_LIQUIDITY_LOW_OI = "LIQUIDITY_LOW_OI"

CODE_HONEST_LABEL_REQUIRED = "HONEST_LABEL_REQUIRED"
CODE_MANUAL_ONLY_REQUIRED = "MANUAL_ONLY_REQUIRED"
CODE_INVALIDATION_MISSING = "INVALIDATION_MISSING"


@dataclass(frozen=True)
class ReconcileGateConfig:
    """Configurable thresholds with safe fail-closed defaults."""

    max_reconcile_age_seconds: int = 900
    max_future_skew_seconds: int = 60
    max_single_equity_pct: float = 0.10
    max_tier1_etf_pct: float = 0.15
    max_sector_pct: float = 0.25
    max_vix_ratio: float = 1.0
    max_spread_pct_of_mid: float = 0.05
    max_spread_dollars: float = 0.10
    min_open_interest: int = 500
    require_manual_only: bool = True


@dataclass(frozen=True)
class MarketRegimeInput:
    """Standardized market regime input for pre-signal gating."""

    regime: Optional[str] = None
    vix: Optional[float] = None
    vix3m: Optional[float] = None
    vix_ratio: Optional[float] = None
    as_of: str = ""

    def resolved_vix_ratio(self) -> Optional[float]:
        if self.vix_ratio is not None:
            return float(self.vix_ratio)
        if self.vix is not None and self.vix3m is not None and float(self.vix3m) > 0.0:
            return float(self.vix) / float(self.vix3m)
        return None


@dataclass(frozen=True)
class EventClearanceInput:
    """Earnings & ex-dividend clearance record (fail-closed if UNVERIFIED)."""

    status: str = "UNVERIFIED"
    earnings_date: Optional[str] = None
    ex_dividend_date: Optional[str] = None
    notes: str = ""


@dataclass(frozen=True)
class OptionLiquidityInput:
    """Option contract quote liquidity inputs."""

    bid: Optional[float] = None
    ask: Optional[float] = None
    open_interest: Optional[int] = None


@dataclass
class SignalAlertCandidate:
    """Signal/alert candidate evaluated by the reconcile gate."""

    symbol: str
    strategy: str
    expiration: Optional[str] = None
    dte: Optional[int] = None
    strike: Optional[float] = None
    contracts: int = 1
    required_collateral: float = 0.0
    account_nav: Optional[float] = None
    is_tier1_etf: bool = False
    sector: str = ""
    existing_symbol_exposure: float = 0.0
    existing_sector_exposure: float = 0.0
    invalidation_level: Optional[str] = None
    mode_label: str = CANONICAL_MODE_LABEL
    manual_only: bool = True
    as_of: str = ""
    liquidity: Optional[OptionLiquidityInput] = None
    events: Optional[EventClearanceInput] = None
    setup_summary: str = ""
    credit_mid: Optional[float] = None

    def effective_collateral(self) -> float:
        if self.required_collateral and float(self.required_collateral) > 0.0:
            return float(self.required_collateral)
        if self.strike is not None and self.contracts > 0:
            strat = (self.strategy or "").strip().upper()
            if strat in {"CSP", "SHORT_PUT"}:
                return float(self.strike) * 100.0 * int(self.contracts)
        return max(0.0, float(self.required_collateral or 0.0))


@dataclass(frozen=True)
class GateBlockReason:
    """Structured block reason compatible with rejection_analytics."""

    code: str
    stage: str
    message: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ReconcileGateResult:
    """Deterministic pre-signal gate outcome. Never routes orders or mutates broker state."""

    passed: bool
    symbol: str
    strategy: str
    mode_label: str
    reasons: List[GateBlockReason] = field(default_factory=list)
    sizing_pct_nav: Optional[float] = None
    available_free_cash: Optional[float] = None
    vix_ratio: Optional[float] = None
    spread_dollars: Optional[float] = None
    spread_pct_of_mid: Optional[float] = None
    manual_only: bool = True
    trade_execution: bool = False
    broker_writes: bool = False

    @property
    def primary_reason_codes(self) -> List[str]:
        return [r.code for r in self.reasons]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "passed": bool(self.passed),
            "symbol": self.symbol,
            "strategy": self.strategy,
            "mode_label": self.mode_label,
            "reasons": [r.to_dict() for r in self.reasons],
            "primary_reason_codes": self.primary_reason_codes,
            "sizing_pct_nav": self.sizing_pct_nav,
            "available_free_cash": self.available_free_cash,
            "vix_ratio": self.vix_ratio,
            "spread_dollars": self.spread_dollars,
            "spread_pct_of_mid": self.spread_pct_of_mid,
            "manual_only": True,
            "trade_execution": False,
            "broker_writes": False,
        }

    def to_rejection_entry(self) -> Optional[Dict[str, Any]]:
        if self.passed or not self.reasons:
            return None
        return {
            "symbol": self.symbol,
            "code": self.reasons[0].code,
            "rule": self.reasons[0].code,
            "reason_code": self.reasons[0].code,
            "reason_codes": self.primary_reason_codes,
            "stage": self.reasons[0].stage,
            "messages": [r.message for r in self.reasons],
        }


def _parse_iso_utc(raw: Optional[str]) -> Optional[datetime]:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            return None
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _parse_iso_date(raw: Optional[str]) -> Optional[date]:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _extract_reconcile_dict(
    report: Optional[Union[FullReconcileReport, Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    if report is None:
        return None
    if isinstance(report, FullReconcileReport):
        return report.to_dict()
    if hasattr(report, "to_dict"):
        return report.to_dict()
    if isinstance(report, dict):
        return report
    return None


def _check_reconcile_and_sizing(
    candidate: SignalAlertCandidate,
    reconcile_report: Optional[Union[FullReconcileReport, Dict[str, Any]]],
    config: ReconcileGateConfig,
    now_utc: datetime,
) -> Tuple[List[GateBlockReason], Optional[float], Optional[float]]:
    reasons: List[GateBlockReason] = []
    available_free_cash: Optional[float] = None
    sizing_pct_nav: Optional[float] = None

    rec = _extract_reconcile_dict(reconcile_report)
    if rec is None:
        reasons.append(
            GateBlockReason(
                code=CODE_RECONCILE_MISSING,
                stage="PORTFOLIO",
                message="reconcile.v2 snapshot is missing; fail-closed.",
            )
        )
        return reasons, available_free_cash, sizing_pct_nav

    schema_version = str(rec.get("schema_version") or "").strip()
    if schema_version != RECONCILE_SCHEMA_V2:
        reasons.append(
            GateBlockReason(
                code=CODE_RECONCILE_SCHEMA_INVALID,
                stage="PORTFOLIO",
                message=f"Expected {RECONCILE_SCHEMA_V2} snapshot, got '{schema_version or 'MISSING'}'.",
            )
        )

    status = str(rec.get("status") or "").strip().upper()
    stale_flag = bool(rec.get("stale", True))
    empty_broker = bool(rec.get("empty_broker_response", False))
    errors = rec.get("errors") or []

    if stale_flag or status == "STALE":
        reasons.append(
            GateBlockReason(
                code=CODE_RECONCILE_STALE,
                stage="PORTFOLIO",
                message="Broker reconciliation snapshot is marked stale.",
            )
        )
    elif status != "OK" or empty_broker or errors:
        reasons.append(
            GateBlockReason(
                code=CODE_RECONCILE_NOT_OK,
                stage="PORTFOLIO",
                message=f"Reconciliation status is '{status or 'UNKNOWN'}' (errors={len(errors)}).",
            )
        )

    generated_dt = _parse_iso_utc(rec.get("generated_at"))
    if generated_dt is None:
        reasons.append(
            GateBlockReason(
                code=CODE_RECONCILE_STALE,
                stage="PORTFOLIO",
                message="Reconciliation generated_at timestamp is missing or timezone-naive.",
            )
        )
    else:
        age_seconds = (now_utc - generated_dt).total_seconds()
        if age_seconds < -float(config.max_future_skew_seconds):
            reasons.append(
                GateBlockReason(
                    code=CODE_RECONCILE_STALE,
                    stage="PORTFOLIO",
                    message="Reconciliation timestamp is in the future; fail-closed.",
                )
            )
        elif age_seconds > float(config.max_reconcile_age_seconds):
            reasons.append(
                GateBlockReason(
                    code=CODE_RECONCILE_STALE,
                    stage="PORTFOLIO",
                    message=(
                        f"Reconciliation snapshot is {int(age_seconds)}s old "
                        f"(max {config.max_reconcile_age_seconds}s)."
                    ),
                )
            )

    collateral = rec.get("collateral") if isinstance(rec.get("collateral"), dict) else {}
    collateral_status = str(collateral.get("status") or "UNKNOWN").strip().upper()
    avail_raw = collateral.get("available_cash")
    req_existing_raw = collateral.get("cash_secured_required", 0.0)

    if collateral_status != "OK" or avail_raw is None:
        reasons.append(
            GateBlockReason(
                code=CODE_RECONCILE_COLLATERAL_UNVERIFIED,
                stage="PORTFOLIO",
                message=f"Reconciled collateral status is '{collateral_status}' or available_cash missing.",
            )
        )
    else:
        available_cash = float(avail_raw)
        existing_req = float(req_existing_raw or 0.0)
        available_free_cash = max(0.0, available_cash - existing_req)
        needed = candidate.effective_collateral()
        if needed <= 0.0:
            reasons.append(
                GateBlockReason(
                    code=CODE_RISK_BUDGET,
                    stage="PORTFOLIO",
                    message="Candidate required_collateral must be positive for cash-only sizing.",
                )
            )
        elif needed > available_free_cash + 1e-6:
            reasons.append(
                GateBlockReason(
                    code=CODE_RISK_BUDGET,
                    stage="PORTFOLIO",
                    message=(
                        f"Required collateral ${needed:,.2f} exceeds settled free cash "
                        f"${available_free_cash:,.2f} ($0 margin borrowing allowed)."
                    ),
                )
            )

    nav = candidate.account_nav
    needed = candidate.effective_collateral()
    if nav is None or float(nav) <= 0.0:
        reasons.append(
            GateBlockReason(
                code=CODE_RISK_BUDGET,
                stage="PORTFOLIO",
                message="Account NAV is missing or non-positive; cannot verify sizing caps.",
            )
        )
    else:
        nav_f = float(nav)
        sizing_pct_nav = (needed / nav_f) if needed > 0.0 else 0.0
        total_symbol_exposure = float(candidate.existing_symbol_exposure or 0.0) + needed
        symbol_cap = config.max_tier1_etf_pct if candidate.is_tier1_etf else config.max_single_equity_pct
        if total_symbol_exposure / nav_f > symbol_cap + 1e-9:
            cap_label = "Tier-1 ETF" if candidate.is_tier1_etf else "single equity"
            reasons.append(
                GateBlockReason(
                    code=CODE_RISK_BUDGET,
                    stage="PORTFOLIO",
                    message=(
                        f"Symbol exposure {total_symbol_exposure / nav_f:.1%} exceeds "
                        f"{cap_label} cap ({symbol_cap:.0%} of NAV)."
                    ),
                )
            )
        total_sector_exposure = float(candidate.existing_sector_exposure or 0.0) + needed
        if total_sector_exposure / nav_f > config.max_sector_pct + 1e-9:
            reasons.append(
                GateBlockReason(
                    code=CODE_SECTOR_CAP,
                    stage="PORTFOLIO",
                    message=(
                        f"Sector exposure {total_sector_exposure / nav_f:.1%} exceeds "
                        f"sector cap ({config.max_sector_pct:.0%} of NAV)."
                    ),
                )
            )

    return reasons, available_free_cash, sizing_pct_nav


def _check_market_regime(
    candidate: SignalAlertCandidate,
    market_regime: Optional[MarketRegimeInput],
    config: ReconcileGateConfig,
) -> Tuple[List[GateBlockReason], Optional[float]]:
    reasons: List[GateBlockReason] = []
    if market_regime is None:
        reasons.append(
            GateBlockReason(
                code=CODE_REGIME_UNKNOWN,
                stage="REGIME",
                message="Market regime input is missing; fail-closed.",
            )
        )
        return reasons, None

    regime_val = str(market_regime.regime or "").strip().upper()
    vix_ratio = market_regime.resolved_vix_ratio()
    if regime_val not in {"RISK_ON", "NEUTRAL", "RISK_OFF"}:
        reasons.append(
            GateBlockReason(
                code=CODE_REGIME_UNKNOWN,
                stage="REGIME",
                message=f"Market regime is '{regime_val or 'MISSING'}'; fail-closed.",
            )
        )
        return reasons, vix_ratio

    is_short_premium = (candidate.strategy or "").strip().upper() in SHORT_PREMIUM_STRATEGIES
    if is_short_premium:
        if regime_val == "RISK_OFF":
            reasons.append(
                GateBlockReason(
                    code=CODE_REGIME_RISK_OFF,
                    stage="REGIME",
                    message="Market regime is RISK_OFF; new short-premium signals are blocked.",
                )
            )
        if vix_ratio is None:
            reasons.append(
                GateBlockReason(
                    code=CODE_REGIME_VIX_UNVERIFIED,
                    stage="REGIME",
                    message="VIX/VIX3M ratio is missing for short-premium gate; fail-closed.",
                )
            )
        elif vix_ratio >= float(config.max_vix_ratio):
            reasons.append(
                GateBlockReason(
                    code=CODE_REGIME_VIX_BACKWARDATION,
                    stage="REGIME",
                    message=(
                        f"VIX/VIX3M ratio {vix_ratio:.2f} >= {config.max_vix_ratio:.2f} "
                        "(term-structure backwardation blocks new short premium)."
                    ),
                )
            )

    return reasons, vix_ratio


def _check_event_clearance(candidate: SignalAlertCandidate) -> List[GateBlockReason]:
    reasons: List[GateBlockReason] = []
    events = candidate.events
    if events is None:
        reasons.append(
            GateBlockReason(
                code=CODE_EVENT_CLEARANCE_UNVERIFIED,
                stage="ENVIRONMENT",
                message="Event/earnings clearance is missing; fail-closed.",
            )
        )
        return reasons

    status = str(events.status or "").strip().upper()
    if status == "BLOCKED":
        reasons.append(
            GateBlockReason(
                code=CODE_EVENT_TRAP_BLOCKED,
                stage="ENVIRONMENT",
                message=events.notes or "Event clearance explicitly marked BLOCKED.",
            )
        )
    elif status != "CLEAR":
        reasons.append(
            GateBlockReason(
                code=CODE_EVENT_CLEARANCE_UNVERIFIED,
                stage="ENVIRONMENT",
                message=f"Event clearance status is '{status or 'UNVERIFIED'}'; fail-closed.",
            )
        )

    exp_date = _parse_iso_date(candidate.expiration)
    as_of_date = _parse_iso_date(candidate.as_of)

    if exp_date is not None:
        earnings_dt = _parse_iso_date(events.earnings_date)
        if earnings_dt is not None:
            in_window = earnings_dt <= exp_date and (as_of_date is None or earnings_dt >= as_of_date)
            if in_window:
                reasons.append(
                    GateBlockReason(
                        code=CODE_EARNINGS_WINDOW,
                        stage="ENVIRONMENT",
                        message=(
                            f"Earnings date {earnings_dt.isoformat()} falls inside option "
                            f"expiration window (exp {exp_date.isoformat()})."
                        ),
                    )
                )

        ex_div_dt = _parse_iso_date(events.ex_dividend_date)
        if ex_div_dt is not None:
            in_window = ex_div_dt <= exp_date and (as_of_date is None or ex_div_dt >= as_of_date)
            if in_window:
                reasons.append(
                    GateBlockReason(
                        code=CODE_EX_DIVIDEND_WINDOW,
                        stage="ENVIRONMENT",
                        message=(
                            f"Ex-dividend date {ex_div_dt.isoformat()} falls inside option "
                            f"expiration window (exp {exp_date.isoformat()})."
                        ),
                    )
                )

    return reasons


def _check_liquidity(
    candidate: SignalAlertCandidate,
    config: ReconcileGateConfig,
) -> Tuple[List[GateBlockReason], Optional[float], Optional[float]]:
    reasons: List[GateBlockReason] = []
    liq = candidate.liquidity
    if liq is None:
        reasons.append(
            GateBlockReason(
                code=CODE_LIQUIDITY_UNVERIFIED,
                stage="SELECTION",
                message="Option liquidity quotes (bid/ask/OI) are missing; fail-closed.",
            )
        )
        return reasons, None, None

    spread_dollars: Optional[float] = None
    spread_pct: Optional[float] = None
    if liq.bid is None or liq.ask is None or float(liq.bid) <= 0.0 or float(liq.ask) <= float(liq.bid):
        reasons.append(
            GateBlockReason(
                code=CODE_LIQUIDITY_INVALID_QUOTES,
                stage="SELECTION",
                message=f"Invalid quotes: bid={liq.bid}, ask={liq.ask} (require bid > 0 and ask > bid).",
            )
        )
    else:
        bid_f = float(liq.bid)
        ask_f = float(liq.ask)
        mid = (bid_f + ask_f) / 2.0
        spread_dollars = round(ask_f - bid_f, 6)
        spread_pct = spread_dollars / mid if mid > 0.0 else None
        max_allowed = min(float(config.max_spread_pct_of_mid) * mid, float(config.max_spread_dollars))
        if spread_dollars > max_allowed + 1e-9:
            reasons.append(
                GateBlockReason(
                    code=CODE_LIQUIDITY_SPREAD_TOO_WIDE,
                    stage="SELECTION",
                    message=(
                        f"Bid-ask spread ${spread_dollars:.2f} ({(spread_pct or 0.0):.1%} of mid) "
                        f"exceeds limit ${max_allowed:.2f}."
                    ),
                )
            )

    if liq.open_interest is None or int(liq.open_interest) < int(config.min_open_interest):
        reasons.append(
            GateBlockReason(
                code=CODE_LIQUIDITY_LOW_OI,
                stage="SELECTION",
                message=(
                    f"Open interest {liq.open_interest} is below minimum {config.min_open_interest}."
                ),
            )
        )

    return reasons, spread_dollars, spread_pct


def _check_honest_label_and_invalidation(
    candidate: SignalAlertCandidate,
    config: ReconcileGateConfig,
) -> List[GateBlockReason]:
    reasons: List[GateBlockReason] = []
    mode_norm = str(candidate.mode_label or "").strip().upper()
    if mode_norm not in ALLOWED_HONEST_MODES:
        reasons.append(
            GateBlockReason(
                code=CODE_HONEST_LABEL_REQUIRED,
                stage="SELECTION",
                message=(
                    f"Mode label '{candidate.mode_label}' is not permitted; "
                    f"must be one of {sorted(ALLOWED_HONEST_MODES)}."
                ),
            )
        )
    if config.require_manual_only and not candidate.manual_only:
        reasons.append(
            GateBlockReason(
                code=CODE_MANUAL_ONLY_REQUIRED,
                stage="SELECTION",
                message="Automated execution is disabled; candidate must be manual_only=True.",
            )
        )
    if not str(candidate.invalidation_level or "").strip():
        reasons.append(
            GateBlockReason(
                code=CODE_INVALIDATION_MISSING,
                stage="SELECTION",
                message="Explicit invalidation level and exit/roll trigger are required.",
            )
        )
    return reasons


def evaluate_reconcile_gate(
    candidate: SignalAlertCandidate,
    reconcile_report: Optional[Union[FullReconcileReport, Dict[str, Any]]],
    market_regime: Optional[MarketRegimeInput],
    *,
    config: Optional[ReconcileGateConfig] = None,
    now_utc: Optional[datetime] = None,
) -> ReconcileGateResult:
    """Evaluate all fail-closed pre-signal gates before any alert can be emitted."""
    cfg = config or ReconcileGateConfig()
    now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    symbol = (candidate.symbol or "").strip().upper() or "UNKNOWN"
    strategy = (candidate.strategy or "").strip().upper() or "UNKNOWN"
    mode_label = (candidate.mode_label or "").strip().upper() or "UNSPECIFIED"

    reasons: List[GateBlockReason] = []
    rec_reasons, free_cash, sizing_pct = _check_reconcile_and_sizing(
        candidate, reconcile_report, cfg, now
    )
    reasons.extend(rec_reasons)

    reg_reasons, vix_ratio = _check_market_regime(candidate, market_regime, cfg)
    reasons.extend(reg_reasons)

    reasons.extend(_check_event_clearance(candidate))

    liq_reasons, spread_dollars, spread_pct = _check_liquidity(candidate, cfg)
    reasons.extend(liq_reasons)

    reasons.extend(_check_honest_label_and_invalidation(candidate, cfg))

    return ReconcileGateResult(
        passed=len(reasons) == 0,
        symbol=symbol,
        strategy=strategy,
        mode_label=mode_label,
        reasons=reasons,
        sizing_pct_nav=sizing_pct,
        available_free_cash=free_cash,
        vix_ratio=vix_ratio,
        spread_dollars=spread_dollars,
        spread_pct_of_mid=spread_pct,
        manual_only=True,
        trade_execution=False,
        broker_writes=False,
    )


def gate_results_to_rejection_summary(
    results: Sequence[ReconcileGateResult],
    *,
    as_of: str = "",
) -> Dict[str, Any]:
    """Convert reconcile-gate results into a standard rejection_analytics summary."""
    exclusions: List[Dict[str, Any]] = []
    selected_signals: List[Dict[str, Any]] = []
    for res in results:
        if res.passed:
            selected_signals.append({"symbol": res.symbol, "strategy": res.strategy})
        else:
            entry = res.to_rejection_entry()
            if entry is not None:
                exclusions.append(entry)

    snapshot = {
        "as_of": as_of,
        "stats": {"symbols_evaluated": len(results)},
        "selected_signals": selected_signals,
        "exclusions": exclusions,
    }
    return summarize_rejections(snapshot)


def format_alert_card(
    candidate: SignalAlertCandidate,
    gate_result: ReconcileGateResult,
) -> str:
    """Format a dyslexia-friendly structured markdown alert card (formats only; sends nothing).

    Raises ValueError if gate_result did not pass, preventing blocked signals from
    ever being formatted as actionable alerts.
    """
    if not gate_result.passed:
        codes = ", ".join(gate_result.primary_reason_codes) or "UNKNOWN"
        raise ValueError(f"Cannot format alert card for blocked candidate {gate_result.symbol}: {codes}")

    symbol = gate_result.symbol
    strategy = gate_result.strategy
    mode = gate_result.mode_label
    strike_str = f"${candidate.strike:,.2f}" if candidate.strike is not None else "N/A"
    exp_str = candidate.expiration or "N/A"
    dte_str = f"{candidate.dte} DTE" if candidate.dte is not None else "N/A"
    collateral = candidate.effective_collateral()
    sizing_str = (
        f"{gate_result.sizing_pct_nav:.1%} of NAV (${collateral:,.0f} cash-secured)"
        if gate_result.sizing_pct_nav is not None
        else f"${collateral:,.0f} cash-secured"
    )
    spread_str = (
        f"${gate_result.spread_dollars:.2f} ({(gate_result.spread_pct_of_mid or 0.0):.1%} of mid)"
        if gate_result.spread_dollars is not None
        else "Verified"
    )
    oi_str = (
        f"{candidate.liquidity.open_interest:,}"
        if candidate.liquidity and candidate.liquidity.open_interest is not None
        else "Verified"
    )
    vix_str = f"{gate_result.vix_ratio:.2f}" if gate_result.vix_ratio is not None else "N/A"

    event_status = "CLEAR"
    if candidate.events is not None:
        parts = [candidate.events.status.upper()]
        if candidate.events.earnings_date:
            parts.append(f"Next earnings: {candidate.events.earnings_date}")
        if candidate.events.ex_dividend_date:
            parts.append(f"Ex-div: {candidate.events.ex_dividend_date}")
        event_status = " · ".join(parts)

    lines = [
        f"**[{mode}] — Manual Execution Only**",
        "",
        f"**📌 {symbol} · {strategy}**",
        f"- **Setup:** {candidate.setup_summary or f'{strategy} candidate passed all reconcile gates'}",
        f"- **Expiry / DTE:** {exp_str} ({dte_str}) · **Strike:** {strike_str}",
        "",
        "**💰 Sizing & Liquidity (Cash-Only · $0 Margin)**",
        f"- **Sizing:** {sizing_str}",
        f"- **Liquidity:** Spread {spread_str} · OI {oi_str}",
        "",
        "**🛡️ Risk & Invalidation**",
        f"- **Invalidation:** {candidate.invalidation_level}",
        f"- **Regime:** VIX/VIX3M {vix_str} · Reconcile v2 OK",
        "",
        "**✅ Event Clearance**",
        f"- **Status:** {event_status}",
    ]
    return "\n".join(lines)
