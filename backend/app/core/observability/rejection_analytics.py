# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""Rejection analytics and heatmaps (Phase 5.2).

Aggregate rejection reasons across symbols and time.
Stages: REGIME, ENVIRONMENT, SELECTION, PORTFOLIO.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional

# DecisionSnapshot may be dataclass or dict
from app.signals.decision_snapshot import DecisionSnapshot

# Stage buckets for analytics (Phase 5.2)
STAGES = ("REGIME", "ENVIRONMENT", "SELECTION", "PORTFOLIO")


def _code_to_stage(code: str) -> str:
    """Map rejection code to stage: REGIME, ENVIRONMENT, SELECTION, PORTFOLIO."""
    c = (code or "").strip().upper()
    # REGIME: volatility / snapshot / execution gate (no signals, stale)
    if c in ("SNAPSHOT_STALE", "SNAPSHOT_AS_OF_INVALID", "NO_SYMBOLS_EVALUATED", "NO_SELECTED_SIGNALS"):
        if c == "NO_SELECTED_SIGNALS":
            return "SELECTION"  # no signals selected is selection funnel
        return "REGIME"
    # ENVIRONMENT: earnings, macro, session, data completeness
    if c in (
        "EARNINGS_WINDOW", "EX_DIVIDEND_WINDOW", "EVENT_CLEARANCE_UNVERIFIED", "EVENT_TRAP_BLOCKED",
        "MACRO_EVENT_WINDOW", "SHORT_SESSION", "INSUFFICIENT_TRADING_DAYS", "DATA_INCOMPLETE",
        # PR G: Ren & Kai fail-closed event-blackout codes
        "EARNINGS_EXPIRY_SPANS", "EARNINGS_DATE_UNKNOWN", "IV_CRUSH_DISABLED",
        "EXDIV_EARLY_ASSIGNMENT_RISK", "DIVIDEND_DATA_UNKNOWN",
        "FDA_BINARY_EXCLUDED", "FDA_DECISION_WINDOW",
        "CORPORATE_EVENT_WINDOW", "REGULATORY_RULING_WINDOW",
        "MACRO_TIER1_WINDOW", "MACRO_CALENDAR_UNAVAILABLE", "OPEX_WINDOW",
        "GEO_TIER_A_COOLING_OFF", "EVENT_DATA_STALE", "ROLL_RISK_INCREASING",
        "ORATS_CHAIN_STALE_OR_INVALID", "ORATS_CHAIN_UNAVAILABLE",
    ):
        return "ENVIRONMENT"
    # PORTFOLIO: caps
    if c in (
        "MAX_POSITIONS", "RISK_BUDGET", "SECTOR_CAP", "DELTA_EXPOSURE",
        "RECONCILE_MISSING", "RECONCILE_SCHEMA_INVALID", "RECONCILE_STALE",
        "RECONCILE_NOT_OK", "RECONCILE_COLLATERAL_UNVERIFIED",
        # PR E shared collateral allocator
        "HOLDINGS_UNRECONCILED", "SETTLED_CASH_UNKNOWN", "CAPITAL_STATE_INVALID",
        "MARGIN_BORROWING_DETECTED", "DEPLOYED_CAP", "RESERVE_FLOOR",
        "TRANCHE_NOT_RELEASED", "TRANCHE_CAP", "SLEEVE_CAP", "SINGLE_NAME_CAP",
        "COLLATERAL_DOUBLE_COUNT", "COLLATERAL_UNVERIFIED",
    ):
        return "PORTFOLIO"
    # SELECTION: context gating, confidence, generation exclusions
    if c in (
        "IV_RANK_LOW_SELL", "IV_RANK_HIGH_SELL", "IV_RANK_HIGH_BUY",
        "EXPECTED_MOVE_EXCEEDS_STRIKE_DISTANCE", "EVENT_WITHIN_WINDOW",
        "CONFIDENCE_BELOW_THRESHOLD", "CHAIN_FETCH", "NORMALIZATION",
        "CSP_GENERATION", "CC_GENERATION", "NO_EXPIRATIONS", "NO_OPTIONS_FOR_SYMBOL",
        "NO_EXPIRY_IN_DTE_WINDOW", "NO_LIQUID_PUTS", "NO_LIQUID_CALLS",
        "NO_STRIKES_IN_OTM_RANGE", "NO_STRIKES_IN_DELTA_RANGE", "NO_UNDERLYING_PRICE",
        "MISSING_REQUIRED_FIELD", "INVALID_EXPIRY", "INVALID_STRIKE",
        "SIGNAL_SCORE_BELOW_MIN", "SELECTED_COUNT_EXCEEDS_MAX",
        "REJECTED_DUE_TO_DELTA",
    ):
        return "SELECTION"
    if c in (
        "REGIME_RISK_OFF", "REGIME_UNKNOWN", "REGIME_VIX_UNVERIFIED", "REGIME_VIX_BACKWARDATION",
        "REGIME_NOT_ALLOWED", "REGIME_TREND_UNVERIFIED", "REGIME_SPY_BELOW_EMA200",
        "REGIME_CONFLICT", "NOT_EVALUATED", "EVALUATION_ERROR",
        "GEO_TIER_B_RISK_OFF", "FLOOR_REGIME_RISK_OFF", "XSP_IC_REQUIRES_RISK_ON",
    ):
        return "REGIME"
    if c in ("EARNINGS_BLOCK",):
        return "ENVIRONMENT"
    if c in ("NO_HOLDINGS",):
        return "PORTFOLIO"
    return "SELECTION"  # default unknown to SELECTION


