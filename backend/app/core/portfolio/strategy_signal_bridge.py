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
from app.core.decision_engine.round4_rules import check_round4_entry
from app.core.decision_engine.round5_soft_bands import (
    CODE_CASH_FLOOR_BREACH,
    PERMANENT_CASH_FLOOR,
    LotEnvelopeTracker,
)
from app.core.gates.event_blackout_gate import (
    EventGateResult,
    EventReason,
    evaluate_event_gate,
    fail_closed_result,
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
    # N2: option contracts represented by this row (short-call rows); None = unknown
    quantity: Optional[float] = None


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
    # N4: True only when the broker reported an empty equity list with market value 0
    equity_shares_known_zero: bool = False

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


_PENDING_ORDER_STATES = frozenset({"queued", "unconfirmed", "confirmed", "partially_filled", "pending", "open"})


def broker_snapshot_to_account_snapshot(
    broker_snap: BrokerSnapshot,
    *,
    reconcile_receipt: Optional[Mapping[str, Any]] = None,
    as_of_date: Optional[date] = None,
    max_age_seconds: float = DEFAULT_BROKER_SNAPSHOT_MAX_AGE_SEC,
    now_utc: Optional[datetime] = None,
    sector_map: Optional[Mapping[str, str]] = None,
    margin_borrowed: Optional[float] = None,
) -> BrokerAccountSnapshot:
    """Adapt a read-only BrokerSnapshot (R52 / Robinhood MCP) into BrokerAccountSnapshot.

    Hardened fail-closed invariants (NOR-5):
    - P1-6: Never skips short puts with unknown quantity or unknown side; counts pending
      orders toward committed risk; handles non-object rows cleanly without AttributeError.
    - P2-2: Emits existing_stock ledger rows from equity_positions for PR E reconciliation.
    - P2-3: Unknown margin_borrowed stays None (fails closed; never assumes $0).
    - P2-4: Invalid equity market_value or empty list with missing market_value fails closed.
    """
    issues: List[str] = []
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    fetched_dt = _parse_iso_utc(getattr(broker_snap, "fetched_at", None))
    if fetched_dt is None:
        issues.append("broker_snapshot_timestamp_missing")
    else:
        age = (now - fetched_dt).total_seconds()
        if age < -60.0:
            issues.append("broker_snapshot_timestamp_future")
        elif age > max_age_seconds:
            issues.append("broker_snapshot_stale")
    if getattr(broker_snap, "stale", False) or str(getattr(broker_snap, "freshness", "") or "").lower() == "stale":
        issues.append("broker_snapshot_marked_stale")
    if getattr(broker_snap, "errors", None):
        issues.append("broker_snapshot_has_errors")
    balances = getattr(broker_snap, "balances", None)
    if (
        balances is None
        or str(getattr(broker_snap, "completeness", "") or "").lower() == "empty"
        or (hasattr(balances, "looks_like_zero_wipe") and balances.looks_like_zero_wipe())
    ):
        issues.append("broker_snapshot_empty_or_zero_wipe")

    sectors = {str(k).upper(): str(v) for k, v in (sector_map or {}).items()}
    commitments: List[SnapshotCommitment] = []

    # P1-6 + P2-2 + P2-4: Equity positions -> stock_val + existing_stock ledger rows
    stock_val: Optional[float] = None
    equity_rows_empty_zero = False
    raw_equities = getattr(broker_snap, "equity_positions", None)
    if not isinstance(raw_equities, list):
        issues.append("equity_positions_malformed")
    elif raw_equities:
        mv_sum = 0.0
        mv_ok = True
        for idx, eq in enumerate(raw_equities):
            if not hasattr(eq, "symbol") or not hasattr(eq, "market_value"):
                issues.append(f"equity_{idx}_not_object")
                mv_ok = False
                continue
            sym = str(getattr(eq, "symbol", "") or "").strip().upper()
            mv = _num(getattr(eq, "market_value", None))
            if not sym or mv is None or mv < 0.0:
                issues.append(f"equity_{idx}_invalid_market_value")
                mv_ok = False
                continue
            mv_sum += mv
            # N4: preserve share quantity so CC coverage can be reconciled against the broker
            eq_qty = _num(getattr(eq, "quantity", None))
            eq_side = str(getattr(eq, "side", "long") or "long").strip().lower()
            if eq_qty is None or eq_qty < 0.0:
                issues.append(f"equity_{idx}_unknown_quantity")
                eq_qty = None
            elif eq_side not in {"long", ""}:
                issues.append(f"equity_{idx}_not_long")
                eq_qty = None
            commitments.append(
                SnapshotCommitment(
                    commitment_id=f"rh_stock_{idx}_{sym}",
                    strategy_id="existing_stock",
                    symbol=sym,
                    sector=sectors.get(sym, "UNKNOWN"),
                    amount=round(mv, 2),
                    quantity=eq_qty,
                )
            )
        stock_val = round(mv_sum, 2) if mv_ok else None
    else:
        # P2-4: Empty equity list with balances.market_value=None stays None (fail-closed)
        bmv = _num(getattr(balances, "market_value", None)) if balances is not None else None
        if bmv is not None and bmv >= 0.0:
            stock_val = round(bmv, 2)
            equity_rows_empty_zero = bmv == 0.0
        else:
            stock_val = None
            issues.append("equity_market_value_unknown")

    # P1-6: Option positions -> short-put assignment reserve & commitments (never drop unknown qty/side)
    short_put_reserve = 0.0
    raw_options = getattr(broker_snap, "option_positions", None)
    if not isinstance(raw_options, list):
        issues.append("option_positions_malformed")
    else:
        for idx, opt in enumerate(raw_options):
            if not hasattr(opt, "option_type") or not hasattr(opt, "side") or not hasattr(opt, "quantity"):
                issues.append(f"option_{idx}_not_object")
                continue
            sym = str(getattr(opt, "symbol", "") or "").strip().upper()
            otype = str(getattr(opt, "option_type", "") or "").strip().lower()
            side = str(getattr(opt, "side", "") or "").strip().lower()
            qty = _num(getattr(opt, "quantity", None))
            strike = _num(getattr(opt, "strike", None))
            if qty is None or qty < 0.0:
                issues.append(f"option_{idx}_unknown_quantity")
                continue
            if qty == 0.0:
                continue
            if otype not in {"put", "call"} or side not in {"short", "long"}:
                issues.append(f"option_{idx}_unknown_side_or_type")
                continue
            if otype == "put" and side == "short":
                if strike is None or strike <= 0.0:
                    issues.append(f"option_{idx}_missing_strike")
                else:
                    short_put_reserve += round(strike * 100.0 * qty, 2)
            elif otype == "call" and side == "short":
                commitments.append(
                    SnapshotCommitment(
                        commitment_id=f"rh_cc_{idx}_{sym}",
                        strategy_id="cc_overlay",
                        symbol=sym,
                        sector=sectors.get(sym, "UNKNOWN"),
                        amount=0.0,
                        # N2: record contracts so CC coverage can be derived from the snapshot
                        quantity=qty if sym else None,
                    )
                )
                if not sym:
                    issues.append(f"option_{idx}_short_call_missing_symbol")

    # P1-6: Pending orders count toward committed risk inside the $40K cap
    raw_orders = getattr(broker_snap, "equity_orders", None)
    if raw_orders is not None and not isinstance(raw_orders, list):
        issues.append("equity_orders_malformed")
    elif isinstance(raw_orders, list):
        for idx, ord_obj in enumerate(raw_orders):
            if not hasattr(ord_obj, "state") or not hasattr(ord_obj, "symbol"):
                issues.append(f"order_{idx}_not_object")
                continue
            state_l = str(getattr(ord_obj, "state", "") or "").strip().lower()
            if state_l and state_l not in _PENDING_ORDER_STATES:
                continue
            meta = getattr(ord_obj, "meta", None) or {}
            ord_risk = _num(meta.get("notional") or meta.get("max_loss") or meta.get("collateral"))
            if ord_risk is None:
                o_qty = _num(getattr(ord_obj, "quantity", None))
                o_px = _num(meta.get("limit_price") or meta.get("price"))
                if o_qty is not None and o_qty > 0 and o_px is not None and o_px > 0:
                    ord_risk = round(o_qty * o_px, 2)
            if ord_risk is None or ord_risk < 0.0:
                issues.append(f"pending_order_{idx}_risk_unknown")
                continue
            sym = str(getattr(ord_obj, "symbol", "") or "").strip().upper()
            commitments.append(
                SnapshotCommitment(
                    commitment_id=f"rh_pending_{idx}_{sym}",
                    strategy_id="wheel_csp",
                    symbol=sym or "PENDING",
                    sector=sectors.get(sym, "UNKNOWN"),
                    amount=round(ord_risk, 2),
                )
            )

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
    alias = str(getattr(broker_snap, "account_alias", "unknown") or "unknown").strip() or "unknown"
    return BrokerAccountSnapshot(
        as_of_date=eff_as_of,
        nav=_num(getattr(balances, "equity", None)) if balances is not None else None,
        existing_stock_value=stock_val,
        settled_cash=_num(getattr(balances, "cash", None)) if balances is not None else None,
        short_put_assignment_reserve=round(short_put_reserve, 2) if not issues else None,
        holdings_reconciled=reconciled,
        margin_borrowed=_num(margin_borrowed),
        commitments=commitments,
        source=f"robinhood_snapshot:{alias}",
        read_only=True,
        commitments_valid=not issues,
        snapshot_issues=issues,
        equity_shares_known_zero=equity_rows_empty_zero and not issues,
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
    margin_borrowed: Optional[float] = None,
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
            margin_borrowed=margin_borrowed,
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
            margin_borrowed=margin_borrowed,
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
                quantity=_num(c.get("quantity")),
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


_SHORT_CALL_STRATEGY_IDS = frozenset(
    {"cc_overlay", "covered_call_overlay", "cc", "covered_call", "cc_repair", "short_call", "existing_short_call"}
)

CODE_CONTRACT_SYMBOL_MISMATCH = "ORATS_CONTRACT_SYMBOL_MISMATCH"
CODE_CONTRACT_STRATEGY_MISMATCH = "ORATS_CONTRACT_STRATEGY_MISMATCH"
CODE_CC_SHORT_CALLS_UNKNOWN = "CC_EXISTING_SHORT_CALLS_UNKNOWN"
CODE_CC_BASIS_UNKNOWN = "CC_COST_BASIS_UNKNOWN"
CODE_CC_CONTRACT_STRIKE_INVALID = "CC_CONTRACT_STRIKE_INVALID"
CODE_CC_BELOW_BASIS = "CC_STRIKE_BELOW_COST_BASIS"
CODE_CC_CONTRACT_QTY_UNCOVERED = "CC_CONTRACT_QTY_EXCEEDS_UNCOVERED"


def _canon_strategy(value: Any) -> Optional[str]:
    raw = str(value or "").strip().lower()
    if not raw:
        return None
    return reg.normalize_strategy_id(raw)


def reconciled_short_call_contracts(snapshot: Optional[BrokerAccountSnapshot], symbol: Any) -> Optional[int]:
    # N2: count existing short-call contracts on symbol from reconciled commitments.
    # Returns 0 only when the snapshot is reconciled, its ledger is valid, and no
    # short-call row exists for the symbol. Returns None (unknown) otherwise.
    sym = str(symbol or "").strip().upper()
    if snapshot is None or not sym:
        return None
    if snapshot.holdings_reconciled is not True or not snapshot.commitments_valid:
        return None
    if not isinstance(snapshot.commitments, list):
        return None
    total = 0
    for c in snapshot.commitments:
        if not isinstance(c, SnapshotCommitment):
            return None
        sid = str(c.strategy_id or "").strip().lower()
        if sid not in _SHORT_CALL_STRATEGY_IDS:
            continue
        c_sym = str(c.symbol or "").strip().upper()
        if not c_sym:
            return None
        if c_sym != sym:
            continue
        q = _num(c.quantity)
        if q is None or q < 0.0 or q != int(q):
            return None
        total += int(q)
    return total


_STOCK_STRATEGY_IDS = frozenset({"existing_stock", "stock", "shares", "held_stock"})

CODE_CC_HELD_SHARES_UNKNOWN = "CC_HELD_SHARES_UNRECONCILED"
CODE_CC_HELD_SHARES_MISMATCH = "CC_HELD_SHARES_MISMATCH"
CODE_CONTRACT_QTY_INVALID = "ORATS_CONTRACT_QTY_INVALID"
CODE_CONTRACT_OPTION_TYPE_MISMATCH = "ORATS_CONTRACT_OPTION_TYPE_MISMATCH"


def reconciled_held_shares(snapshot: Optional[BrokerAccountSnapshot], symbol: Any) -> Optional[float]:
    """N4: shares of the symbol held at the broker, from reconciled existing_stock rows.

    Returns 0.0 only when the ledger is reconciled/valid and explicitly shows no shares
    of the symbol. Returns None (unknown) when unreconciled, ledger invalid, or any
    existing_stock row lacks a valid non-negative share quantity.
    """
    sym = str(symbol or "").strip().upper()
    if snapshot is None or not sym:
        return None
    if snapshot.holdings_reconciled is not True or not snapshot.commitments_valid:
        return None
    if not isinstance(snapshot.commitments, list):
        return None
    total = 0.0
    stock_rows = 0
    for c in snapshot.commitments:
        if not isinstance(c, SnapshotCommitment):
            return None
        sid = str(c.strategy_id or "").strip().lower()
        if sid not in _STOCK_STRATEGY_IDS:
            continue
        stock_rows += 1
        c_sym = str(c.symbol or "").strip().upper()
        if not c_sym:
            return None
        q = _num(c.quantity)
        if q is None or q < 0.0:
            return None
        if c_sym == sym:
            total += q
    if stock_rows == 0 and not snapshot.equity_shares_known_zero:
        esv = _num(snapshot.existing_stock_value)
        if esv is None or esv != 0.0:
            return None
    return total


def _valid_contract_quantity(value: Any) -> bool:
    """P2-A: contract quantity must be a positive integer (not None/bool/NaN/non-int)."""
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 1
    if isinstance(value, float):
        return math.isfinite(value) and value >= 1.0 and value == int(value)
    return False


def _contract_option_type_ok(strategy: Optional[str], contract: Any) -> bool:
    """P2-B: option_type (and legs for multi-leg strategies) must match the strategy."""
    otype = str(getattr(contract, "option_type", "") or "").strip().upper()
    instrument = str(getattr(contract, "instrument", "") or "").strip().lower()
    if strategy == reg.STRATEGY_WHEEL_CSP:
        return otype == "PUT" and instrument in {"option", ""}
    if strategy == reg.STRATEGY_COVERED_CALL_OVERLAY:
        return otype == "CALL" and instrument in {"option", ""}
    if strategy == reg.STRATEGY_XSP_VERTICAL_CREDIT_SPREAD:
        if otype != "PUT" or instrument not in {"spread", ""}:
            return False
        short_k = _num(getattr(contract, "short_strike", None))
        long_k = _num(getattr(contract, "long_strike", None))
        return short_k is not None and long_k is not None and short_k > 0 and 0 < long_k < short_k
    if strategy == reg.STRATEGY_XSP_IRON_CONDOR:
        if otype != "IRON_CONDOR" or instrument not in {"iron_condor", ""}:
            return False
        ps = _num(getattr(contract, "short_strike", None))
        pl = _num(getattr(contract, "long_strike", None))
        cs = _num(getattr(contract, "call_short_strike", None))
        cl = _num(getattr(contract, "call_long_strike", None))
        if None in (ps, pl, cs, cl):
            return False
        return pl > 0 and pl < ps and ps < cs and cs < cl
    return False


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
    lot_tracker: Optional[LotEnvelopeTracker] = None,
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

    # P1-1: Event-blackout gate is MANDATORY; omitting it fails closed (EARNINGS_DATE_UNKNOWN)
    ev_res = event_gate_result
    if ev_res is None:
        if event_gate_input is not None:
            ev_res = evaluate_event_gate(event_gate_input)
        else:
            ev_res = replace(
                fail_closed_result(
                    strategy_track05_id,
                    signal_input.symbol,
                    datetime.now(timezone.utc),
                    EventReason.EARNINGS_DATE_UNKNOWN,
                ),
                regime_override="NONE",
            )
    eff_regime = tighten_regime(signal_input.regime, ev_res.regime_override)
    if not ev_res.allow_entry:
        allowed = False
        codes.extend(c for c in ev_res.reasons if c not in codes)

    # P1-2 & P2-5: ORATS freshness-verified contract + Round 4 entry check are MANDATORY for entries
    if selected_contract is None:
        allowed = False
        if "ORATS_CONTRACT_MISSING" not in codes:
            codes.append("ORATS_CONTRACT_MISSING")
    else:
        c_ml = _num(selected_contract.max_loss)
        c_col = _num(selected_contract.collateral)
        if not selected_contract.data_fresh or not selected_contract.available:
            allowed = False
            codes.extend(c for c in selected_contract.reason_codes if c not in codes)
        elif c_ml is None or c_ml < 0.0 or c_col is None or c_col < 0.0:
            allowed = False
            if "ORATS_CONTRACT_INVALID" not in codes:
                codes.append("ORATS_CONTRACT_INVALID")
        else:
            r4_chk = check_round4_entry(
                strategy_track05_id,
                dte=selected_contract.dte,
                abs_delta=selected_contract.short_delta,
                vix=vix,
                regime=eff_regime,
                is_repair=bool(signal_input.is_repair),
                credit=selected_contract.limit_price,
                width=selected_contract.width,
            )
            if not r4_chk.allowed:
                allowed = False
                codes.extend(c for c in r4_chk.reason_codes if c not in codes)

    # P2-11: Permanent $72K cash reserve floor enforced directly (independent of NAV < $180K)
    if snap is not None and ledger_ok and snap.unencumbered_cash is not None and _num(proposed_risk) is not None:
        if (snap.unencumbered_cash - float(proposed_risk)) < PERMANENT_CASH_FLOOR - 1e-6:
            allowed = False
            if CODE_CASH_FLOOR_BREACH not in codes:
                codes.append(CODE_CASH_FLOOR_BREACH)

    # P2-1: Optional per-lot envelope tracker wired into bridge
    if lot_tracker is not None and _num(proposed_risk) is not None:
        lot_chk = lot_tracker.check_add_lot(
            float(proposed_risk),
            symbol=signal_input.symbol,
            hard_gates_passed=allowed,
            margin_borrowed=snap.margin_borrowed if snap is not None else None,
            unencumbered_cash=snap.unencumbered_cash if snap is not None else None,
            at_or_above_cost=signal_input.at_or_above_cost,
        )
        if not lot_chk.approved:
            allowed = False
            codes.extend(c for c in lot_chk.reason_codes if c not in codes)

    # N3: bind the selected contract to this signal (symbol + canonical strategy)
    if selected_contract is not None:
        sig_sym = str(signal_input.symbol or "").strip().upper()
        con_sym = str(getattr(selected_contract, "symbol", "") or "").strip().upper()
        if not sig_sym or not con_sym or sig_sym != con_sym:
            allowed = False
            if CODE_CONTRACT_SYMBOL_MISMATCH not in codes:
                codes.append(CODE_CONTRACT_SYMBOL_MISMATCH)
        con_strat = _canon_strategy(getattr(selected_contract, "strategy_id", None))
        track_strat = _canon_strategy(strategy_track05_id)
        inp_strat = _canon_strategy(getattr(signal_input, "strategy_id", None))
        if (
            con_strat is None
            or track_strat is None
            or con_strat != track_strat
            or (inp_strat is not None and inp_strat != con_strat)
        ):
            allowed = False
            if CODE_CONTRACT_STRATEGY_MISMATCH not in codes:
                codes.append(CODE_CONTRACT_STRATEGY_MISMATCH)

        # P2-A: contract quantity must be a valid positive integer
        if not _valid_contract_quantity(getattr(selected_contract, "quantity", None)):
            allowed = False
            if CODE_CONTRACT_QTY_INVALID not in codes:
                codes.append(CODE_CONTRACT_QTY_INVALID)

        # P2-B: option type (and legs) must match the strategy
        if not _contract_option_type_ok(track_strat, selected_contract):
            allowed = False
            if CODE_CONTRACT_OPTION_TYPE_MISMATCH not in codes:
                codes.append(CODE_CONTRACT_OPTION_TYPE_MISMATCH)

    # N1 + N2: covered-call entries are bound to the CONTRACT strike and reconciled short calls
    cc_existing_short_calls = signal_input.existing_short_calls
    cc_held_shares = signal_input.held_shares
    is_cc_entry = (
        _canon_strategy(strategy_track05_id) == reg.STRATEGY_COVERED_CALL_OVERLAY
        and str(signal_input.position_state or "").strip().upper() == "OPEN_SHARES"
    )
    if is_cc_entry:
        # N4: bind held shares to the reconciled broker snapshot; caller can never overstate
        snap_hs = reconciled_held_shares(snap, signal_input.symbol)
        inp_hs_raw = signal_input.held_shares
        inp_hs = _num(inp_hs_raw)
        if snap_hs is None:
            cc_held_shares = None
            allowed = False
            if CODE_CC_HELD_SHARES_UNKNOWN not in codes:
                codes.append(CODE_CC_HELD_SHARES_UNKNOWN)
        elif inp_hs_raw is None:
            cc_held_shares = None  # P1-5: omitted caller shares stay fail-closed
        elif inp_hs is None or inp_hs < 0.0:
            cc_held_shares = inp_hs_raw  # invalid caller value -> calibration fails closed
        else:
            cc_held_shares = min(inp_hs, snap_hs)
            if inp_hs > snap_hs + 1e-9:
                allowed = False
                if CODE_CC_HELD_SHARES_MISMATCH not in codes:
                    codes.append(CODE_CC_HELD_SHARES_MISMATCH)

        derived_sc = reconciled_short_call_contracts(snap, signal_input.symbol)
        inp_sc = signal_input.existing_short_calls
        inp_sc_num = _num(inp_sc)
        if inp_sc is not None and (inp_sc_num is None or inp_sc_num < 0.0 or inp_sc_num != int(inp_sc_num)):
            cc_existing_short_calls = None
        elif derived_sc is None:
            cc_existing_short_calls = None
        elif inp_sc is None:
            cc_existing_short_calls = derived_sc
        else:
            # never trust an input that understates the broker's short calls
            cc_existing_short_calls = max(int(inp_sc_num), derived_sc)
        if cc_existing_short_calls is None:
            allowed = False
            if CODE_CC_SHORT_CALLS_UNKNOWN not in codes:
                codes.append(CODE_CC_SHORT_CALLS_UNKNOWN)

        basis = _num(signal_input.cost_basis)
        if basis is None or basis <= 0.0:
            allowed = False
            if CODE_CC_BASIS_UNKNOWN not in codes:
                codes.append(CODE_CC_BASIS_UNKNOWN)
        if selected_contract is not None:
            c_strike = _num(getattr(selected_contract, "short_strike", None))
            if c_strike is None or c_strike <= 0.0:
                allowed = False
                if CODE_CC_CONTRACT_STRIKE_INVALID not in codes:
                    codes.append(CODE_CC_CONTRACT_STRIKE_INVALID)
            elif basis is not None and basis > 0.0 and c_strike < basis:
                allowed = False
                if CODE_CC_BELOW_BASIS not in codes:
                    codes.append(CODE_CC_BELOW_BASIS)
            hs_num = _num(cc_held_shares)
            c_qty = _num(getattr(selected_contract, "quantity", None))
            if (
                hs_num is not None
                and cc_existing_short_calls is not None
                and c_qty is not None
                and c_qty > 0
            ):
                uncovered_contracts = (int(hs_num) - int(cc_existing_short_calls) * 100) // 100
                if c_qty > uncovered_contracts:
                    allowed = False
                    if CODE_CC_CONTRACT_QTY_UNCOVERED not in codes:
                        codes.append(CODE_CC_CONTRACT_QTY_UNCOVERED)

    signal_input_copy = replace(
        signal_input,
        strategy_id=registry_id,
        regime=eff_regime,
        existing_short_calls=cc_existing_short_calls,
        held_shares=cc_held_shares,
    )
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
