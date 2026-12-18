# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""Fixture-only unit tests for PR E multi-strategy registry & shared collateral allocator.

Zero live network calls, zero broker writes. Scenario: $180K NAV = $50K stocks + $130K cash.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.core.alerts.reconcile_gate import (
    EventClearanceInput,
    MarketRegimeInput,
    OptionLiquidityInput,
    SignalAlertCandidate,
)
from app.core.broker import reconcile as R
from app.core.decision_engine import strategy_registry as reg
from app.core.observability.rejection_analytics import _code_to_stage
from app.core.portfolio import shared_collateral_allocator as alloc

NOW_UTC = datetime(2026, 12, 28, 15, 30, 0, tzinfo=timezone.utc)
NAV = 180_000.0


def _report(
    *,
    status: str = "OK",
    stale: bool = False,
    available_cash: float | None = 130_000.0,
    collateral_status: str = "OK",
    holdings: list | None = None,
    generated_at: str | None = None,
    review_count: int = 0,
) -> R.FullReconcileReport:
    rows = holdings if holdings is not None else [
        R.ReconcileDiff(symbol="MSFT", classification=R.CLASS_MATCH),
        R.ReconcileDiff(symbol="KO", classification=R.CLASS_MATCH),
    ]
    return R.FullReconcileReport(
        account_alias="acct_individual",
        status=status,
        generated_at=generated_at or (NOW_UTC - timedelta(minutes=2)).isoformat(),
        cash=R.CashReconcileDiff(account_alias="acct_individual"),
        collateral=R.CollateralReconcileSummary(
            account_alias="acct_individual",
            available_cash=available_cash,
            status=collateral_status,
        ),
        stale=stale,
        holdings=rows,
        review_count=review_count,
    )


def _stock_lots() -> list:
    return [
        alloc.CollateralCommitment("stk:MSFT", "existing_stock", "MSFT", "Technology", 30_000.0),
        alloc.CollateralCommitment("stk:KO", "existing_stock", "KO", "Staples", 20_000.0),
    ]


def _t1_state(**overrides) -> alloc.TrancheReleaseState:
    base = dict(
        holdings_reconciled=True,
        non_risk_off_closes=2,
        vix_ratio=0.90,
        after_dec18_and_dec23_events=True,
    )
    base.update(overrides)
    return alloc.TrancheReleaseState(**base)


def _all_tranches_state(**overrides) -> alloc.TrancheReleaseState:
    base = dict(
        t1_opened=True,
        weeks_since_t1=3.0,
        regime="RISK_ON",
        drawdown_pct=0.02,
        sustained_risk_on=True,
    )
    base.update(overrides)
    return _t1_state(**base)


def _state(**overrides) -> alloc.PortfolioCapitalState:
    base = dict(
        nav=NAV,
        existing_stock_market_value=50_000.0,
        settled_cash=130_000.0,
        holdings_reconciled=True,
        margin_borrowed=0.0,
        commitments=_stock_lots(),
        tranches=_t1_state(),
    )
    base.update(overrides)
    return alloc.PortfolioCapitalState(**base)


def _regime(label: str = "RISK_ON", ratio: float | None = 0.90) -> MarketRegimeInput:
    if ratio is None:
        return MarketRegimeInput(regime=label)
    return MarketRegimeInput(regime=label, vix=ratio * 18.0, vix3m=18.0)


def _req(strategy="wheel_csp", symbol="AAPL", sector="Consumer", amount=9_000.0, **kw) -> alloc.AllocationRequest:
    return alloc.AllocationRequest(strategy_id=strategy, symbol=symbol, sector=sector, collateral_required=amount, **kw)


def _alloc(req=None, state=None, report=None, regime=None, spy=True):
    return alloc.allocate(
        req or _req(),
        state if state is not None else _state(),
        report if report is not None else _report(),
        regime if regime is not None else _regime(),
        spy_above_ema200=spy,
        now_utc=NOW_UTC,
    )


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_registry_contains_five_sleeves_with_fail_closed_defaults():
    ids = {d.strategy_id for d in reg.list_strategies()}
    assert ids == {
        "wheel_csp",
        "covered_call_overlay",
        "xsp_vertical_credit_spread",
        "xsp_iron_condor",
        "momentum_equity",
    }
    for d in reg.list_strategies():
        assert d.paper_only is True
        assert d.orders_enabled is False
        assert d.data_authority == "ORATS"
        assert d.allowed_regimes <= reg.KNOWN_REGIMES
        assert d.to_dict()["orders_enabled"] is False


