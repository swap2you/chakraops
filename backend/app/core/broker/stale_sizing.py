# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""R64: block CSP/new sizing helpers when broker collateral is stale or untrusted."""

from __future__ import annotations

from typing import Any, Dict, Optional


CONSTRAINT_BROKER_COLLATERAL_STALE = "BROKER_COLLATERAL_STALE"
CONSTRAINT_BROKER_AUTH_UNTRUSTED = "BROKER_AUTH_UNTRUSTED"
CONSTRAINT_RECONCILE_MISSING = "RECONCILE_MISSING"
CONSTRAINT_RECONCILE_STALE = "RECONCILE_STALE"
CONSTRAINT_RECONCILE_MISMATCH = "RECONCILE_MISMATCH"

_UNSET = object()


def broker_collateral_trusted(
    *,
    status: Optional[str] = None,
    stale: bool = False,
    read_only_available: bool = False,
) -> bool:
    """True when live/read-only broker collateral may be used for sizing."""
    if stale:
        return False
    st = (status or "").strip().upper()
    if st in {"STALE", "ERROR", "UNAUTHENTICATED", "AUTH_REQUIRED"}:
        return False
    if st == "READ_ONLY_AVAILABLE" and read_only_available:
        return True
    return False


def reconciliation_fail_closed(report: Any = None, *, account_alias: str = "") -> Dict[str, Any]:
    """Fail closed when a reconcile.v2 receipt is missing, stale, or not matched.

    ``report`` is a receipt dict. None is missing. This never enables orders.
    """
    alias = account_alias
    constraints: list[str] = []
    if not isinstance(report, dict) or not report:
        status = "MISSING"
        stale = True
        constraints.append(CONSTRAINT_RECONCILE_MISSING)
        review_count = 0
    else:
        alias = str(report.get("account_alias") or account_alias)
        status = str(report.get("status") or "").upper()
        stale = bool(report.get("stale")) or status == "STALE"
        try:
            review_count = int(report.get("review_count") or 0)
        except (TypeError, ValueError):
            review_count = 0
        if status in {"", "MISSING", "NO_BROKER"}:
            constraints.append(CONSTRAINT_RECONCILE_MISSING)
        if stale:
            constraints.append(CONSTRAINT_RECONCILE_STALE)
        mismatched = status in {"REVIEW", "ERROR", "MISMATCH"} or review_count > 0
        if mismatched and CONSTRAINT_RECONCILE_MISSING not in constraints:
            constraints.append(CONSTRAINT_RECONCILE_MISMATCH)
        elif status not in {"OK", "STALE", "REVIEW", "ERROR", "MISSING", "NO_BROKER", "MISMATCH", ""}:
            constraints.append(CONSTRAINT_RECONCILE_MISMATCH)
    allowed = not constraints
    return {
        "allowed": allowed,
        "constraints": constraints,
        "status": status,
        "stale": stale,
        "account_alias": alias,
        "review_count": review_count,
        "reason": "RECONCILE_OK" if allowed else constraints[0],
        "trade_execution": False,
        "broker_writes": False,
    }


def sizing_block_for_stale_collateral(
    *,
    status: Optional[str] = None,
    stale: bool = False,
    read_only_available: bool = False,
    strategy: str = "CSP",
    account_alias: str = "acct_individual",
    reconcile_report: Any = _UNSET,
) -> Dict[str, Any]:
    """Return sizing gate payload. Never enables trade execution.

    When blocked, recommended size is zero and constraints list why.
    """
    strat = (strategy or "").strip().upper() or "CSP"
    trusted = broker_collateral_trusted(
        status=status,
        stale=stale,
        read_only_available=read_only_available,
    )
    constraints = []
    if stale or (status or "").strip().upper() == "STALE":
        constraints.append(CONSTRAINT_BROKER_COLLATERAL_STALE)
    if (status or "").strip().upper() in {"UNAUTHENTICATED", "AUTH_REQUIRED", "ERROR"}:
        constraints.append(CONSTRAINT_BROKER_AUTH_UNTRUSTED)
    if not read_only_available and (status or "").strip().upper() != "READ_ONLY_AVAILABLE":
        if CONSTRAINT_BROKER_AUTH_UNTRUSTED not in constraints:
            constraints.append(CONSTRAINT_BROKER_AUTH_UNTRUSTED)

    if reconcile_report is _UNSET:
        try:
            from app.core.broker.snapshot_store import load_reconcile_receipt

            reconcile_report = load_reconcile_receipt(account_alias)
        except Exception:
            reconcile_report = None
    reconcile_gate = reconciliation_fail_closed(reconcile_report, account_alias=account_alias)
    for code in reconcile_gate["constraints"]:
        if code not in constraints:
            constraints.append(code)

    blocked = (not trusted) or (not reconcile_gate["allowed"])
    if blocked and not constraints:
        constraints.append(CONSTRAINT_RECONCILE_MISSING)
    return {
        "blocked": blocked,
        "trusted_collateral": trusted,
        "recommended_contracts": 0 if blocked else None,
        "recommended_qty": 0 if blocked else None,
        "sizing_constraints_hit": constraints if blocked else [],
        "reason": (
            "Broker collateral or reconciliation is not current — CSP/new sizing blocked"
            if blocked
            else "Broker collateral trusted for advisory sizing"
        ),
        "strategy": strat,
        "account_alias": account_alias,
        "reconciliation_allowed": bool(reconcile_gate["allowed"]),
        "reconciliation_status": reconcile_gate["status"],
        "reconciliation_constraints": list(reconcile_gate["constraints"]),
        "manual_only": True,
        "trade_execution": False,
        "broker_writes": False,
    }
