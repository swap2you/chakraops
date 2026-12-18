# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR E: Shared collateral & capital allocator across ChakraOps strategy sleeves.

Models the corrected account: ~$180K NAV = ~$50K existing stocks + ~$130K cash sleeve.

Binding rules (strictest gate wins):
- Total deployed <= 50% NAV ($90K). With $50K stocks held, net new risk <= $40K.
- Permanent cash / T-bill reserve floor = 40% NAV ($72K); never deployed.
- $0 margin borrowing / $0 margin interest.
- Staged cash tranches T1 $18K / T2 $20K / T3 $20K with explicit release gates.
- Single name <= 10% NAV (broad ETFs SPY/QQQ/IWM <= 15%), single sector <= 25% NAV.
- Existing stock notional + open CSP/spread collateral + proposed collateral are
  summed atomically, each commitment counted exactly once (zero double-counting).

Fail-closed: missing/stale/unreconciled reconcile.v2, unreconciled holdings, or
unknown settled cash blocks all new allocations.

Hard controls: read-only, paper-only, manual execution only, zero network calls.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from app.core.alerts.reconcile_gate import (
    CODE_RECONCILE_COLLATERAL_UNVERIFIED,
    CODE_RECONCILE_MISSING,
    CODE_RECONCILE_NOT_OK,
    CODE_RECONCILE_SCHEMA_INVALID,
    CODE_RECONCILE_STALE,
    GateBlockReason,
    MarketRegimeInput,
    ReconcileGateConfig,
    ReconcileGateResult,
    SignalAlertCandidate,
    _check_reconcile_and_sizing,
    _extract_reconcile_dict,
    evaluate_reconcile_gate,
)
from app.core.broker.reconcile import CLASS_MATCH, FullReconcileReport
from app.core.decision_engine.strategy_registry import (
    DEFENSIVE_ACTIONS,
    get_strategy,
    is_strategy_eligible,
    normalize_strategy_id,
)
from app.core.observability.rejection_analytics import summarize_rejections

CANONICAL_MODE_LABEL = "PAPER / WATCHLIST"
BROAD_ETFS = frozenset({"SPY", "QQQ", "IWM"})
# Ledger rows that represent already-held stock lots (already inside
# ``existing_stock_market_value``); they count toward name/sector caps but are
# never added again to deployed capital.
EXISTING_STOCK_IDS = frozenset({"existing_stock", "stock", "shares", "held_stock"})

CODE_HOLDINGS_UNRECONCILED = "HOLDINGS_UNRECONCILED"
CODE_SETTLED_CASH_UNKNOWN = "SETTLED_CASH_UNKNOWN"
CODE_CAPITAL_STATE_INVALID = "CAPITAL_STATE_INVALID"
CODE_MARGIN_BORROWING_DETECTED = "MARGIN_BORROWING_DETECTED"
CODE_DEPLOYED_CAP = "DEPLOYED_CAP"
CODE_RESERVE_FLOOR = "RESERVE_FLOOR"
CODE_TRANCHE_NOT_RELEASED = "TRANCHE_NOT_RELEASED"
CODE_TRANCHE_CAP = "TRANCHE_CAP"
CODE_SLEEVE_CAP = "SLEEVE_CAP"
CODE_SINGLE_NAME_CAP = "SINGLE_NAME_CAP"
CODE_SECTOR_CAP = "SECTOR_CAP"
CODE_RISK_BUDGET = "RISK_BUDGET"
CODE_COLLATERAL_DOUBLE_COUNT = "COLLATERAL_DOUBLE_COUNT"
CODE_COLLATERAL_UNVERIFIED = "COLLATERAL_UNVERIFIED"
CODE_STRATEGY_INELIGIBLE = "STRATEGY_INELIGIBLE"

_EPS = 1e-6


@dataclass(frozen=True)
class AllocatorConfig:
    max_deployed_nav_pct: float = 0.50
    reserve_floor_nav_pct: float = 0.40
    max_single_equity_pct: float = 0.10
    max_broad_etf_pct: float = 0.15
    max_sector_pct: float = 0.25
    tranche_amounts: Tuple[float, float, float] = (18_000.0, 20_000.0, 20_000.0)
    caution_scale: float = 0.5
    nav_consistency_tolerance: float = 1.0
    stock_ledger_tolerance: float = 1.0


@dataclass(frozen=True)
class CollateralCommitment:
    """One existing exposure that consumes capital (stock lot, CSP, spread, ...)."""

    commitment_id: str
    strategy_id: str
    symbol: str
    sector: str
    amount: Optional[float]