def test_registry_level3_requirements():
    assert reg.get_strategy("xsp_vertical_credit_spread").requires_level3_verified is True
    assert reg.get_strategy("xsp_iron_condor").robinhood_level_required == 3
    assert reg.get_strategy("wheel_csp").requires_level3_verified is False
    assert reg.get_strategy("CSP").strategy_id == "wheel_csp"


def test_registry_unknown_strategy_fails_closed():
    assert reg.get_strategy("jade_lizard") is None
    assert reg.get_strategy(None) is None
    res = reg.is_strategy_eligible("jade_lizard", "RISK_ON", vix_ratio=0.9, spy_above_ema200=True)
    assert res.eligible is False
    assert reg.CODE_STRATEGY_UNKNOWN in res.reason_codes


@pytest.mark.parametrize("strategy", ["wheel_csp", "covered_call_overlay", "momentum_equity"])
def test_registry_risk_on_allows_non_level3(strategy):
    assert reg.is_strategy_eligible(strategy, "RISK_ON", vix_ratio=0.9, spy_above_ema200=True).eligible is True


def test_registry_level3_gate():
    blocked = reg.is_strategy_eligible("xsp_iron_condor", "RISK_ON", vix_ratio=0.9, spy_above_ema200=True)
    assert blocked.eligible is False
    assert reg.CODE_STRATEGY_LEVEL3_UNVERIFIED in blocked.reason_codes
    ok = reg.is_strategy_eligible(
        "xsp_vertical_credit_spread", "RISK_ON", level3_verified=True, vix_ratio=0.9, spy_above_ema200=True
    )
    assert ok.eligible is True


def test_registry_caution_rules():
    assert reg.is_strategy_eligible("wheel_csp", "CAUTION", vix_ratio=0.9, spy_above_ema200=True).eligible is True
    mom = reg.is_strategy_eligible("momentum_equity", "CAUTION", vix_ratio=0.9, spy_above_ema200=True)
    assert mom.eligible is False
    assert reg.CODE_REGIME_NOT_ALLOWED in mom.reason_codes
    ic = reg.is_strategy_eligible(
        "xsp_iron_condor", "CAUTION", level3_verified=True, vix_ratio=0.9, spy_above_ema200=True
    )
    assert ic.eligible is False


@pytest.mark.parametrize("strategy", ["wheel_csp", "momentum_equity", "xsp_vertical_credit_spread"])
def test_registry_risk_off_blocks_new_risk(strategy):
    res = reg.is_strategy_eligible(
        strategy, "RISK_OFF", level3_verified=True, vix_ratio=0.9, spy_above_ema200=True
    )
    assert res.eligible is False
    assert reg.CODE_REGIME_RISK_OFF in res.reason_codes


def test_registry_backwardation_and_spy_below_ema200_force_risk_off():
    back = reg.is_strategy_eligible("wheel_csp", "RISK_ON", vix_ratio=1.14, spy_above_ema200=True)
    assert back.eligible is False
    assert back.effective_regime == "RISK_OFF"
    assert reg.CODE_REGIME_VIX_BACKWARDATION in back.reason_codes
    trend = reg.is_strategy_eligible("wheel_csp", "RISK_ON", vix_ratio=0.9, spy_above_ema200=False)
    assert trend.eligible is False
    assert reg.CODE_REGIME_SPY_BELOW_EMA200 in trend.reason_codes


def test_registry_unverified_regime_inputs_fail_closed():
    assert reg.is_strategy_eligible("wheel_csp", None).eligible is False
    assert reg.CODE_REGIME_UNKNOWN in reg.is_strategy_eligible("wheel_csp", "SIDEWAYS").reason_codes
    res = reg.is_strategy_eligible("wheel_csp", "RISK_ON")
    assert res.eligible is False
    assert {reg.CODE_REGIME_VIX_UNVERIFIED, reg.CODE_REGIME_TREND_UNVERIFIED} <= set(res.reason_codes)


