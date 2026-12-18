# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR F: Bridge from a read-only broker snapshot to PR E registry/allocator + PR F gates/signals.

- Registers the Track 05 Top 4 strategies agreed by Ren & Kai (as aliases onto the
  existing PR E registry entries; PR E entries and behaviour are unchanged):
  ``wheel_csp``, ``cc_overlay``, ``xsp_bpcs``, ``xsp_iron_condor``.
- Loads a read-only ``BrokerAccountSnapshot`` from an injectable dict or a runtime
  JSON file OUTSIDE git (e.g. ``/workspace/chakraops-hq/runtime/``). Snapshot
  contents are never written back to the repo.
- Computes unencumbered cash after the short-put assignment reserve and existing
  option collateral, then wires into ``SharedCollateralAllocator`` +
  ``RiskRegimeGates`` + ``SignalEngine``.

Hard controls: read-only, paper-only, manual execution only, zero network calls.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

from app.core.decision_engine import strategy_registry as reg
from app.core.decision_engine.signal_engine import (
    MtfSignalInput,
    SignalDecision,
    evaluate_signal,
)
from app.core.gates.risk_regime_gates import (
    GateEvaluation,
    RiskGateConfig,
    RiskGateInput,
    evaluate_risk_regime_gates,
)
from app.core.portfolio.shared_collateral_allocator import (
    AllocationDecision,
    AllocationRequest,
    CollateralCommitment,
    PortfolioCapitalState,
    TrancheReleaseState,
    allocate,
)

CANONICAL_MODE_LABEL = "PAPER / WATCHLIST"

TRACK05_TOP4: Tuple[str, ...] = ("wheel_csp", "cc_overlay", "xsp_bpcs", "xsp_iron_condor")
TRACK05_TOP4_REGISTRY_IDS: Dict[str, str] = {
    "wheel_csp": reg.STRATEGY_WHEEL_CSP,
    "cc_overlay": reg.STRATEGY_COVERED_CALL_OVERLAY,
    "xsp_bpcs": reg.STRATEGY_XSP_VERTICAL_CREDIT_SPREAD,
    "xsp_iron_condor": reg.STRATEGY_XSP_IRON_CONDOR,
}


def _num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def register_track05_top4() -> Dict[str, reg.StrategyDefinition]:
    """Resolve the Track 05 Top 4 ids against PR E's registry (fail-closed on unknown)."""
    out: Dict[str, reg.StrategyDefinition] = {}
    for tid in TRACK05_TOP4:
        defn = reg.get_strategy(tid)
        if defn is None or reg.normalize_strategy_id(tid) != TRACK05_TOP4_REGISTRY_IDS[tid]:
            raise LookupError(f"Track 05 strategy '{tid}' is not registered in the PR E registry.")
        out[tid] = defn
    return out


@dataclass(frozen=True)
class SnapshotCommitment:
    commitment_id: str
    strategy_id: str
    symbol: str
    sector: str
    amount: Optional[float]


@dataclass
class BrokerAccountSnapshot:
    """Read-only account snapshot. Unknown values stay None (fail-closed)."""

    as_of_date: Optional[date] = None
    nav: Optional[float] = None
    existing_stock_value: Optional[float] = None
    settled_cash: Optional[float] = None
    short_put_assignment_reserve: Optional[float] = None
    holdings_reconciled: Optional[bool] = None
    margin_borrowed: Optional[float] = None
    commitments: List[SnapshotCommitment] = field(default_factory=list)
    source: str = "runtime_snapshot"
    read_only: bool = True

    @property
    def open_option_collateral(self) -> Optional[float]:
        total = 0.0
        for c in self.commitments:
            if str(c.strategy_id or "").strip().lower() in {"existing_stock", "stock", "shares", "held_stock"}:
                continue
            amt = _num(c.amount)
            if amt is None or amt < 0:
                return None
            total += amt
        return total

    @property
    def unencumbered_cash(self) -> Optional[float]:
        cash = _num(self.settled_cash)
        reserve = _num(self.short_put_assignment_reserve)
        options = self.open_option_collateral
        if cash is None or reserve is None or options is None or cash < 0 or reserve < 0:
            return None
        return cash - reserve - options

    def safe_summary(self) -> Dict[str, Any]:
        """Privacy-safe summary: booleans/counts only, never dollar balances."""
        return {
            "source": self.source,
            "as_of_date": self.as_of_date.isoformat() if self.as_of_date else None,
            "nav_known": _num(self.nav) is not None,
            "settled_cash_known": _num(self.settled_cash) is not None,
            "assignment_reserve_known": _num(self.short_put_assignment_reserve) is not None,
            "unencumbered_cash_known": self.unencumbered_cash is not None,
            "holdings_reconciled": self.holdings_reconciled is True,
            "commitment_count": len(self.commitments),
            "read_only": True,
            "orders_enabled": False,
        }