@dataclass(frozen=True)
class TrancheReleaseState:
    """Explicit staged-deployment release gates (None/False = not released)."""

    holdings_reconciled: Optional[bool] = None
    non_risk_off_closes: Optional[int] = None
    vix_ratio: Optional[float] = None
    after_dec18_and_dec23_events: Optional[bool] = None
    weeks_since_t1: Optional[float] = None
    regime: Optional[str] = None
    drawdown_pct: Optional[float] = None
    sustained_risk_on: Optional[bool] = None
    t1_opened: Optional[bool] = None


@dataclass
class PortfolioCapitalState:
    """Corrected portfolio capital state. Unknown values stay None (fail-closed)."""

    nav: Optional[float] = None
    existing_stock_market_value: Optional[float] = None
    settled_cash: Optional[float] = None
    holdings_reconciled: Optional[bool] = None
    margin_borrowed: Optional[float] = 0.0
    commitments: List[CollateralCommitment] = field(default_factory=list)
    tranches: TrancheReleaseState = field(default_factory=TrancheReleaseState)


@dataclass(frozen=True)
class AllocationRequest:
    strategy_id: str
    symbol: str
    sector: str
    collateral_required: Optional[float]
    action: str = "OPEN"
    request_id: str = ""
    level3_verified: bool = False
    is_broad_etf: Optional[bool] = None


@dataclass
class AllocationDecision:
    approved: bool
    strategy_id: str
    symbol: str
    action: str
    requested_collateral: Optional[float]
    reasons: List[GateBlockReason] = field(default_factory=list)
    nav: Optional[float] = None
    deployed_before: Optional[float] = None
    deployed_cap: Optional[float] = None
    net_new_capacity: Optional[float] = None
    reserve_floor: Optional[float] = None
    released_tranche_budget: Optional[float] = None
    released_tranches: List[str] = field(default_factory=list)
    max_approvable_collateral: Optional[float] = None
    mode_label: str = CANONICAL_MODE_LABEL
    paper_only: bool = True
    orders_enabled: bool = False
    manual_only: bool = True
    trade_execution: bool = False
    broker_writes: bool = False

    @property
    def reason_codes(self) -> List[str]:
        return [r.code for r in self.reasons]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "approved": bool(self.approved),
            "strategy_id": self.strategy_id,
            "symbol": self.symbol,
            "action": self.action,
            "requested_collateral": self.requested_collateral,
            "reasons": [r.to_dict() for r in self.reasons],
            "reason_codes": self.reason_codes,
            "nav": self.nav,
            "deployed_before": self.deployed_before,
            "deployed_cap": self.deployed_cap,
            "net_new_capacity": self.net_new_capacity,
            "reserve_floor": self.reserve_floor,
            "released_tranche_budget": self.released_tranche_budget,
            "released_tranches": list(self.released_tranches),
            "max_approvable_collateral": self.max_approvable_collateral,
            "mode_label": self.mode_label,
            "paper_only": True,
            "orders_enabled": False,
            "manual_only": True,
            "trade_execution": False,
            "broker_writes": False,
        }

    def to_rejection_entry(self) -> Optional[Dict[str, Any]]:
        if self.approved or not self.reasons:
            return None
        return {
            "symbol": self.symbol,
            "code": self.reasons[0].code,
            "rule": self.reasons[0].code,
            "reason_code": self.reasons[0].code,
            "reason_codes": self.reason_codes,
            "stage": self.reasons[0].stage,
            "messages": [r.message for r in self.reasons],
        }


def _num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if out != out or out in (float("inf"), float("-inf")):
        return None
    return out


def _block(code: str, stage: str, message: str) -> GateBlockReason:
    return GateBlockReason(code=code, stage=stage, message=message)


def released_tranches(
    state: TrancheReleaseState,
    config: Optional[AllocatorConfig] = None,
) -> Tuple[List[str], float]:
    """Sequential tranche release. Any missing gate input keeps that tranche closed."""
    cfg = config or AllocatorConfig()
    t1, t2, t3 = cfg.tranche_amounts
    released: List[str] = []
    regime = str(state.regime or "").strip().upper()
    ratio = _num(state.vix_ratio)

    t1_ok = (
        state.holdings_reconciled is True
        and state.non_risk_off_closes is not None
        and int(state.non_risk_off_closes) >= 2
        and ratio is not None
        and ratio < 1.0
        and state.after_dec18_and_dec23_events is True
    )
    if not t1_ok:
        return released, 0.0
    released.append("T1")
    budget = t1

    dd = _num(state.drawdown_pct)
    t2_ok = (
        state.t1_opened is True
        and state.weeks_since_t1 is not None
        and float(state.weeks_since_t1) >= 2.0
        and regime == "RISK_ON"
        and dd is not None
        and dd < 0.05
    )
    if not t2_ok:
        return released, budget
    released.append("T2")
    budget += t2

    if state.sustained_risk_on is True and regime == "RISK_ON":
        released.append("T3")
        budget += t3
    return released, budget