def test_registry_defensive_management_allowed_in_risk_off():
    cc = reg.is_strategy_eligible("covered_call_overlay", "RISK_OFF", vix_ratio=1.14)
    assert cc.eligible is True
    for action in ("TRIM", "SELL"):
        res = reg.is_strategy_eligible("wheel_csp", "RISK_OFF", action=action, vix_ratio=1.14)
        assert res.eligible is True
    close_spread = reg.is_strategy_eligible("xsp_iron_condor", "RISK_OFF", action="BUY_TO_CLOSE")
    assert close_spread.eligible is True
    assert reg.is_strategy_eligible("covered_call_overlay", None).eligible is False


def test_registry_orders_always_disabled():
    res = reg.is_strategy_eligible(
        "wheel_csp", "RISK_ON", vix_ratio=0.9, spy_above_ema200=True, request_orders=True
    )
    assert res.eligible is False
    assert reg.CODE_STRATEGY_ORDERS_DISABLED in res.reason_codes
    assert reg.is_strategy_eligible("wheel_csp", "RISK_OFF", action="FLY").eligible is False


# ---------------------------------------------------------------------------
# Tranche release gates
# ---------------------------------------------------------------------------


def test_tranche_release_sequence_and_missing_inputs():
    assert alloc.released_tranches(alloc.TrancheReleaseState()) == ([], 0.0)
    assert alloc.released_tranches(_t1_state()) == (["T1"], 18_000.0)
    assert alloc.released_tranches(_t1_state(non_risk_off_closes=1)) == ([], 0.0)
    assert alloc.released_tranches(_t1_state(vix_ratio=1.0)) == ([], 0.0)
    assert alloc.released_tranches(_t1_state(after_dec18_and_dec23_events=None)) == ([], 0.0)
    t2 = _all_tranches_state(sustained_risk_on=False)
    assert alloc.released_tranches(t2) == (["T1", "T2"], 38_000.0)
    assert alloc.released_tranches(_all_tranches_state(weeks_since_t1=1.0)) == (["T1"], 18_000.0)
    assert alloc.released_tranches(_all_tranches_state(drawdown_pct=0.06)) == (["T1"], 18_000.0)
    assert alloc.released_tranches(_all_tranches_state()) == (["T1", "T2", "T3"], 58_000.0)
    # T3 cannot release without T2.
    assert alloc.released_tranches(_t1_state(sustained_risk_on=True, regime="RISK_ON")) == (["T1"], 18_000.0)


# ---------------------------------------------------------------------------
# Shared collateral math on $180K NAV
# ---------------------------------------------------------------------------


def test_happy_path_t1_allocation_is_paper_only():
    d = _alloc()
    assert d.approved is True, d.reason_codes
    assert d.deployed_before == 50_000.0
    assert d.deployed_cap == 90_000.0
    assert d.net_new_capacity == 40_000.0
    assert d.reserve_floor == 72_000.0
    assert d.released_tranches == ["T1"]
    assert d.max_approvable_collateral == 18_000.0
    out = d.to_dict()
    assert out["mode_label"] == "PAPER / WATCHLIST"
    assert out["orders_enabled"] is False and out["trade_execution"] is False and out["broker_writes"] is False


def test_t1_tranche_cap_limits_to_18k():
    d = _alloc(_req(symbol="SPY", sector="Index", amount=18_000.0))
    assert d.approved is True, d.reason_codes
    d2 = _alloc(_req(symbol="SPY", sector="Index", amount=18_500.0))
    assert d2.approved is False
    assert alloc.CODE_TRANCHE_CAP in d2.reason_codes


def test_no_tranche_released_means_zero_new_deployment():
    d = _alloc(state=_state(tranches=alloc.TrancheReleaseState()))
    assert d.approved is False
    assert alloc.CODE_TRANCHE_NOT_RELEASED in d.reason_codes
    assert d.max_approvable_collateral == 0.0


def test_binding_50pct_nav_cap_limits_net_new_risk_to_40k():
    commitments = _stock_lots() + [
        alloc.CollateralCommitment("csp:XOM", "wheel_csp", "XOM", "Energy", 19_000.0),
        alloc.CollateralCommitment("csp:JNJ", "wheel_csp", "JNJ", "Health", 19_000.0),
    ]
    state = _state(commitments=commitments, tranches=_all_tranches_state())
    ok = _alloc(_req(symbol="PG", sector="Staples2", amount=2_000.0), state=state)
    assert ok.approved is True, ok.reason_codes
    assert ok.net_new_capacity == 2_000.0
    over = _alloc(_req(symbol="PG", sector="Staples2", amount=2_500.0), state=state)
    assert over.approved is False
    assert alloc.CODE_DEPLOYED_CAP in over.reason_codes
    # Tranche envelopes sum to $58K, but the binding cap keeps usable new risk at $40K.
    assert over.released_tranche_budget == 58_000.0
    assert over.deployed_before == 88_000.0