def _parse_date(value: Any) -> Optional[date]:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def load_broker_snapshot(source: Union[Mapping[str, Any], str, Path, None]) -> Optional[BrokerAccountSnapshot]:
    """Load a read-only snapshot from a dict or a JSON file path (outside git). None if unreadable."""
    data: Any = source
    if isinstance(source, (str, Path)):
        try:
            data = json.loads(Path(source).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    if not isinstance(data, Mapping):
        return None
    commitments: List[SnapshotCommitment] = []
    raw_commitments = data.get("commitments") or []
    if isinstance(raw_commitments, list):
        for i, c in enumerate(raw_commitments):
            if not isinstance(c, Mapping):
                continue
            commitments.append(
                SnapshotCommitment(
                    commitment_id=str(c.get("commitment_id") or f"c{i}"),
                    strategy_id=str(c.get("strategy_id") or ""),
                    symbol=str(c.get("symbol") or ""),
                    sector=str(c.get("sector") or ""),
                    amount=_num(c.get("amount")),
                )
            )
    hr = data.get("holdings_reconciled")
    return BrokerAccountSnapshot(
        as_of_date=_parse_date(data.get("as_of_date")),
        nav=_num(data.get("nav")),
        existing_stock_value=_num(data.get("existing_stock_value")),
        settled_cash=_num(data.get("settled_cash")),
        short_put_assignment_reserve=_num(data.get("short_put_assignment_reserve")),
        holdings_reconciled=hr if isinstance(hr, bool) else None,
        margin_borrowed=_num(data.get("margin_borrowed")),
        commitments=commitments,
        source=str(data.get("source") or "runtime_snapshot"),
    )


def snapshot_to_capital_state(
    snapshot: BrokerAccountSnapshot,
    *,
    regime: Optional[str] = None,
    vix_ratio: Optional[float] = None,
    non_risk_off_closes: Optional[int] = None,
    after_pce_gate: Optional[bool] = None,
) -> PortfolioCapitalState:
    """Map the snapshot into PR E's ``PortfolioCapitalState``.

    The short-put assignment reserve is modelled as a ledger commitment so PR E's
    deployed / reserve-floor math deducts it exactly once.
    """
    commitments = [
        CollateralCommitment(c.commitment_id, c.strategy_id, c.symbol, c.sector, c.amount) for c in snapshot.commitments
    ]
    reserve = _num(snapshot.short_put_assignment_reserve)
    if reserve is not None and reserve > 0:
        commitments.append(
            CollateralCommitment("short_put_assignment_reserve", "wheel_csp", "RESERVE", "RESERVE", reserve)
        )
    return PortfolioCapitalState(
        nav=snapshot.nav,
        existing_stock_market_value=snapshot.existing_stock_value,
        settled_cash=snapshot.settled_cash,
        holdings_reconciled=snapshot.holdings_reconciled,
        margin_borrowed=snapshot.margin_borrowed,
        commitments=commitments,
        tranches=TrancheReleaseState(
            holdings_reconciled=snapshot.holdings_reconciled,
            non_risk_off_closes=non_risk_off_closes,
            vix_ratio=vix_ratio,
            after_dec18_and_dec23_events=after_pce_gate,
            regime=regime,
        ),
    )


@dataclass
class BridgedSignal:
    signal: SignalDecision
    gates: GateEvaluation
    allocation: Optional[AllocationDecision]
    strategy_track05_id: str
    registry_strategy_id: str
    mode_label: str = CANONICAL_MODE_LABEL
    orders_enabled: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "signal": self.signal.to_dict(),
            "gates": self.gates.to_dict(),
            "allocation": self.allocation.to_dict() if self.allocation is not None else None,
            "strategy_track05_id": self.strategy_track05_id,
            "registry_strategy_id": self.registry_strategy_id,
            "mode_label": CANONICAL_MODE_LABEL,
            "orders_enabled": False,
        }


