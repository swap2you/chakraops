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
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

from app.core.broker.models import BrokerSnapshot
from app.core.broker.robinhood_mcp_provider import RobinhoodMcpReadProvider
from app.core.broker.snapshot_store import load_reconcile_receipt, load_snapshot
from app.core.decision_engine import strategy_registry as reg
from app.core.gates.event_blackout_gate import (
    EventGateResult,
    evaluate_event_gate,
    tighten_regime,
)
from app.core.options.track05_chain_selector import SelectedOptionContract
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
    commitments_valid: bool = True
    snapshot_issues: List[str] = field(default_factory=list)

    @property
    def open_option_collateral(self) -> Optional[float]:
        if not self.commitments_valid:
            return None  # malformed ledger -> unknown, never 0.0
        total = 0.0
        for c in self.commitments:
            if not str(c.strategy_id or "").strip():
                return None  # unclassifiable row -> unknown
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
        as_of = _parse_date(self.as_of_date)
        return {
            "source": self.source,
            "as_of_date": as_of.isoformat() if as_of else None,
            "commitments_valid": bool(self.commitments_valid),
            "snapshot_issues": list(self.snapshot_issues),
            "nav_known": _num(self.nav) is not None,
            "settled_cash_known": _num(self.settled_cash) is not None,
            "assignment_reserve_known": _num(self.short_put_assignment_reserve) is not None,
            "unencumbered_cash_known": self.unencumbered_cash is not None,
            "holdings_reconciled": self.holdings_reconciled is True,
            "commitment_count": len(self.commitments),
            "read_only": True,
            "orders_enabled": False,
        }


_ET = ZoneInfo("America/New_York")
CODE_SNAPSHOT_MALFORMED_COMMITMENTS = "SNAPSHOT_MALFORMED_COMMITMENTS"


def _parse_date(value: Any) -> Optional[date]:
    """Normalize to an America/New_York calendar date.

    - ``datetime`` (aware) -> converted to ET before taking the date.
    - naive ``datetime`` -> treated as ET wall-clock.
    - ISO strings with a time component -> parsed fully and converted to ET.
    - date-only strings -> that calendar date. Anything else -> None (fail-closed).
    """
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(_ET).date()
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if len(raw) == 10:
            try:
                return date.fromisoformat(raw)
            except ValueError:
                return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is not None:
            return dt.astimezone(_ET).date()
        return dt.date()
    return None


DEFAULT_BROKER_SNAPSHOT_MAX_AGE_SEC = 86_400.0