def test_permanent_reserve_floor_72k():
    # Broker-reconciled free cash ($76K) is tighter than the $130K cash sleeve:
    # room above the $72K floor is $4K, while the deployed-cap room is still $40K.
    report = _report(available_cash=76_000.0)
    ok = _alloc(_req(amount=4_000.0), report=report)
    assert ok.approved is True, ok.reason_codes
    assert ok.reserve_floor == 72_000.0
    breach = _alloc(_req(amount=4_500.0), report=report)
    assert breach.approved is False
    assert alloc.CODE_RESERVE_FLOOR in breach.reason_codes
    assert alloc.CODE_DEPLOYED_CAP not in breach.reason_codes


def test_reserve_floor_on_180k_is_72k():
    d = _alloc()
    assert d.reserve_floor == pytest.approx(0.40 * NAV) == 72_000.0


def test_zero_double_counting_across_sleeves():
    dup = alloc.CollateralCommitment("csp:XOM", "wheel_csp", "XOM", "Energy", 9_000.0)
    commitments = _stock_lots() + [dup, dup]  # same reservation reported by two sleeves
    state = _state(commitments=commitments, tranches=_all_tranches_state())
    d = _alloc(_req(symbol="PG", sector="Household", amount=9_000.0), state=state)
    assert d.approved is True, d.reason_codes
    assert d.deployed_before == 59_000.0  # XOM counted once, stocks once

    conflict = _stock_lots() + [dup, alloc.CollateralCommitment("csp:XOM", "xsp_iron_condor", "XOM", "Energy", 4_000.0)]
    bad = _alloc(_req(symbol="PG", sector="Household", amount=1_000.0), state=_state(commitments=conflict))
    assert bad.approved is False
    assert alloc.CODE_COLLATERAL_DOUBLE_COUNT in bad.reason_codes

    replay = _alloc(_req(amount=1_000.0, request_id="csp:XOM"), state=state)
    assert alloc.CODE_COLLATERAL_DOUBLE_COUNT in replay.reason_codes


def test_open_collateral_consumes_tranche_and_caps():
    commitments = _stock_lots() + [alloc.CollateralCommitment("csp:XOM", "wheel_csp", "XOM", "Energy", 9_000.0)]
    state = _state(commitments=commitments)
    ok = _alloc(_req(amount=9_000.0), state=state)
    assert ok.approved is True, ok.reason_codes
    over = _alloc(_req(amount=9_500.0), state=state)
    assert alloc.CODE_TRANCHE_CAP in over.reason_codes


def test_stock_ledger_mismatch_fails_closed():
    missing = _alloc(state=_state(commitments=[]))
    assert alloc.CODE_HOLDINGS_UNRECONCILED in missing.reason_codes
    partial = _alloc(state=_state(commitments=_stock_lots()[:1]))
    assert alloc.CODE_HOLDINGS_UNRECONCILED in partial.reason_codes