def evaluate_bridged_signal(
    signal_input: MtfSignalInput,
    snapshot: Optional[BrokerAccountSnapshot],
    *,
    strategy_track05_id: str,
    sector: str,
    proposed_risk: Optional[float],
    vix: Optional[float],
    vix3m: Optional[float],
    recent_regime_closes: Optional[List[Optional[str]]],
    reconcile_report: Optional[Dict[str, Any]] = None,
    market_regime: Any = None,
    spy_above_ema200: Optional[bool] = None,
    level3_verified: bool = False,
    gate_config: Optional[RiskGateConfig] = None,
) -> BridgedSignal:
    """Run PR F gates, PR E allocator and the signal engine for one candidate (advisory)."""
    register_track05_top4()
    registry_id = reg.normalize_strategy_id(strategy_track05_id)
    snap = snapshot

    gate_input = RiskGateInput(
        as_of_date=snap.as_of_date if snap else None,
        vix=vix,
        vix3m=vix3m,
        recent_regime_closes=recent_regime_closes,
        nav=snap.nav if snap else None,
        existing_stock_value=snap.existing_stock_value if snap else None,
        settled_cash=snap.settled_cash if snap else None,
        short_put_assignment_reserve=snap.short_put_assignment_reserve if snap else None,
        open_net_new_risk=(
            (snap.open_option_collateral + (snap.short_put_assignment_reserve or 0.0))
            if snap and snap.open_option_collateral is not None and snap.short_put_assignment_reserve is not None
            else None
        ),
        proposed_risk=proposed_risk,
    )
    gates = evaluate_risk_regime_gates(gate_input, gate_config)

    allocation: Optional[AllocationDecision] = None
    if snap is not None:
        state = snapshot_to_capital_state(
            snap,
            regime=signal_input.regime,
            vix_ratio=gates.vix_ratio,
            non_risk_off_closes=gates.non_risk_off_closes,
            after_pce_gate=(
                snap.as_of_date >= (gate_config or RiskGateConfig()).pce_unlock_date if snap.as_of_date else None
            ),
        )
        allocation = allocate(
            AllocationRequest(
                strategy_id=registry_id,
                symbol=signal_input.symbol,
                sector=sector,
                collateral_required=proposed_risk,
                action="OPEN",
                level3_verified=level3_verified,
            ),
            state,
            reconcile_report,
            market_regime,
            spy_above_ema200=spy_above_ema200,
        )

    allowed = gates.allowed and allocation is not None and allocation.approved
    codes = list(gates.blocking_codes)
    if allocation is None:
        codes.append("SNAPSHOT_MISSING")
    elif not allocation.approved:
        codes.extend(c for c in allocation.reason_codes if c not in codes)

    signal_input_copy = replace(signal_input, strategy_id=registry_id)
    signal = evaluate_signal(signal_input_copy, gates_allowed=allowed, gate_reason_codes=codes)
    return BridgedSignal(
        signal=signal,
        gates=gates,
        allocation=allocation,
        strategy_track05_id=strategy_track05_id,
        registry_strategy_id=registry_id,
    )