def _reconcile_reasons(
    reconcile_report: Optional[Union[FullReconcileReport, Dict[str, Any]]],
    now_utc: datetime,
) -> Tuple[List[GateBlockReason], Optional[Dict[str, Any]], Optional[float]]:
    """Reuse PR D's reconcile.v2 freshness/status/collateral checks."""
    reasons: List[GateBlockReason] = []
    rec = _extract_reconcile_dict(reconcile_report)
    if rec is None:
        reasons.append(_block(CODE_RECONCILE_MISSING, "PORTFOLIO", "reconcile.v2 snapshot is missing; fail-closed."))
        return reasons, None, None

    probe = SignalAlertCandidate(symbol="PORTFOLIO", strategy="ALLOCATOR", required_collateral=1.0, account_nav=None)
    pr_d_reasons, free_cash, _ = _check_reconcile_and_sizing(probe, rec, ReconcileGateConfig(), now_utc)
    skip_nav = "Account NAV is missing"
    skip_needed = "required_collateral must be positive"
    for reason in pr_d_reasons:
        if skip_nav in reason.message or skip_needed in reason.message:
            continue
        reasons.append(reason)

    holdings = rec.get("holdings")
    if not isinstance(holdings, list):
        reasons.append(_block(CODE_HOLDINGS_UNRECONCILED, "PORTFOLIO", "Reconcile holdings rows missing; fail-closed."))
    else:
        bad = [
            str(h.get("symbol") or "?")
            for h in holdings
            if not isinstance(h, dict) or str(h.get("classification") or "").upper() != CLASS_MATCH
        ]
        if bad or int(rec.get("review_count") or 0) > 0:
            reasons.append(
                _block(
                    CODE_HOLDINGS_UNRECONCILED,
                    "PORTFOLIO",
                    f"Holdings not fully reconciled (unmatched: {', '.join(bad) or 'review_count>0'}).",
                )
            )
    rec["_holdings_rows"] = len(holdings) if isinstance(holdings, list) else None
    options = rec.get("options")
    if isinstance(options, list):
        if any(
            not isinstance(o, dict) or str(o.get("classification") or "").upper() != CLASS_MATCH for o in options
        ):
            reasons.append(_block(CODE_HOLDINGS_UNRECONCILED, "PORTFOLIO", "Open option positions not reconciled."))
    return reasons, rec, free_cash


def _commitment_totals(
    commitments: Sequence[CollateralCommitment],
) -> Tuple[List[GateBlockReason], Dict[str, float], Dict[str, float], Dict[str, float], float]:
    reasons: List[GateBlockReason] = []
    seen: Dict[str, CollateralCommitment] = {}
    by_symbol: Dict[str, float] = {}
    by_sector: Dict[str, float] = {}
    by_strategy: Dict[str, float] = {}
    total = 0.0
    stock_total = 0.0
    for c in commitments:
        cid = str(c.commitment_id or "").strip()
        amount = _num(c.amount)
        if not cid or amount is None or amount < 0.0:
            reasons.append(
                _block(CODE_COLLATERAL_UNVERIFIED, "PORTFOLIO", f"Commitment '{cid or 'MISSING'}' has unverifiable amount.")
            )
            continue
        if cid in seen:
            prev = seen[cid]
            if abs(float(_num(prev.amount) or 0.0) - amount) > _EPS or prev.strategy_id != c.strategy_id:
                reasons.append(
                    _block(
                        CODE_COLLATERAL_DOUBLE_COUNT,
                        "PORTFOLIO",
                        f"Commitment '{cid}' reported inconsistently across sleeves; fail-closed.",
                    )
                )
            # Identical duplicate: count once (shared collateral ledger).
            continue
        seen[cid] = c
        sym = str(c.symbol or "").strip().upper()
        sector = str(c.sector or "").strip().upper() or "UNKNOWN"
        sid = normalize_strategy_id(c.strategy_id)
        by_symbol[sym] = by_symbol.get(sym, 0.0) + amount
        by_sector[sector] = by_sector.get(sector, 0.0) + amount
        raw_sid = str(c.strategy_id or "").strip().lower()
        if raw_sid in EXISTING_STOCK_IDS:
            stock_total += amount
        else:
            by_strategy[sid] = by_strategy.get(sid, 0.0) + amount
            total += amount
    return reasons, by_symbol, by_sector, by_strategy, total, stock_total


