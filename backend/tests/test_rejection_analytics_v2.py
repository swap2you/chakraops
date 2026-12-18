# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""Live rejection analytics: v2 summary, rolling history, heatmap, and read-only routes."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from app.core.eval.decision_artifact_v2 import DecisionArtifactV2, EarningsInfo, GateEvaluation, SymbolEvalSummary
from app.core.observability.rejection_analytics import (
    artifact_v2_to_rejection_snapshot,
    compute_rejection_heatmap,
    sanitize_rejection_summary,
    summarize_decision_artifact_v2,
    summarize_rejections,
)
from app.core.observability.rejection_history import (
    append_rejection_summary,
    load_rejection_history,
    reset_rejection_history_dir,
    set_rejection_history_dir,
)


def _symbol(symbol: str, verdict: str, codes: list[str], *, delta: int | None = None) -> SymbolEvalSummary:
    return SymbolEvalSummary(
        symbol=symbol,
        verdict=verdict,
        final_verdict=verdict,
        score=40,
        band="D",
        primary_reason=None,
        stage_status="RUN",
        stage1_status="FAIL",
        stage2_status="NOT_RUN",
        provider_status="OK",
        data_freshness=None,
        evaluated_at=None,
        strategy="CSP",
        price=100.0,
        expiration=None,
        has_candidates=False,
        candidate_count=0,
        primary_reason_codes=codes,
        rejected_due_to_delta_count=delta,
    )


def _artifact() -> DecisionArtifactV2:
    return DecisionArtifactV2(
        metadata={
            "artifact_version": "v2",
            "pipeline_timestamp": "2026-12-18T15:00:00Z",
            "evaluation_timestamp_utc": "2026-12-18T15:00:00Z",
            "run_id": "run-1",
            "evaluated_count_stage1": 3,
        },
        symbols=[
            _symbol("AAPL", "BLOCKED", ["FAIL_REGIME_RISK_OFF"]),
            _symbol("MSFT", "HOLD", ["EARNINGS_WINDOW"], delta=2),
            _symbol("NVDA", "ELIGIBLE", ["STOCK_QUALIFIED"]),
        ],
        selected_candidates=[],
        gates_by_symbol={
            "AAPL": [GateEvaluation(name="Stage 1", status="FAIL", gate_code="STOCK_QUALITY_STAGE1")],
            "NVDA": [GateEvaluation(name="Stage 1", status="PASS", gate_code="STOCK_QUALITY_STAGE1")],
        },
        earnings_by_symbol={
            "MSFT": EarningsInfo(earnings_days=2, earnings_block=True, note=None, status_code="OK"),
        },
    )


def _assert_code_only(payload: dict) -> None:
    def _walk(obj):
        if isinstance(obj, dict):
            assert "reason" not in obj
            assert "message" not in obj
            for value in obj.values():
                _walk(value)
        elif isinstance(obj, list):
            for value in obj:
                _walk(value)
        elif isinstance(obj, str):
            assert " " not in obj
            assert "FAIL_" not in obj
            assert "WARN_" not in obj
            assert "PASS_" not in obj

    _walk(payload)


def test_v2_summary_delegates_and_sanitizes_codes():
    artifact = _artifact()
    snapshot = artifact_v2_to_rejection_snapshot(artifact)
    direct = summarize_rejections(snapshot)
    summary = summarize_decision_artifact_v2(artifact)

    assert summary["total_rejections"] == direct["total_rejections"]
    assert summary["by_stage"] == direct["by_stage"]
    assert summary["by_reason"] == direct["by_reason"]
    assert summary["by_reason"]["REGIME_RISK_OFF"] == 1
    assert summary["by_reason"]["REJECTED_DUE_TO_DELTA"] == 2
    assert summary["by_reason"]["EARNINGS_WINDOW"] >= 1
    assert summary["by_reason"]["STOCK_QUALITY_STAGE1"] == 1
    assert "STOCK_QUALIFIED" not in summary["by_reason"]
    assert summary["by_stage"]["REGIME"] >= 1
    assert summary["by_stage"]["SELECTION"] >= 2
    assert summary["by_stage"]["ENVIRONMENT"] >= 1
    assert summary["symbols_considered"] == 3
    assert summary["as_of"] == "2026-12-18T15:00:00Z"
    assert summary["run_id"] == "run-1"
    _assert_code_only(summary)

    dirty = sanitize_rejection_summary(
        {"by_reason": {"FAIL_NO_HOLDINGS": 1, "WARN_DATA": 1}, "by_stage": {"PORTFOLIO": 1}, "symbol_frequency": []}
    )
    assert dirty is not None
    assert "NO_HOLDINGS" in dirty["by_reason"]
    assert "FAIL_NO_HOLDINGS" not in dirty["by_reason"]
    _assert_code_only(dirty)


