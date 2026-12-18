# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""reconcile.v2: read-only cash, holdings, options, collateral, isolation, and fail-closed gates."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.core.broker.models import BrokerBalances, BrokerSnapshot, EquityPosition, OptionPosition
from app.core.broker.reconcile import (
    BookOptionPosition,
    ManualHolding,
    book_account_id_for_alias,
    load_book_state,
    reconcile_full,
)
from app.core.broker.snapshot_store import (
    load_reconcile_receipt,
    reset_snapshot_store_dir,
    save_reconcile_receipt,
    save_snapshot,
    set_snapshot_store_dir,
)
from app.core.broker.stale_sizing import (
    CONSTRAINT_RECONCILE_MISMATCH,
    CONSTRAINT_RECONCILE_MISSING,
    CONSTRAINT_RECONCILE_STALE,
    sizing_block_for_stale_collateral,
)


def _snapshot(
    alias: str,
    *,
    cash: float = 10000.0,
    buying_power: float | None = None,
    equities: list | None = None,
    options: list | None = None,
    stale: bool = False,
    errors: list | None = None,
    equity: float | None = None,
) -> BrokerSnapshot:
    return BrokerSnapshot(
        account_alias=alias,
        fetched_at="2026-12-18T15:00:00Z",
        balances=BrokerBalances(
            cash=cash,
            buying_power=cash if buying_power is None else buying_power,
            equity=cash if equity is None else equity,
            market_value=0.0,
        ),
        equity_positions=list(equities or []),
        option_positions=list(options or []),
        freshness="stale" if stale else "fresh",
        completeness="complete",
        errors=list(errors or []),
        stale=stale,
    )


def _ok_report(alias: str, cash: float = 10000.0):
    return reconcile_full(
        account_alias=alias,
        snapshot=_snapshot(alias, cash=cash),
        book_cash=cash,
        book_buying_power=cash,
    )


def test_cash_holdings_options_and_collateral_diffs():
    alias = "acct_individual"
    report = reconcile_full(
        account_alias=alias,
        snapshot=_snapshot(
            alias,
            cash=1000.0,
            buying_power=1000.0,
            equities=[EquityPosition(symbol="AAPL", quantity=10, average_cost=100.0)],
            options=[
                OptionPosition(
                    symbol="AAPL",
                    option_type="put",
                    strike=50.0,
                    expiration="2026-12-18",
                    quantity=1,
                    side="short",
                )
            ],
        ),
        book_cash=10000.0,
        book_buying_power=10000.0,
        manual_holdings=[
            ManualHolding(symbol="AAPL", shares=12, avg_cost=100.0),
            ManualHolding(symbol="MSFT", shares=5, avg_cost=200.0),
        ],
        book_options=[
            BookOptionPosition(
                symbol="AAPL",
                option_type="put",
                strike=50.0,
                expiration="2026-12-18",
                quantity=2,
                side="short",
            )
        ],
    )
    body = report.to_dict()
    assert body["schema_version"] == "reconcile.v2"
    assert body["trade_execution"] is False
    assert body["broker_writes"] is False
    assert body["auto_mutation"] is False
    assert body["status"] == "REVIEW"
    assert body["cash"]["classification"] == "MISMATCH"
    assert body["cash"]["cash_delta"] == -9000.0
    holdings = {row["symbol"]: row["classification"] for row in body["holdings"]}
    assert holdings["AAPL"] == "QUANTITY_MISMATCH"
    assert holdings["MSFT"] == "MANUAL_ONLY"
    assert body["options"][0]["classification"] == "QUANTITY_MISMATCH"
    assert body["options"][0]["broker_qty"] == 1
    assert body["options"][0]["book_qty"] == 2
    assert body["collateral"]["cash_secured_required"] == 5000.0
    assert body["collateral"]["status"] == "SHORTFALL"
    assert body["collateral"]["shortfall"] == 4000.0
    assert body["collateral"]["open_short_put_contracts"] == 1