def _parse_iso_utc(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def broker_snapshot_to_account_snapshot(
    broker_snap: BrokerSnapshot,
    *,
    reconcile_receipt: Optional[Mapping[str, Any]] = None,
    as_of_date: Optional[date] = None,
    max_age_seconds: float = DEFAULT_BROKER_SNAPSHOT_MAX_AGE_SEC,
    now_utc: Optional[datetime] = None,
    sector_map: Optional[Mapping[str, str]] = None,
    margin_borrowed: Optional[float] = 0.0,
) -> BrokerAccountSnapshot:
    """Adapt a read-only BrokerSnapshot (R52 / Robinhood MCP) into BrokerAccountSnapshot.

    Fail-closed: stale, errored, empty, zero-wiped, or unreconciled broker snapshots
    mark commitments_valid=False or holdings_reconciled=False so entries are blocked.
    Never persists or exposes account numbers (uses stable account_alias only).
    """
    issues: List[str] = []
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    fetched_dt = _parse_iso_utc(broker_snap.fetched_at)
    if fetched_dt is None:
        issues.append("broker_snapshot_timestamp_missing")
    else:
        age = (now - fetched_dt).total_seconds()
        if age < -60.0:
            issues.append("broker_snapshot_timestamp_future")
        elif age > max_age_seconds:
            issues.append("broker_snapshot_stale")
    if broker_snap.stale or str(broker_snap.freshness or "").lower() == "stale":
        issues.append("broker_snapshot_marked_stale")
    if broker_snap.errors:
        issues.append("broker_snapshot_has_errors")
    if str(broker_snap.completeness or "").lower() == "empty" or broker_snap.balances.looks_like_zero_wipe():
        issues.append("broker_snapshot_empty_or_zero_wipe")

    # Stock value from equity positions (or balances.market_value fallback)
    stock_val: Optional[float] = None
    if broker_snap.equity_positions:
        mv_sum = 0.0
        mv_ok = True
        for eq in broker_snap.equity_positions:
            mv = _num(eq.market_value)
            if mv is None or mv < 0:
                mv_ok = False
                break
            mv_sum += mv
        if mv_ok:
            stock_val = round(mv_sum, 2)
        elif _num(broker_snap.balances.market_value) is not None:
            stock_val = _num(broker_snap.balances.market_value)
    else:
        stock_val = _num(broker_snap.balances.market_value) if broker_snap.balances.market_value is not None else 0.0

    # Short-put assignment reserve & commitments (no double counting)
    short_put_reserve = 0.0
    commitments: List[SnapshotCommitment] = []
    sectors = {str(k).upper(): str(v) for k, v in (sector_map or {}).items()}
    for idx, opt in enumerate(broker_snap.option_positions):
        sym = str(opt.symbol or "").strip().upper()
        otype = str(opt.option_type or "").strip().lower()
        side = str(opt.side or "").strip().lower()
        qty = _num(opt.quantity)
        strike = _num(opt.strike)
        if qty is None or qty == 0:
            continue
        abs_qty = abs(qty)
        if otype == "put" and side == "short":
            if strike is None or strike <= 0:
                issues.append(f"option_{idx}_missing_strike")
            else:
                short_put_reserve += round(strike * 100.0 * abs_qty, 2)
        elif otype == "call" and side == "short":
            commitments.append(
                SnapshotCommitment(
                    commitment_id=f"rh_cc_{idx}_{sym}",
                    strategy_id="cc_overlay",
                    symbol=sym,
                    sector=sectors.get(sym, "UNKNOWN"),
                    amount=0.0,
                )
            )

    # Holdings reconciliation strictly from verified, non-stale reconcile receipt
    reconciled: Optional[bool] = False
    if isinstance(reconcile_receipt, Mapping):
        r_stale = bool(reconcile_receipt.get("stale"))
        r_errors = reconcile_receipt.get("errors") or []
        r_status = str(reconcile_receipt.get("status") or "").strip().upper()
        if not r_stale and not r_errors and (r_status == "OK" or reconcile_receipt.get("reconciled") is True):
            reconciled = True
    else:
        reconciled = None

    eff_as_of = as_of_date or (fetched_dt.astimezone(_ET).date() if fetched_dt else None)
    alias = str(broker_snap.account_alias or "unknown").strip() or "unknown"
    return BrokerAccountSnapshot(
        as_of_date=eff_as_of,
        nav=_num(broker_snap.balances.equity),
        existing_stock_value=stock_val,
        settled_cash=_num(broker_snap.balances.cash),
        short_put_assignment_reserve=round(short_put_reserve, 2) if not issues else None,
        holdings_reconciled=reconciled,
        margin_borrowed=_num(margin_borrowed),
        commitments=commitments,
        source=f"robinhood_snapshot:{alias}",
        read_only=True,
        commitments_valid=not issues,
        snapshot_issues=issues,
    )

def load_broker_snapshot(
    source: Union[Mapping[str, Any], BrokerSnapshot, str, Path, None] = None,
    *,
    account_alias: Optional[str] = None,
    provider: Optional[RobinhoodMcpReadProvider] = None,
    reconcile_receipt: Optional[Mapping[str, Any]] = None,
    max_age_seconds: float = DEFAULT_BROKER_SNAPSHOT_MAX_AGE_SEC,
    now_utc: Optional[datetime] = None,
    sector_map: Optional[Mapping[str, str]] = None,
) -> Optional[BrokerAccountSnapshot]:
    """Load a read-only snapshot from a dict, JSON path, BrokerSnapshot, snapshot_store alias, or RobinhoodMcpReadProvider."""
    if isinstance(source, BrokerSnapshot):
        receipt = reconcile_receipt if reconcile_receipt is not None else load_reconcile_receipt(source.account_alias)
        return broker_snapshot_to_account_snapshot(
            source,
            reconcile_receipt=receipt,
            max_age_seconds=max_age_seconds,
            now_utc=now_utc,
            sector_map=sector_map,
        )
    if source is None and (provider is not None or account_alias):
        alias = str(account_alias or "").strip()
        if not alias:
            return None
        try:
            snap_obj = provider.sync_snapshot(alias) if provider is not None else load_snapshot(alias)
        except Exception:
            return None
        if snap_obj is None:
            return None
        receipt = reconcile_receipt if reconcile_receipt is not None else load_reconcile_receipt(alias)
        return broker_snapshot_to_account_snapshot(
            snap_obj,
            reconcile_receipt=receipt,
            max_age_seconds=max_age_seconds,
            now_utc=now_utc,
            sector_map=sector_map,
        )
    data: Any = source
    if isinstance(source, (str, Path)):
        try:
            data = json.loads(Path(source).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    if not isinstance(data, Mapping):
        return None
    commitments: List[SnapshotCommitment] = []
    issues: List[str] = []
    if "commitments" not in data:
        issues.append("commitments key missing")
        raw_commitments: Any = []
    else:
        raw_commitments = data.get("commitments")
    if not isinstance(raw_commitments, list):
        issues.append("commitments is not a list")
        raw_commitments = []
    for i, c in enumerate(raw_commitments):
        if not isinstance(c, Mapping):
            issues.append(f"commitment row {i} is not an object")
            continue
        strategy_id = str(c.get("strategy_id") or "").strip()
        amount = _num(c.get("amount"))
        if not strategy_id:
            issues.append(f"commitment row {i} missing strategy_id")
        if amount is None or amount < 0:
            issues.append(f"commitment row {i} missing/invalid amount")
        commitments.append(
            SnapshotCommitment(
                commitment_id=str(c.get("commitment_id") or f"c{i}"),
                strategy_id=strategy_id,
                symbol=str(c.get("symbol") or ""),
                sector=str(c.get("sector") or ""),
                amount=amount,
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
        commitments_valid=not issues,
        snapshot_issues=issues,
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
        CollateralCommitment(c.commitment_id, c.strategy_id, c.symbol, c.sector, c.amount)
        for c in (snapshot.commitments if snapshot.commitments_valid else [])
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
    event_gate: Optional[EventGateResult] = None
    selected_contract: Optional[SelectedOptionContract] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "signal": self.signal.to_dict(),
            "gates": self.gates.to_dict(),
            "allocation": self.allocation.to_dict() if self.allocation is not None else None,
            "strategy_track05_id": self.strategy_track05_id,
            "registry_strategy_id": self.registry_strategy_id,
            "mode_label": CANONICAL_MODE_LABEL,
            "orders_enabled": False,
            "event_gate": self.event_gate.to_dict() if self.event_gate is not None else None,
            "selected_contract": self.selected_contract.to_dict() if self.selected_contract is not None else None,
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
    event_gate_input: Optional[Mapping[str, Any]] = None,
    event_gate_result: Optional[EventGateResult] = None,
    selected_contract: Optional[SelectedOptionContract] = None,
) -> BridgedSignal:
    """Run PR F gates, PR E allocator and the signal engine for one candidate (advisory)."""
    register_track05_top4()
    registry_id = reg.normalize_strategy_id(strategy_track05_id)
    snap = snapshot
    snap_as_of = _parse_date(snap.as_of_date) if snap is not None else None
    ledger_ok = snap is not None and bool(snap.commitments_valid)

    gate_input = RiskGateInput(
        as_of_date=snap_as_of,
        vix=vix,
        vix3m=vix3m,
        recent_regime_closes=recent_regime_closes,
        nav=snap.nav if snap else None,
        existing_stock_value=snap.existing_stock_value if snap else None,
        settled_cash=snap.settled_cash if snap else None,
        short_put_assignment_reserve=snap.short_put_assignment_reserve if snap else None,
        open_net_new_risk=(
            (snap.open_option_collateral + (snap.short_put_assignment_reserve or 0.0))
            if snap
            and ledger_ok
            and snap.open_option_collateral is not None
            and snap.short_put_assignment_reserve is not None
            else None
        ),
        proposed_risk=proposed_risk,
    )
    gates = evaluate_risk_regime_gates(gate_input, gate_config)

    allocation: Optional[AllocationDecision] = None
    if snap is not None and ledger_ok:
        state = snapshot_to_capital_state(
            snap,
            regime=signal_input.regime,
            vix_ratio=gates.vix_ratio,
            non_risk_off_closes=gates.non_risk_off_closes,
            after_pce_gate=(
                snap_as_of >= (gate_config or RiskGateConfig()).pce_unlock_date if snap_as_of else None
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
    if snap is not None and not ledger_ok:
        codes.append(CODE_SNAPSHOT_MALFORMED_COMMITMENTS)
    elif allocation is None:
        codes.append("SNAPSHOT_MISSING")
    elif not allocation.approved:
        codes.extend(c for c in allocation.reason_codes if c not in codes)

    ev_res = event_gate_result
    if ev_res is None and event_gate_input is not None:
        ev_res = evaluate_event_gate(event_gate_input)
    eff_regime = signal_input.regime
    if ev_res is not None:
        eff_regime = tighten_regime(eff_regime, ev_res.regime_override)
        if not ev_res.allow_entry:
            allowed = False
            codes.extend(c for c in ev_res.reasons if c not in codes)
    if selected_contract is not None:
        if not selected_contract.data_fresh or not selected_contract.available:
            allowed = False
            codes.extend(c for c in selected_contract.reason_codes if c not in codes)
    signal_input_copy = replace(signal_input, strategy_id=registry_id, regime=eff_regime)
    signal = evaluate_signal(signal_input_copy, gates_allowed=allowed, gate_reason_codes=codes)
    return BridgedSignal(
        signal=signal,
        gates=gates,
        allocation=allocation,
        strategy_track05_id=strategy_track05_id,
        registry_strategy_id=registry_id,
        event_gate=ev_res,
        selected_contract=selected_contract,
    )