_UNSAFE_CODE_PREFIXES = ("FAIL_", "WARN_", "PASS_")
_CODE_CLEAN_RE = re.compile(r"[^A-Z0-9_]")


def _ui_safe_code(value: Any) -> str:
    """Machine code safe for decision artifacts and UI payloads."""
    raw = str(value or "").strip().upper().replace(" ", "_")
    for prefix in _UNSAFE_CODE_PREFIXES:
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break
    raw = _CODE_CLEAN_RE.sub("_", raw).strip("_")
    return raw or "UNKNOWN"


def artifact_v2_to_rejection_snapshot(artifact: Any) -> Dict[str, Any]:
    """Convert a DecisionArtifactV2 (or its dict) into a summarize_rejections snapshot."""
    data = artifact.to_dict() if hasattr(artifact, "to_dict") else _as_dict(artifact)
    symbols = data.get("symbols") or []
    exclusions: List[Dict[str, Any]] = []
    selected = {"ELIGIBLE"}

    for row in symbols:
        sym = row if isinstance(row, dict) else _as_dict(row)
        symbol = _ui_safe_code(sym.get("symbol") or "UNKNOWN")
        verdict = str(sym.get("verdict") or sym.get("final_verdict") or "").strip().upper()
        codes = [_ui_safe_code(code) for code in (sym.get("primary_reason_codes") or []) if str(code or "").strip()]
        if not codes and sym.get("primary_reason"):
            try:
                from app.core.eval.decision_artifact_v2 import _reason_string_to_codes

                codes = [_ui_safe_code(code) for code in _reason_string_to_codes(sym.get("primary_reason"))]
            except Exception:
                codes = []
        try:
            delta_n = int(sym.get("rejected_due_to_delta_count") or 0)
        except (TypeError, ValueError):
            delta_n = 0
        if delta_n > 0:
            codes = [code for code in codes if code != "REJECTED_DUE_TO_DELTA"]
            codes.extend(["REJECTED_DUE_TO_DELTA"] * delta_n)
        if verdict not in selected and not codes:
            codes = ["UNKNOWN"]
        if verdict in selected:
            continue
        for code in codes:
            exclusions.append({"code": code, "rule": code, "symbol": symbol})

    gates = data.get("gates_by_symbol") or {}
    if isinstance(gates, dict):
        for symbol, rows in gates.items():
            safe_symbol = _ui_safe_code(symbol)
            for gate in rows or []:
                gate_row = gate if isinstance(gate, dict) else _as_dict(gate)
                if str(gate_row.get("status") or "").strip().upper() != "FAIL":
                    continue
                raw_code = gate_row.get("gate_code") or gate_row.get("code") or gate_row.get("name") or "UNKNOWN"
                try:
                    from app.core.eval.decision_artifact_v2 import gate_name_to_code

                    mapped = gate_name_to_code(str(raw_code))
                except Exception:
                    mapped = str(raw_code)
                exclusions.append({"code": _ui_safe_code(mapped), "rule": _ui_safe_code(mapped), "symbol": safe_symbol})

    earnings = data.get("earnings_by_symbol") or {}
    if isinstance(earnings, dict):
        for symbol, info in earnings.items():
            info_row = info if isinstance(info, dict) else _as_dict(info)
            if info_row.get("earnings_block") is True:
                exclusions.append(
                    {
                        "code": "EARNINGS_WINDOW",
                        "rule": "EARNINGS_WINDOW",
                        "symbol": _ui_safe_code(symbol),
                    }
                )

    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    evaluated = meta.get("evaluated_count_stage1")
    if evaluated is None:
        evaluated = len(symbols)
    try:
        evaluated_n = int(evaluated or 0)
    except (TypeError, ValueError):
        evaluated_n = len(symbols)
    return {
        "exclusions": exclusions,
        "stats": {"symbols_evaluated": evaluated_n},
        "metadata": meta,
    }