def test_matching_report_is_ok_and_read_only():
    report = _ok_report("acct_individual", 2500.0)
    body = report.to_dict()
    assert body["status"] == "OK"
    assert body["cash"]["classification"] == "MATCH"
    assert body["collateral"]["status"] == "OK"
    assert body["review_count"] == 0
    assert body["manual_only"] is True


def test_acct_ira_roth_book_is_isolated_from_default_holdings(monkeypatch):
    assert book_account_id_for_alias("acct_ira_roth") == "acct_ira_roth"
    assert book_account_id_for_alias("acct_individual") == "default"
    assert book_account_id_for_alias("other_alias") == "other_alias"

    def _boom():
        raise AssertionError("Roth reconcile must not read default holdings")

    monkeypatch.setattr("app.core.accounts.holdings_db.list_holdings", _boom)

    def _summary(account_id=None):
        if account_id == "acct_ira_roth":
            return {
                "account_id": "acct_ira_roth",
                "cash": 400.0,
                "buying_power": 400.0,
                "balances_present": True,
            }
        return {"account_id": "default", "cash": 99999.0, "buying_power": 99999.0, "balances_present": True}

    monkeypatch.setattr("app.core.accounts.holdings_db.get_account_summary", _summary)
    monkeypatch.setattr(
        "app.core.accounts.holdings_db.get_total_shares_for_evaluation",
        lambda account_id: {"MSFT": 3} if account_id == "acct_ira_roth" else {"AAPL": 50},
    )

    state = load_book_state("acct_ira_roth")
    assert state["book_account_id"] == "acct_ira_roth"
    assert state["book_cash"] == 400.0
    assert [row.symbol for row in state["holdings"]] == ["MSFT"]
    assert state["holdings"][0].source == "acct_ira_roth"


def test_zero_wipe_does_not_overwrite_other_account_or_valid_receipt(tmp_path: Path):
    set_snapshot_store_dir(tmp_path)
    try:
        individual = _ok_report("acct_individual", 10000.0)
        roth = _ok_report("acct_ira_roth", 2222.0)
        assert save_reconcile_receipt(individual)["saved"] is True
        assert save_reconcile_receipt(roth)["saved"] is True

        wipe = reconcile_full(
            account_alias="acct_individual",
            snapshot=BrokerSnapshot(
                account_alias="acct_individual",
                fetched_at="2026-12-18T16:00:00Z",
                balances=BrokerBalances(cash=0.0, buying_power=0.0, equity=0.0, market_value=0.0),
                equity_positions=[],
                option_positions=[],
                completeness="empty",
                errors=["sync_failed"],
            ),
            book_cash=None,
            manual_holdings=[ManualHolding(symbol="AAPL", shares=1)],
        )
        assert wipe.empty_broker_response is True
        meta = save_reconcile_receipt(wipe)
        assert meta["saved"] is False
        assert meta["reason"] == "zero_wipe_rejected"
        kept = load_reconcile_receipt("acct_individual")
        roth_kept = load_reconcile_receipt("acct_ira_roth")
        assert kept is not None and roth_kept is not None
        assert kept["cash"]["broker_cash"] == 10000.0
        assert kept["stale"] is True
        assert "zero_wipe_rejected" in kept["errors"]
        assert roth_kept["cash"]["broker_cash"] == 2222.0
        assert roth_kept["account_alias"] == "acct_ira_roth"
        assert "AAPL" not in {row["symbol"] for row in roth_kept["holdings"]}
    finally:
        reset_snapshot_store_dir()