def test_single_name_etf_and_sector_caps():
    name = _alloc(_req(symbol="AAPL", amount=18_000.0))
    assert name.approved is True, name.reason_codes
    etf = _alloc(_req(symbol="QQQ", sector="Index", amount=18_000.0))
    assert etf.approved is True, etf.reason_codes

    held = _state(
        commitments=_stock_lots()
        + [alloc.CollateralCommitment("csp:AAPL", "wheel_csp", "AAPL", "Consumer", 9_000.0)],
        tranches=_all_tranches_state(),
    )
    over_name = _alloc(_req(symbol="AAPL", amount=9_500.0), state=held)
    assert alloc.CODE_SINGLE_NAME_CAP in over_name.reason_codes

    etf_held = _state(
        commitments=_stock_lots() + [alloc.CollateralCommitment("etf:SPY", "momentum_equity", "SPY", "Index", 18_000.0)],
        tranches=_all_tranches_state(),
    )
    etf_ok = _alloc(_req(symbol="SPY", sector="Index", amount=9_000.0), state=etf_held)
    assert etf_ok.approved is True, etf_ok.reason_codes  # 27K <= 15% (27K)
    etf_over = _alloc(_req(symbol="SPY", sector="Index", amount=9_000.5), state=etf_held)
    assert alloc.CODE_SINGLE_NAME_CAP in etf_over.reason_codes

    sector_held = _state(
        commitments=_stock_lots()
        + [
            alloc.CollateralCommitment("csp:XOM", "wheel_csp", "XOM", "Energy", 9_000.0),
            alloc.CollateralCommitment("csp:CVX", "wheel_csp", "CVX", "Energy", 8_000.0),
        ],
        tranches=_all_tranches_state(),
    )
    sector_over = _alloc(_req(symbol="SLB", sector="Energy", amount=9_000.0), state=sector_held)
    # Existing stocks: Tech 30K; Energy 17K + 9K = 26K <= 45K -> approved.
    assert sector_over.approved is True, sector_over.reason_codes
    tech_over = _alloc(_req(symbol="NVDA", sector="Technology", amount=9_000.0), state=_state(
        commitments=_stock_lots() + [alloc.CollateralCommitment("csp:AVGO", "wheel_csp", "AVGO", "Technology", 8_000.0)],
        tranches=_all_tranches_state(),
    ))
    assert alloc.CODE_SECTOR_CAP in tech_over.reason_codes  # 30K + 8K + 9K = 47K > 45K


def test_sleeve_caps():
    commitments = _stock_lots() + [
        alloc.CollateralCommitment("ic:1", "xsp_iron_condor", "XSP", "Index", 5_000.0),
    ]
    state = _state(commitments=commitments, tranches=_all_tranches_state())
    over = _alloc(
        _req(strategy="xsp_vertical_credit_spread", symbol="XSP", sector="IndexOpt", amount=4_500.0, level3_verified=True),
        state=state,
    )
    assert alloc.CODE_SLEEVE_CAP in over.reason_codes  # shared 5% spreads sleeve = 9K


def test_caution_scales_tranche_budget_half():
    d = _alloc(_req(amount=9_000.0), regime=_regime("CAUTION"))
    assert d.approved is True, d.reason_codes
    d2 = _alloc(_req(amount=9_500.0), regime=_regime("CAUTION"))
    assert alloc.CODE_TRANCHE_CAP in d2.reason_codes


def test_risk_off_blocks_allocation_but_allows_covered_call_overlay():
    d = _alloc(regime=_regime("RISK_OFF", 1.14))
    assert d.approved is False
    assert "REGIME_RISK_OFF" in d.reason_codes
    assert "REGIME_VIX_BACKWARDATION" in d.reason_codes
    cc = _alloc(_req(strategy="covered_call_overlay", symbol="MSFT", sector="Technology", amount=0.0),
                regime=_regime("RISK_OFF", 1.14), spy=None)
    assert cc.approved is True, cc.reason_codes


# ---------------------------------------------------------------------------
# Fail-closed inputs
# ---------------------------------------------------------------------------


def test_fail_closed_on_unreconciled_holdings():
    d = _alloc(state=_state(holdings_reconciled=None))
    assert d.approved is False and alloc.CODE_HOLDINGS_UNRECONCILED in d.reason_codes
    mismatch = _report(holdings=[R.ReconcileDiff(symbol="MSFT", classification=R.CLASS_QUANTITY_MISMATCH)])
    d2 = _alloc(report=mismatch)
    assert d2.approved is False and alloc.CODE_HOLDINGS_UNRECONCILED in d2.reason_codes
    d3 = _alloc(report=_report(holdings=[]))
    assert alloc.CODE_HOLDINGS_UNRECONCILED in d3.reason_codes


def test_fail_closed_on_unknown_settled_cash():
    d = _alloc(state=_state(settled_cash=None))
    assert d.approved is False and alloc.CODE_SETTLED_CASH_UNKNOWN in d.reason_codes
    d2 = _alloc(report=_report(available_cash=None))
    assert d2.approved is False and "RECONCILE_COLLATERAL_UNVERIFIED" in d2.reason_codes