def sanitize_rejection_summary(summary: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Code-only summary: no prose, no ``reason`` key, no FAIL_/WARN_/PASS_ tokens."""
    if not isinstance(summary, dict):
        return None
    if summary.get("error") and "by_reason" not in summary and "by_stage" not in summary:
        return None
    by_reason_in = summary.get("by_reason") or {}
    by_reason: Dict[str, int] = {}
    if isinstance(by_reason_in, dict):
        for code, count in by_reason_in.items():
            try:
                by_reason[_ui_safe_code(code)] = by_reason.get(_ui_safe_code(code), 0) + int(count or 0)
            except (TypeError, ValueError):
                continue
    by_stage_in = summary.get("by_stage") or {}
    by_stage = {stage: 0 for stage in STAGES}
    if isinstance(by_stage_in, dict):
        for stage, count in by_stage_in.items():
            key = str(stage or "").strip().upper()
            if key in by_stage:
                try:
                    by_stage[key] = int(count or 0)
                except (TypeError, ValueError):
                    by_stage[key] = 0
    frequency: List[Dict[str, Any]] = []
    for row in summary.get("symbol_frequency") or []:
        if not isinstance(row, dict):
            continue
        try:
            count = int(row.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        frequency.append(
            {
                "symbol": _ui_safe_code(row.get("symbol")),
                "reason_code": _ui_safe_code(row.get("reason_code") or row.get("reason")),
                "count": count,
            }
        )
    as_of = str(summary.get("as_of") or summary.get("date") or "").replace(" ", "T")
    run_id = str(summary.get("run_id") or "").replace(" ", "")
    try:
        symbols_considered = int(summary.get("symbols_considered") or 0)
    except (TypeError, ValueError):
        symbols_considered = 0
    try:
        total = int(summary.get("total_rejections") or 0)
    except (TypeError, ValueError):
        total = sum(by_reason.values())
    safe = {
        "by_reason": by_reason,
        "by_stage": by_stage,
        "symbol_frequency": frequency,
        "symbols_considered": symbols_considered,
        "total_rejections": total,
        "as_of": as_of,
        "date": as_of,
        "run_id": run_id,
        "schema": "rejection_summary.v1",
    }
    return safe


def summarize_decision_artifact_v2(artifact: Any, gate_result: Any = None) -> Dict[str, Any]:
    """Summarize a v2 decision artifact by delegating to ``summarize_rejections``."""
    snapshot = artifact_v2_to_rejection_snapshot(artifact)
    raw = summarize_rejections(snapshot, gate_result)
    meta = snapshot.get("metadata") if isinstance(snapshot.get("metadata"), dict) else {}
    as_of = str(meta.get("evaluation_timestamp_utc") or meta.get("pipeline_timestamp") or "")
    raw["as_of"] = as_of.replace(" ", "T")
    raw["date"] = raw["as_of"]
    raw["run_id"] = str(meta.get("run_id") or "").replace(" ", "")
    safe = sanitize_rejection_summary(raw)
    return safe or {
        "by_reason": {},
        "by_stage": {stage: 0 for stage in STAGES},
        "symbol_frequency": [],
        "symbols_considered": 0,
        "total_rejections": 0,
        "as_of": "",
        "date": "",
        "run_id": "",
        "schema": "rejection_summary.v1",
    }


def _as_dict(obj: Any) -> Dict[str, Any]:
    """Convert DecisionSnapshot or dict to dict."""
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "__dataclass_fields__"):
        from dataclasses import asdict
        return asdict(obj)
    return {}


def summarize_rejections(
    decision_snapshot: DecisionSnapshot | Dict[str, Any],
    gate_result: Any = None,
) -> Dict[str, Any]:
    """Summarize rejection reasons from a decision snapshot (and optional gate result).

    Returns:
    - by_reason: Dict[reason_code, count]
    - by_stage: Dict[stage, count] for REGIME, ENVIRONMENT, SELECTION, PORTFOLIO
    - symbol_frequency: List[Dict] with symbol, reason, count (or symbol -> {reason: count})
    """
    snapshot = _as_dict(decision_snapshot)
    exclusions = snapshot.get("exclusions") or []
    stats = snapshot.get("stats") or {}

    by_reason: Counter = Counter()
    by_stage: Counter = Counter()
    symbol_reasons: Dict[str, Counter] = defaultdict(Counter)

    # From snapshot exclusions (each has rule/code, symbol, stage)
    for excl in exclusions:
        if not isinstance(excl, dict):
            continue
        code = excl.get("rule") or excl.get("code") or "UNKNOWN"
        data = excl.get("data")
        symbol = excl.get("symbol") or excl.get("Symbol") or (data.get("symbol") if isinstance(data, dict) else None) or "UNKNOWN"
        by_reason[code] += 1
        stage = _code_to_stage(code)
        by_stage[stage] += 1
        symbol_reasons[symbol or "UNKNOWN"][code] += 1

    # From gate_result.reasons (execution gate blocking codes)
    if gate_result is not None:
        reasons = getattr(gate_result, "reasons", None) or []
        if isinstance(reasons, list):
            for r in reasons:
                if isinstance(r, str) and r.strip():
                    code = r.strip()
                    by_reason[code] += 1
                    stage = _code_to_stage(code)
                    by_stage[stage] += 1
                    # Gate reasons often apply to "selected" symbol; use generic or leave symbol_frequency from exclusions only
                    symbol_reasons["_gate"][code] += 1

    # Symbol-frequency table: list of {symbol, reason, count}
    symbol_frequency: List[Dict[str, Any]] = []
    for sym, reason_counts in sorted(symbol_reasons.items()):
        for reason, count in reason_counts.most_common():
            symbol_frequency.append({"symbol": sym, "reason": reason, "count": count})

    return {
        "by_reason": dict(by_reason),
        "by_stage": {s: by_stage.get(s, 0) for s in STAGES},
        "symbol_frequency": symbol_frequency,
        "symbols_considered": int(stats.get("symbols_evaluated", 0)),
        "total_rejections": sum(by_reason.values()),
    }


def compute_rejection_heatmap(history: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute heatmap aggregates from a list of daily (or per-run) rejection summaries.

    history: list of dicts from summarize_rejections (each may have by_reason, by_stage, symbol_frequency).

    Returns:
    - dates: list of date/identifier keys if present
    - reason_totals: aggregate count by reason across all history
    - stage_totals: aggregate count by stage
    - symbol_totals: aggregate count by symbol (total rejections per symbol)
    - matrix: optional list of {date, by_reason} for heatmap rows
    """
    reason_totals: Counter = Counter()
    stage_totals: Counter = Counter()
    symbol_totals: Counter = Counter()
    dates: List[str] = []
    matrix: List[Dict[str, Any]] = []

    for i, summary in enumerate(history):
        if not isinstance(summary, dict):
            continue
        date_key = summary.get("date") or summary.get("as_of") or f"run_{i}"
        dates.append(str(date_key))
        by_reason = summary.get("by_reason") or {}
        by_stage = summary.get("by_stage") or {}
        symbol_freq = summary.get("symbol_frequency") or []
        for code, count in by_reason.items():
            reason_totals[code] += count
        for stage, count in by_stage.items():
            stage_totals[stage] += count
        for row in symbol_freq:
            sym = row.get("symbol")
            if sym and sym != "_gate":
                symbol_totals[sym] += int(row.get("count", 0))
        matrix.append({"date": date_key, "by_reason": by_reason})

    return {
        "dates": dates,
        "reason_totals": dict(reason_totals),
        "stage_totals": {s: stage_totals.get(s, 0) for s in STAGES},
        "symbol_totals": dict(symbol_totals),
        "matrix": matrix,
    }