def test_sizing_fails_closed_when_reconcile_missing_stale_or_mismatched():
    missing = sizing_block_for_stale_collateral(
        status="READ_ONLY_AVAILABLE",
        stale=False,
        read_only_available=True,
        reconcile_report=None,
    )
    assert missing["blocked"] is True
    assert missing["recommended_contracts"] == 0
    assert CONSTRAINT_RECONCILE_MISSING in missing["sizing_constraints_hit"]
    assert missing["trade_execution"] is False
    assert missing["broker_writes"] is False

    stale = sizing_block_for_stale_collateral(
        status="READ_ONLY_AVAILABLE",
        stale=False,
        read_only_available=True,
        reconcile_report={"account_alias": "acct_individual", "status": "OK", "stale": True, "review_count": 0},
    )
    assert stale["blocked"] is True
    assert CONSTRAINT_RECONCILE_STALE in stale["reconciliation_constraints"]

    mismatch = sizing_block_for_stale_collateral(
        status="READ_ONLY_AVAILABLE",
        stale=False,
        read_only_available=True,
        reconcile_report={"account_alias": "acct_individual", "status": "REVIEW", "stale": False, "review_count": 2},
    )
    assert mismatch["blocked"] is True
    assert CONSTRAINT_RECONCILE_MISMATCH in mismatch["reconciliation_constraints"]

    fresh = sizing_block_for_stale_collateral(
        status="READ_ONLY_AVAILABLE",
        stale=False,
        read_only_available=True,
        reconcile_report={"account_alias": "acct_individual", "status": "OK", "stale": False, "review_count": 0},
    )
    assert fresh["blocked"] is False
    assert fresh["reconciliation_allowed"] is True
    assert fresh["recommended_contracts"] is None


def test_scheduler_fails_closed_for_decision_job_only(tmp_path: Path, monkeypatch):
    from app.core.operations import scheduler_service as svc

    set_snapshot_store_dir(tmp_path)
    monkeypatch.setenv("CHAKRAOPS_SCHEDULER_ENABLED", "false")
    try:
        assert svc.is_master_enabled() is False
        blocked = svc.run_job_now("decision_generation")
        assert blocked["blocked"] is True
        assert blocked["state"] == "SKIPPED"
        assert blocked["trade_execution"] is False
        assert blocked["broker_writes"] is False

        save_reconcile_receipt(_ok_report("acct_individual", 1500.0))
        save_snapshot(
            _snapshot("acct_ira_roth", cash=500.0),
        )
        gate = svc.scheduler_reconciliation_gate()
        assert gate["allowed"] is False
        assert any(item.startswith("acct_ira_roth:") for item in gate["constraints"])
        assert "acct_individual" in gate["accounts_checked"]
        assert "acct_ira_roth" in gate["accounts_checked"]

        save_reconcile_receipt(_ok_report("acct_ira_roth", 500.0))
        gate_ok = svc.scheduler_reconciliation_gate()
        assert gate_ok["allowed"] is True
        assert gate_ok["broker_writes"] is False

        with patch(
            "app.core.operations.scheduler_service.execute_job",
            return_value={"state": "SUCCEEDED", "run_id": "ok"},
        ):
            ran = svc.run_job_now("decision_generation")
        assert ran["state"] == "SUCCEEDED"

        monkeypatch.setenv("CHAKRAOPS_JOB_DECISION_GENERATION_ENABLED", "true")
        # Remove the Roth receipt and require the due-job path to skip before execution.
        wipe = reconcile_full(account_alias="acct_ira_roth", snapshot=None, book_cash=None)
        assert save_reconcile_receipt(wipe)["saved"] is False
        now = datetime(2026, 6, 23, 19, 0, tzinfo=ZoneInfo("America/New_York"))
        with patch("app.core.operations.scheduler_service.run_job_now") as mock_run:
            result = svc.run_due_jobs(now)
        mock_run.assert_not_called()
        assert "decision_generation" not in result["executed"]
        assert result["blocked_reconciliation"]
        assert result["blocked_reconciliation"][0]["job_id"] == "decision_generation"

        monkeypatch.setenv("CHAKRAOPS_JOB_DECISION_GENERATION_ENABLED", "false")
        monkeypatch.setenv("CHAKRAOPS_JOB_BACKUP_ENABLED", "true")
        backup_at = datetime(2026, 6, 23, 2, 15, tzinfo=ZoneInfo("America/New_York"))
        with patch.object(svc, "run_job_now", return_value={"state": "SUCCEEDED"}) as backup_run:
            backup = svc.run_due_jobs(backup_at)
        assert "backup" in backup["executed"]
        backup_run.assert_called()
    finally:
        reset_snapshot_store_dir()