def test_history_heatmap_and_empty_payload_does_not_wipe(tmp_path: Path):
    set_rejection_history_dir(tmp_path)
    try:
        first = summarize_decision_artifact_v2(_artifact())
        second = dict(first)
        second["as_of"] = "2026-12-19T15:00:00Z"
        second["date"] = second["as_of"]
        second["run_id"] = "run-2"
        assert append_rejection_summary(first)["saved"] is True
        assert append_rejection_summary(second)["saved"] is True
        rejected = append_rejection_summary({"error": "broker down"})
        assert rejected["saved"] is False
        assert rejected["reason"] == "empty_summary_rejected"
        history = load_rejection_history()
        assert len(history) == 2
        heatmap = compute_rejection_heatmap(history)
        assert heatmap["dates"] == ["2026-12-18T15:00:00Z", "2026-12-19T15:00:00Z"]
        assert heatmap["reason_totals"]["REGIME_RISK_OFF"] == 2
        assert heatmap["symbol_totals"]["AAPL"] >= 1
        assert heatmap["stage_totals"]["REGIME"] >= 2
    finally:
        reset_rejection_history_dir()


def test_live_evaluation_attaches_summary_and_history(tmp_path: Path):
    from app.core.eval.evaluation_service_v2 import evaluate_single_symbol_and_merge, evaluate_universe
    from app.core.eval.evaluation_store_v2 import reset_output_dir, set_output_dir
    from app.core.eval.universe_evaluator import SymbolEvaluationResult, UniverseEvaluationResult

    staged = UniverseEvaluationResult(
        evaluation_state="COMPLETED",
        total=1,
        evaluated=1,
        eligible=0,
        symbols=[
            SymbolEvaluationResult(
                symbol="NKE",
                verdict="BLOCKED",
                primary_reason="Blocked by market regime",
                score=10,
                stage_reached="STAGE1_ONLY",
                gates=[{"name": "Stage 1", "status": "FAIL", "gate_code": "STOCK_QUALITY_STAGE1"}],
                fetched_at="2026-12-18T15:00:00Z",
                data_completeness=1.0,
            )
        ],
    )
    set_output_dir(tmp_path)
    set_rejection_history_dir(tmp_path)
    try:
        with patch("app.core.eval.universe_evaluator.run_universe_evaluation_staged", return_value=staged):
            artifact = evaluate_universe(["NKE"], mode="PAPER")
        summary = artifact.metadata["rejection_summary"]
        assert summary["by_reason"]["REGIME_RISK_OFF"] == 1
        assert summary["by_reason"]["STOCK_QUALITY_STAGE1"] == 1
        assert summary["total_rejections"] >= 2
        _assert_code_only(summary)
        assert load_rejection_history()[-1]["run_id"] == artifact.metadata["run_id"]

        with patch("app.core.eval.universe_evaluator.run_universe_evaluation_staged", return_value=staged):
            merged = evaluate_single_symbol_and_merge("NKE", mode="PAPER")
        assert "rejection_summary" in merged.metadata
        assert merged.metadata["rejection_summary"]["by_reason"]["REGIME_RISK_OFF"] >= 1
        assert len(load_rejection_history()) == 2
    finally:
        reset_output_dir()
        reset_rejection_history_dir()


def test_latest_run_keeps_contract_and_adds_rejection_summary():
    from app.api.eval_routes import build_latest_run_response

    run = {
        "run_id": "run-9",
        "completed_at": "2026-12-18T15:00:00Z",
        "status": "COMPLETED",
        "duration_seconds": 3,
        "symbols": [],
        "top_candidates": [],
        "top_holds": [],
        "counts": {"evaluated": 1},
    }
    summary = {
        "by_reason": {"REGIME_RISK_OFF": 1},
        "by_stage": {"REGIME": 1, "ENVIRONMENT": 0, "SELECTION": 0, "PORTFOLIO": 0},
        "symbol_frequency": [{"symbol": "NKE", "reason_code": "REGIME_RISK_OFF", "count": 1}],
        "symbols_considered": 1,
        "total_rejections": 1,
        "as_of": "2026-12-18T15:00:00Z",
        "date": "2026-12-18T15:00:00Z",
        "run_id": "run-9",
        "schema": "rejection_summary.v1",
    }

    class _Artifact:
        metadata = {"rejection_summary": summary}

    class _Store:
        def get_latest(self):
            return _Artifact()

    with patch("app.api.eval_routes._get_latest_run", return_value=run), patch(
        "app.core.eval.evaluation_store_v2.get_evaluation_store_v2",
        return_value=_Store(),
    ):
        resp = build_latest_run_response()

    assert resp["run_id"] == "run-9"
    assert resp["status"] == "COMPLETED"
    assert resp["top_ranked"] == []
    assert "throughput" in resp
    assert resp["rejection_summary"]["by_reason"]["REGIME_RISK_OFF"] == 1
    assert "reason" not in resp["rejection_summary"]


def test_rejections_endpoint_returns_heatmap(tmp_path: Path):
    set_rejection_history_dir(tmp_path)
    try:
        summary = summarize_decision_artifact_v2(_artifact())
        append_rejection_summary(summary)
        from fastapi.testclient import TestClient

        from app.api.server import app

        client = TestClient(app)
        response = client.get("/api/ui/observability/rejections")
        assert response.status_code == 200
        body = response.json()
        assert body["trade_execution"] is False
        assert body["broker_writes"] is False
        assert body["manual_only"] is True
        assert body["history_count"] == 1
        assert body["latest"]["by_reason"]["REGIME_RISK_OFF"] == 1
        assert body["heatmap"]["reason_totals"]["REGIME_RISK_OFF"] == 1
        assert body["heatmap"]["symbol_totals"]["AAPL"] >= 1
        assert "FAIL_" not in response.text
    finally:
        reset_rejection_history_dir()