def allocate(
    request: AllocationRequest,
    state: Optional[PortfolioCapitalState],
    reconcile_report: Optional[Union[FullReconcileReport, Dict[str, Any]]],
    market_regime: Optional[MarketRegimeInput],
    *,
    spy_above_ema200: Optional[bool] = None,
    config: Optional[AllocatorConfig] = None,
    now_utc: Optional[datetime] = None,
) -> AllocationDecision:
    """Fail-closed shared-collateral allocation decision (advisory, paper-only)."""
    cfg = config or AllocatorConfig()
    now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    sid = normalize_strategy_id(request.strategy_id)
    symbol = str(request.symbol or "").strip().upper() or "UNKNOWN"
    sector = str(request.sector or "").strip().upper()
    action = str(request.action or "").strip().upper()
    reasons: List[GateBlockReason] = []

    decision = AllocationDecision(
        approved=False,
        strategy_id=sid or "UNKNOWN",
        symbol=symbol,
        action=action or "UNKNOWN",
        requested_collateral=_num(request.collateral_required),
    )

    # 1) reconcile.v2 gate (PR D checks) + holdings reconciliation.
    rec_reasons, rec, free_cash = _reconcile_reasons(reconcile_report, now)
    reasons.extend(rec_reasons)

    # 2) capital state completeness.
    if state is None:
        reasons.append(_block(CODE_CAPITAL_STATE_INVALID, "PORTFOLIO", "Portfolio capital state missing; fail-closed."))
        decision.reasons = reasons
        return decision
    nav = _num(state.nav)
    stocks = _num(state.existing_stock_market_value)
    cash = _num(state.settled_cash)
    if nav is None or nav <= 0.0:
        reasons.append(_block(CODE_CAPITAL_STATE_INVALID, "PORTFOLIO", "NAV missing or non-positive; fail-closed."))
    if stocks is None or stocks < 0.0:
        reasons.append(_block(CODE_HOLDINGS_UNRECONCILED, "PORTFOLIO", "Existing stock holdings value unknown."))
    if state.holdings_reconciled is not True:
        reasons.append(
            _block(CODE_HOLDINGS_UNRECONCILED, "PORTFOLIO", "Existing holdings not confirmed reconciled; fail-closed.")
        )
    if cash is None or cash < 0.0:
        reasons.append(_block(CODE_SETTLED_CASH_UNKNOWN, "PORTFOLIO", "Settled cash unknown; fail-closed."))
    if rec is not None and rec.get("_holdings_rows") == 0 and stocks is not None and stocks > _EPS:
        reasons.append(
            _block(CODE_HOLDINGS_UNRECONCILED, "PORTFOLIO", "Reconcile lists no holdings but stock value > $0.")
        )
    margin = _num(state.margin_borrowed)
    if margin is None:
        reasons.append(_block(CODE_MARGIN_BORROWING_DETECTED, "PORTFOLIO", "Margin borrowing unverified; fail-closed."))
    elif margin > _EPS:
        reasons.append(
            _block(CODE_MARGIN_BORROWING_DETECTED, "PORTFOLIO", f"Margin borrowed ${margin:,.2f}; $0 margin policy.")
        )
    if nav is not None and stocks is not None and cash is not None:
        if abs((stocks + cash) - nav) > cfg.nav_consistency_tolerance:
            reasons.append(
                _block(
                    CODE_CAPITAL_STATE_INVALID,
                    "PORTFOLIO",
                    f"Stocks ${stocks:,.2f} + cash ${cash:,.2f} != NAV ${nav:,.2f}; fail-closed.",
                )
            )

    # 3) commitments ledger (atomic, deduplicated).
    c_reasons, by_symbol, by_sector, by_strategy, committed, ledger_stocks = _commitment_totals(state.commitments)
    reasons.extend(c_reasons)
    if stocks is not None and stocks > _EPS and not any(
        str(c.strategy_id or "").strip().lower() in EXISTING_STOCK_IDS for c in state.commitments
    ):
        reasons.append(
            _block(
                CODE_HOLDINGS_UNRECONCILED,
                "PORTFOLIO",
                "Existing stock lots missing from the shared ledger; name/sector caps unverifiable.",
            )
        )
    elif stocks is not None and abs(ledger_stocks - stocks) > cfg.stock_ledger_tolerance:
        reasons.append(
            _block(
                CODE_HOLDINGS_UNRECONCILED,
                "PORTFOLIO",
                f"Ledger stock lots ${ledger_stocks:,.2f} != reconciled stock value ${stocks:,.2f}; fail-closed.",
            )
        )
    rid = str(request.request_id or "").strip()
    if rid and any(str(c.commitment_id or "").strip() == rid for c in state.commitments):
        reasons.append(
            _block(CODE_COLLATERAL_DOUBLE_COUNT, "PORTFOLIO", f"Request '{rid}' already reserved in the ledger.")
        )

    # 4) strategy eligibility (registry).
    regime_label = market_regime.regime if market_regime is not None else None
    vix_ratio = market_regime.resolved_vix_ratio() if market_regime is not None else None
    elig = is_strategy_eligible(
        sid,
        regime_label,
        action=action,
        level3_verified=request.level3_verified,
        vix_ratio=vix_ratio,
        spy_above_ema200=spy_above_ema200,
    )
    for r in elig.reasons:
        reasons.append(_block(r.code, r.stage, r.message))
    defn = get_strategy(sid)

    is_defensive = action in DEFENSIVE_ACTIONS or (defn is not None and not defn.deploys_new_cash)
    if is_defensive:
        decision.reasons = reasons
        decision.approved = len(reasons) == 0
        decision.nav = nav
        return decision

    needed = _num(request.collateral_required)
    if needed is None or needed <= 0.0:
        reasons.append(_block(CODE_RISK_BUDGET, "PORTFOLIO", "Proposed collateral must be positive and known."))
        needed = 0.0
    if not sector:
        reasons.append(_block(CODE_COLLATERAL_UNVERIFIED, "PORTFOLIO", "Sector unknown; cannot verify sector cap."))

    if nav is None or nav <= 0.0 or stocks is None or cash is None:
        decision.reasons = reasons
        return decision

    deployed_before = stocks + committed
    deployed_cap = cfg.max_deployed_nav_pct * nav
    reserve_floor = cfg.reserve_floor_nav_pct * nav
    released, tranche_budget = released_tranches(state.tranches, cfg)
    regime_norm = str(regime_label or "").strip().upper()
    if regime_norm == "CAUTION":
        tranche_budget *= cfg.caution_scale

    open_new_risk = committed
    net_new_capacity = max(0.0, deployed_cap - deployed_before)
    tranche_room = max(0.0, tranche_budget - open_new_risk)
    reserve_room = max(0.0, cash - committed - reserve_floor)
    if free_cash is not None:
        # Broker free cash must also stay above the permanent reserve floor.
        reserve_room = min(reserve_room, max(0.0, free_cash - committed - reserve_floor))
        cash_room_broker = max(0.0, free_cash - committed)
    else:
        cash_room_broker = None

    decision.nav = nav
    decision.deployed_before = deployed_before
    decision.deployed_cap = deployed_cap
    decision.net_new_capacity = net_new_capacity
    decision.reserve_floor = reserve_floor
    decision.released_tranche_budget = tranche_budget
    decision.released_tranches = released

    if not released:
        reasons.append(
            _block(CODE_TRANCHE_NOT_RELEASED, "PORTFOLIO", "No staged cash tranche is released; $0 new deployment.")
        )
    elif needed > tranche_room + _EPS:
        reasons.append(
            _block(
                CODE_TRANCHE_CAP,
                "PORTFOLIO",
                f"Proposed ${needed:,.2f} exceeds released tranche room ${tranche_room:,.2f} ({'+'.join(released)}).",
            )
        )
    if deployed_before + needed > deployed_cap + _EPS:
        reasons.append(
            _block(
                CODE_DEPLOYED_CAP,
                "PORTFOLIO",
                f"Deployed ${deployed_before + needed:,.2f} would exceed {cfg.max_deployed_nav_pct:.0%} NAV cap "
                f"${deployed_cap:,.2f} (net new capacity ${net_new_capacity:,.2f}).",
            )
        )
    if needed > reserve_room + _EPS:
        reasons.append(
            _block(
                CODE_RESERVE_FLOOR,
                "PORTFOLIO",
                f"Proposed ${needed:,.2f} would breach the {cfg.reserve_floor_nav_pct:.0%} NAV reserve floor "
                f"${reserve_floor:,.2f} (room ${reserve_room:,.2f}).",
            )
        )
    if cash_room_broker is None and rec is not None and not any(
        r.code == CODE_RECONCILE_COLLATERAL_UNVERIFIED for r in reasons
    ):
        reasons.append(_block(CODE_SETTLED_CASH_UNKNOWN, "PORTFOLIO", "Reconciled free cash unavailable."))

    if defn is not None:
        sleeve_used = by_strategy.get(sid, 0.0)
        if defn.sleeve_type == "DEFINED_RISK_SPREAD":
            sleeve_used = sum(v for k, v in by_strategy.items() if (get_strategy(k) or defn).sleeve_type == "DEFINED_RISK_SPREAD")
        sleeve_cap = defn.max_sleeve_nav_pct * nav
        if sleeve_used + needed > sleeve_cap + _EPS:
            reasons.append(
                _block(
                    CODE_SLEEVE_CAP,
                    "PORTFOLIO",
                    f"Sleeve {defn.sleeve_type} ${sleeve_used + needed:,.2f} exceeds cap ${sleeve_cap:,.2f}.",
                )
            )

    broad = request.is_broad_etf if request.is_broad_etf is not None else symbol in BROAD_ETFS
    name_cap_pct = cfg.max_broad_etf_pct if broad else cfg.max_single_equity_pct
    name_total = by_symbol.get(symbol, 0.0) + needed
    if name_total > name_cap_pct * nav + _EPS:
        reasons.append(
            _block(
                CODE_SINGLE_NAME_CAP,
                "PORTFOLIO",
                f"{symbol} exposure ${name_total:,.2f} exceeds {'broad ETF' if broad else 'single-name'} cap "
                f"{name_cap_pct:.0%} NAV (${name_cap_pct * nav:,.2f}).",
            )
        )
    if sector:
        sector_total = by_sector.get(sector, 0.0) + needed
        if sector_total > cfg.max_sector_pct * nav + _EPS:
            reasons.append(
                _block(
                    CODE_SECTOR_CAP,
                    "PORTFOLIO",
                    f"Sector {sector} exposure ${sector_total:,.2f} exceeds {cfg.max_sector_pct:.0%} NAV.",
                )
            )

    name_room = max(0.0, name_cap_pct * nav - by_symbol.get(symbol, 0.0))
    sector_room = max(0.0, cfg.max_sector_pct * nav - by_sector.get(sector, 0.0)) if sector else 0.0
    decision.max_approvable_collateral = max(
        0.0, min(net_new_capacity, tranche_room if released else 0.0, reserve_room, name_room, sector_room)
    )
    decision.reasons = reasons
    decision.approved = len(reasons) == 0
    return decision