def test_fail_closed_on_missing_stale_or_bad_reconcile():
    assert "RECONCILE_MISSING" in alloc.allocate(
        _req(), _state(), None, _regime(), spy_above_ema200=True, now_utc=NOW_UTC
    ).reason_codes
    assert "RECONCILE_STALE" in _alloc(report=_report(stale=True)).reason_codes
    old = (NOW_UTC - timedelta(hours=2)).isoformat()
    assert "RECONCILE_STALE" in _alloc(report=_report(generated_at=old)).reason_codes
    assert "RECONCILE_NOT_OK" in _alloc(report=_report(status="REVIEW")).reason_codes
    assert alloc.CODE_CAPITAL_STATE_INVALID in alloc.allocate(
        _req(), None, _report(), _regime(), spy_above_ema200=True, now_utc=NOW_UTC
    ).reason_codes


def test_margin_and_nav_consistency_fail_closed():
    assert alloc.CODE_MARGIN_BORROWING_DETECTED in _alloc(state=_state(margin_borrowed=500.0)).reason_codes
    assert alloc.CODE_MARGIN_BORROWING_DETECTED in _alloc(state=_state(margin_borrowed=None)).reason_codes
    assert alloc.CODE_CAPITAL_STATE_INVALID in _alloc(state=_state(settled_cash=120_000.0)).reason_codes


def test_level3_strategy_blocked_until_verified():
    d = _alloc(_req(strategy="xsp_vertical_credit_spread", symbol="XSP", sector="Index", amount=1_000.0))
    assert "STRATEGY_LEVEL3_UNVERIFIED" in d.reason_codes
    ok = _alloc(
        _req(strategy="xsp_vertical_credit_spread", symbol="XSP", sector="Index", amount=1_000.0, level3_verified=True)
    )
    assert ok.approved is True, ok.reason_codes


# ---------------------------------------------------------------------------
# PR D gate + rejection analytics integration
# ---------------------------------------------------------------------------


def _candidate(**overrides) -> SignalAlertCandidate:
    base = dict(
        symbol="AAPL",
        strategy="CSP",
        expiration="2027-02-05",
        dte=39,
        strike=90.0,
        required_collateral=9_000.0,
        account_nav=NAV,
        sector="Consumer",
        invalidation_level="Close below support",
        mode_label="PAPER / WATCHLIST",
        as_of="2026-12-28",
        liquidity=OptionLiquidityInput(bid=2.10, ask=2.18, open_interest=1450),
        events=EventClearanceInput(status="CLEAR", earnings_date="2027-03-01"),
    )
    base.update(overrides)
    return SignalAlertCandidate(**base)


def test_gated_allocation_inherits_pr_d_blocks():
    gate, d = alloc.evaluate_gated_allocation(
        _candidate(), _req(), _state(), _report(), _regime(), spy_above_ema200=True, now_utc=NOW_UTC
    )
    assert gate.passed is True, gate.primary_reason_codes
    assert d.approved is True, d.reason_codes

    gate2, d2 = alloc.evaluate_gated_allocation(
        _candidate(liquidity=OptionLiquidityInput(bid=1.0, ask=2.0, open_interest=10)),
        _req(),
        _state(),
        _report(),
        _regime(),
        spy_above_ema200=True,
        now_utc=NOW_UTC,
    )
    assert gate2.passed is False
    assert d2.approved is False
    assert set(gate2.primary_reason_codes) <= set(d2.reason_codes)


def test_rejection_analytics_stage_mapping_and_summary():
    for code in (
        alloc.CODE_HOLDINGS_UNRECONCILED,
        alloc.CODE_SETTLED_CASH_UNKNOWN,
        alloc.CODE_DEPLOYED_CAP,
        alloc.CODE_RESERVE_FLOOR,
        alloc.CODE_TRANCHE_CAP,
        alloc.CODE_SINGLE_NAME_CAP,
        alloc.CODE_COLLATERAL_DOUBLE_COUNT,
    ):
        assert _code_to_stage(code) == "PORTFOLIO"
    assert _code_to_stage(reg.CODE_REGIME_SPY_BELOW_EMA200) == "REGIME"

    decisions = [
        _alloc(),
        _alloc(state=_state(holdings_reconciled=False)),
        _alloc(regime=_regime("RISK_OFF", 1.14)),
    ]
    summary = alloc.allocation_results_to_rejection_summary(decisions, as_of="2026-12-28")
    assert summary["total_rejections"] == 2
    entry = decisions[1].to_rejection_entry()
    assert entry["stage"] == "PORTFOLIO"
    assert decisions[0].to_rejection_entry() is None