def test_broker_routes_use_accounts_holdings_and_v2_endpoint(tmp_path: Path, monkeypatch):
    import app.api.broker_routes as routes

    source = Path(routes.__file__).read_text(encoding="utf-8")
    assert "from app.core.accounts import holdings_db" in source
    assert "from app.core.portfolio import holdings_db" not in source
    assert "/reconcile/v2" in source
    paths = [getattr(route, "path", "") for route in routes.router.routes]
    assert not any("order" in path for path in paths)

    set_snapshot_store_dir(tmp_path)
    monkeypatch.setattr(
        "app.core.accounts.holdings_db.list_holdings",
        lambda: [{"symbol": "NVDA", "shares": 4, "avg_cost": 100.0, "source": "manual"}],
    )
    try:
        summary = routes.broker_reconcile_summary(account_alias="acct_individual", x_ui_key=None)
        assert summary["auto_mutation"] is False
        assert summary["trade_execution"] is False
        assert any(row["symbol"] == "NVDA" for row in summary["rows"])

        def _book(alias: str):
            cash = 500.0 if alias == "acct_ira_roth" else 10000.0
            symbol = "MSFT" if alias == "acct_ira_roth" else "AAPL"
            return {
                "account_alias": alias,
                "book_account_id": alias if alias != "acct_individual" else "default",
                "book_cash": cash,
                "book_buying_power": cash,
                "holdings": [ManualHolding(symbol=symbol, shares=1, avg_cost=10.0)],
                "options": [],
            }

        monkeypatch.setattr("app.core.broker.reconcile.load_book_state", _book)
        save_snapshot(
            _snapshot(
                "acct_individual",
                cash=10000.0,
                equities=[EquityPosition(symbol="AAPL", quantity=1, average_cost=10.0)],
            )
        )
        from fastapi.testclient import TestClient

        from app.api.server import app

        client = TestClient(app)
        first = client.get("/api/ui/broker/reconcile/v2", params={"account_alias": "acct_individual"})
        assert first.status_code == 200
        body = first.json()
        assert body["schema_version"] == "reconcile.v2"
        assert body["status"] == "OK"
        assert body["trade_execution"] is False
        assert body["broker_writes"] is False
        assert body["persist"]["saved"] is True
        assert body["account_alias"] == "acct_individual"

        save_snapshot(
            _snapshot(
                "acct_ira_roth",
                cash=500.0,
                equities=[EquityPosition(symbol="MSFT", quantity=1, average_cost=10.0)],
            )
        )
        roth = client.get("/api/ui/broker/reconcile/v2", params={"account_alias": "acct_ira_roth"})
        assert roth.status_code == 200
        roth_body = roth.json()
        assert roth_body["account_alias"] == "acct_ira_roth"
        assert roth_body["cash"]["broker_cash"] == 500.0
        assert {row["symbol"] for row in roth_body["holdings"]} == {"MSFT"}

        def _empty(alias: str):
            report = reconcile_full(account_alias=alias, snapshot=None, book_cash=None)
            return report

        monkeypatch.setattr("app.core.broker.reconcile.build_full_reconcile_for_alias", _empty)
        second = client.get("/api/ui/broker/reconcile/v2", params={"account_alias": "acct_individual"})
        assert second.status_code == 200
        assert second.json()["persist"]["saved"] is False
        assert second.json()["persist"]["reason"] == "zero_wipe_rejected"
        kept = load_reconcile_receipt("acct_individual")
        assert kept is not None
        assert kept["cash"]["broker_cash"] == 10000.0
        roth_kept = load_reconcile_receipt("acct_ira_roth")
        assert roth_kept is not None
        assert roth_kept["cash"]["broker_cash"] == 500.0
    finally:
        reset_snapshot_store_dir()