def evaluate_gated_allocation(
    candidate: SignalAlertCandidate,
    request: AllocationRequest,
    state: Optional[PortfolioCapitalState],
    reconcile_report: Optional[Union[FullReconcileReport, Dict[str, Any]]],
    market_regime: Optional[MarketRegimeInput],
    *,
    spy_above_ema200: Optional[bool] = None,
    now_utc: Optional[datetime] = None,
) -> Tuple[ReconcileGateResult, AllocationDecision]:
    """Run PR D reconcile gate and PR E allocator; allocator inherits gate blocks."""
    gate = evaluate_reconcile_gate(candidate, reconcile_report, market_regime, now_utc=now_utc)
    decision = allocate(
        request, state, reconcile_report, market_regime, spy_above_ema200=spy_above_ema200, now_utc=now_utc
    )
    if not gate.passed:
        existing = {(r.code, r.message) for r in decision.reasons}
        for r in gate.reasons:
            if (r.code, r.message) not in existing:
                decision.reasons.append(r)
        decision.approved = False
    return gate, decision


def allocation_results_to_rejection_summary(
    decisions: Sequence[AllocationDecision],
    *,
    as_of: str = "",
) -> Dict[str, Any]:
    """Convert allocator decisions into a standard rejection_analytics summary."""
    exclusions: List[Dict[str, Any]] = []
    selected: List[Dict[str, Any]] = []
    for d in decisions:
        if d.approved:
            selected.append({"symbol": d.symbol, "strategy": d.strategy_id})
        else:
            entry = d.to_rejection_entry()
            if entry is not None:
                exclusions.append(entry)
    return summarize_rejections(
        {
            "as_of": as_of,
            "stats": {"symbols_evaluated": len(decisions)},
            "selected_signals": selected,
            "exclusions": exclusions,
        }
    )
