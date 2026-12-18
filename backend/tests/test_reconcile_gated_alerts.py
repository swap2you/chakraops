# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""Fixture-only unit tests for PR D reconcile-gated signal & alert pipeline.

Zero live network calls, zero broker writes, deterministic UTC timestamps.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.core.alerts.reconcile_gate import (
    CODE_EARNINGS_WINDOW,
    CODE_EVENT_CLEARANCE_UNVERIFIED,
    CODE_EVENT_TRAP_BLOCKED,
    CODE_EX_DIVIDEND_WINDOW,
    CODE_HONEST_LABEL_REQUIRED,
    CODE_INVALIDATION_MISSING,
    CODE_LIQUIDITY_INVALID_QUOTES,
    CODE_LIQUIDITY_LOW_OI,
    CODE_LIQUIDITY_SPREAD_TOO_WIDE,
    CODE_LIQUIDITY_UNVERIFIED,
    CODE_MANUAL_ONLY_REQUIRED,
    CODE_RECONCILE_COLLATERAL_UNVERIFIED,
    CODE_RECONCILE_MISSING,
    CODE_RECONCILE_NOT_OK,
    CODE_RECONCILE_SCHEMA_INVALID,
    CODE_RECONCILE_STALE,
    CODE_REGIME_RISK_OFF,
    CODE_REGIME_UNKNOWN,
    CODE_REGIME_VIX_BACKWARDATION,
    CODE_REGIME_VIX_UNVERIFIED,
    CODE_RISK_BUDGET,
    CODE_SECTOR_CAP,
    EventClearanceInput,
    MarketRegimeInput,
    OptionLiquidityInput,
    ReconcileGateConfig,
    SignalAlertCandidate,
    evaluate_reconcile_gate,
    format_alert_card,
    gate_results_to_rejection_summary,
)
from app.core.broker.reconcile import (
    CLASS_CASH_MATCH,
    RECONCILE_SCHEMA_V2,
    CashReconcileDiff,
    CollateralReconcileSummary,
    FullReconcileReport,
)

NOW_UTC = datetime(2026, 12, 18, 15, 30, 0, tzinfo=timezone.utc)


def _fresh_reconcile_report(
    *,
    status: str = "OK",
    stale: bool = False,
    available_cash: float = 120_000.0,
    cash_secured_required: float = 10_000.0,
    collateral_status: str = "OK",
    generated_at: str | None = None,
    schema_version: str = RECONCILE_SCHEMA_V2,
    errors: list[str] | None = None,
    empty_broker_response: bool = False,
) -> FullReconcileReport:
    ts = generated_at if generated_at is not None else (NOW_UTC - timedelta(minutes=2)).isoformat()
    return FullReconcileReport(
        account_alias="acct_individual",
        status=status,
        schema_version=schema_version,
        generated_at=ts,
        cash=CashReconcileDiff(
            account_alias="acct_individual",
            book_cash=available_cash,
            broker_cash=available_cash,
            classification=CLASS_CASH_MATCH,
        ),
        collateral=CollateralReconcileSummary(
            account_alias="acct_individual",
            cash_secured_required=cash_secured_required,
            broker_cash=available_cash,
            available_cash=available_cash,
            shortfall=0.0 if collateral_status == "OK" else 5_000.0,
            status=collateral_status,
        ),
        stale=stale,
        errors=list(errors or []),
        empty_broker_response=empty_broker_response,
    )


def _valid_candidate(**overrides) -> SignalAlertCandidate:
    base = dict(
        symbol="AAPL",
        strategy="CSP",
        expiration="2027-01-22",
        dte=35,
        strike=175.0,
        contracts=1,
        required_collateral=17_500.0,
        account_nav=180_000.0,
        is_tier1_etf=False,
        sector="Technology",
        existing_symbol_exposure=0.0,
        existing_sector_exposure=10_000.0,
        invalidation_level="Close below $168.00 daily EMA50 or 2x credit stop",
        mode_label="PAPER / WATCHLIST",
        manual_only=True,
        as_of="2026-12-18",
        liquidity=OptionLiquidityInput(bid=2.10, ask=2.18, open_interest=1450),
        events=EventClearanceInput(
            status="CLEAR",
            earnings_date="2027-02-04",
            ex_dividend_date="2027-02-12",
        ),
        setup_summary="35 DTE CSP near Weekly EMA20 support, IV30/HV20 1.18",
        credit_mid=2.14,
    )
    base.update(overrides)
    return SignalAlertCandidate(**base)


def _valid_regime(**overrides) -> MarketRegimeInput:
    base = dict(regime="RISK_ON", vix=15.0, vix3m=17.5, as_of="2026-12-18T15:25:00+00:00")
    base.update(overrides)
    return MarketRegimeInput(**base)


# ---------------------------------------------------------------------------
# Happy path & alert card formatting
# ---------------------------------------------------------------------------


def test_pass_path_and_dyslexia_friendly_alert_card():
    candidate = _valid_candidate()
    report = _fresh_reconcile_report()
    regime = _valid_regime()

    res = evaluate_reconcile_gate(candidate, report, regime, now_utc=NOW_UTC)
    assert res.passed is True
    assert res.reasons == []
    assert res.primary_reason_codes == []
    assert res.manual_only is True
    assert res.trade_execution is False
    assert res.broker_writes is False
    assert res.sizing_pct_nav == pytest.approx(17_500.0 / 180_000.0)
    assert res.available_free_cash == pytest.approx(110_000.0)
    assert res.vix_ratio == pytest.approx(15.0 / 17.5)
    assert res.spread_dollars == pytest.approx(0.08)

    card = format_alert_card(candidate, res)
    assert "**[PAPER / WATCHLIST] — Manual Execution Only**" in card
    assert "**📌 AAPL · CSP**" in card
    assert "2027-01-22 (35 DTE)" in card
    assert "$175.00" in card
    assert "9.7% of NAV ($17,500 cash-secured)" in card
    assert "Close below $168.00 daily EMA50 or 2x credit stop" in card
    assert "CLEAR · Next earnings: 2027-02-04 · Ex-div: 2027-02-12" in card
    # Blank-line section separation for scannability
    assert "\n\n**💰 Sizing & Liquidity" in card
    assert "\n\n**🛡️ Risk & Invalidation**" in card
    assert "\n\n**✅ Event Clearance**" in card


def test_tier1_etf_allowed_up_to_15_pct_nav():
    # $25,000 / $180,000 = 13.89% -> allowed for Tier-1 ETF (<= 15%), would fail single equity (10%)
    candidate = _valid_candidate(
        symbol="SPY",
        strike=250.0,
        required_collateral=25_000.0,
        is_tier1_etf=True,
        sector="Index",
        existing_sector_exposure=0.0,
    )
    res = evaluate_reconcile_gate(candidate, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert res.passed is True


# ---------------------------------------------------------------------------
# Gate 1: Reconciliation & Cash-Only Sizing (fail-closed)
# ---------------------------------------------------------------------------


def test_blocks_when_reconcile_missing():
    res = evaluate_reconcile_gate(_valid_candidate(), None, _valid_regime(), now_utc=NOW_UTC)
    assert res.passed is False
    assert CODE_RECONCILE_MISSING in res.primary_reason_codes
    with pytest.raises(ValueError, match="Cannot format alert card for blocked candidate"):
        format_alert_card(_valid_candidate(), res)


def test_blocks_when_reconcile_schema_invalid():
    raw = _fresh_reconcile_report().to_dict()
    raw["schema_version"] = "reconcile.v1"
    res = evaluate_reconcile_gate(_valid_candidate(), raw, _valid_regime(), now_utc=NOW_UTC)
    assert res.passed is False
    assert CODE_RECONCILE_SCHEMA_INVALID in res.primary_reason_codes


def test_blocks_when_reconcile_stale_flag_or_old_timestamp():
    stale_flag_report = _fresh_reconcile_report(status="STALE", stale=True)
    res1 = evaluate_reconcile_gate(_valid_candidate(), stale_flag_report, _valid_regime(), now_utc=NOW_UTC)
    assert res1.passed is False
    assert CODE_RECONCILE_STALE in res1.primary_reason_codes

    old_ts = (NOW_UTC - timedelta(minutes=30)).isoformat()
    old_report = _fresh_reconcile_report(generated_at=old_ts)
    res2 = evaluate_reconcile_gate(_valid_candidate(), old_report, _valid_regime(), now_utc=NOW_UTC)
    assert res2.passed is False
    assert CODE_RECONCILE_STALE in res2.primary_reason_codes


def test_blocks_when_reconcile_status_not_ok_or_collateral_unverified():
    review_report = _fresh_reconcile_report(status="REVIEW")
    res1 = evaluate_reconcile_gate(_valid_candidate(), review_report, _valid_regime(), now_utc=NOW_UTC)
    assert res1.passed is False
    assert CODE_RECONCILE_NOT_OK in res1.primary_reason_codes

    bad_coll = _fresh_reconcile_report(collateral_status="SHORTFALL")
    res2 = evaluate_reconcile_gate(_valid_candidate(), bad_coll, _valid_regime(), now_utc=NOW_UTC)
    assert res2.passed is False
    assert CODE_RECONCILE_COLLATERAL_UNVERIFIED in res2.primary_reason_codes


def test_blocks_when_exceeding_cash_only_collateral_zero_margin():
    # Free cash = 20,000 - 10,000 = 10,000; candidate needs 17,500 -> BLOCK ($0 margin borrowing)
    tight_cash = _fresh_reconcile_report(available_cash=20_000.0, cash_secured_required=10_000.0)
    res = evaluate_reconcile_gate(_valid_candidate(), tight_cash, _valid_regime(), now_utc=NOW_UTC)
    assert res.passed is False
    assert CODE_RISK_BUDGET in res.primary_reason_codes


def test_blocks_single_equity_and_sector_sizing_caps():
    # Single equity: 17,500 + 2,000 = 19,500 / 180,000 = 10.8% > 10%
    over_sym = _valid_candidate(existing_symbol_exposure=2_000.0)
    res1 = evaluate_reconcile_gate(over_sym, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert res1.passed is False
    assert CODE_RISK_BUDGET in res1.primary_reason_codes

    # Sector cap: 17,500 + 30,000 = 47,500 / 180,000 = 26.4% > 25%
    over_sec = _valid_candidate(existing_sector_exposure=30_000.0)
    res2 = evaluate_reconcile_gate(over_sec, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert res2.passed is False
    assert CODE_SECTOR_CAP in res2.primary_reason_codes


# ---------------------------------------------------------------------------
# Gate 2: Market Regime (fail-closed)
# ---------------------------------------------------------------------------


def test_blocks_missing_or_unknown_regime():
    res1 = evaluate_reconcile_gate(_valid_candidate(), _fresh_reconcile_report(), None, now_utc=NOW_UTC)
    assert res1.passed is False
    assert CODE_REGIME_UNKNOWN in res1.primary_reason_codes

    res2 = evaluate_reconcile_gate(
        _valid_candidate(), _fresh_reconcile_report(), MarketRegimeInput(regime="UNKNOWN"), now_utc=NOW_UTC
    )
    assert res2.passed is False
    assert CODE_REGIME_UNKNOWN in res2.primary_reason_codes


def test_blocks_short_premium_in_risk_off_and_vix_backwardation():
    risk_off = _valid_regime(regime="RISK_OFF", vix=15.0, vix3m=17.5)
    res1 = evaluate_reconcile_gate(_valid_candidate(), _fresh_reconcile_report(), risk_off, now_utc=NOW_UTC)
    assert res1.passed is False
    assert CODE_REGIME_RISK_OFF in res1.primary_reason_codes

    backwardation = _valid_regime(regime="NEUTRAL", vix=22.0, vix3m=20.0)
    res2 = evaluate_reconcile_gate(_valid_candidate(), _fresh_reconcile_report(), backwardation, now_utc=NOW_UTC)
    assert res2.passed is False
    assert CODE_REGIME_VIX_BACKWARDATION in res2.primary_reason_codes

    missing_vix = MarketRegimeInput(regime="RISK_ON", vix=None, vix3m=None)
    res3 = evaluate_reconcile_gate(_valid_candidate(), _fresh_reconcile_report(), missing_vix, now_utc=NOW_UTC)
    assert res3.passed is False
    assert CODE_REGIME_VIX_UNVERIFIED in res3.primary_reason_codes


# ---------------------------------------------------------------------------
# Gate 3: Event & Earnings Clearance (fail-closed)
# ---------------------------------------------------------------------------


def test_blocks_unverified_or_blocked_events_and_inside_expiry_traps():
    unverified = _valid_candidate(events=EventClearanceInput(status="UNVERIFIED"))
    res1 = evaluate_reconcile_gate(unverified, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert res1.passed is False
    assert CODE_EVENT_CLEARANCE_UNVERIFIED in res1.primary_reason_codes

    explicit_block = _valid_candidate(events=EventClearanceInput(status="BLOCKED", notes="FOMC + earnings"))
    res2 = evaluate_reconcile_gate(explicit_block, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert res2.passed is False
    assert CODE_EVENT_TRAP_BLOCKED in res2.primary_reason_codes

    # Even if status says CLEAR, earnings date inside expiration window must fail-closed
    earnings_trap = _valid_candidate(
        expiration="2027-01-22",
        events=EventClearanceInput(status="CLEAR", earnings_date="2027-01-14"),
    )
    res3 = evaluate_reconcile_gate(earnings_trap, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert res3.passed is False
    assert CODE_EARNINGS_WINDOW in res3.primary_reason_codes

    ex_div_trap = _valid_candidate(
        expiration="2027-01-22",
        events=EventClearanceInput(status="CLEAR", ex_dividend_date="2026-12-21"),
    )
    res4 = evaluate_reconcile_gate(ex_div_trap, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert res4.passed is False
    assert CODE_EX_DIVIDEND_WINDOW in res4.primary_reason_codes


# ---------------------------------------------------------------------------
# Gate 4: Liquidity Gate (bid/ask spread & OI)
# ---------------------------------------------------------------------------


def test_blocks_missing_invalid_wide_spread_and_low_oi():
    missing_liq = _valid_candidate(liquidity=None)
    res1 = evaluate_reconcile_gate(missing_liq, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert CODE_LIQUIDITY_UNVERIFIED in res1.primary_reason_codes

    zero_bid = _valid_candidate(liquidity=OptionLiquidityInput(bid=0.0, ask=0.10, open_interest=1000))
    res2 = evaluate_reconcile_gate(zero_bid, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert CODE_LIQUIDITY_INVALID_QUOTES in res2.primary_reason_codes

    # Spread = 0.20 > $0.10 cap (and > 5% of mid)
    wide = _valid_candidate(liquidity=OptionLiquidityInput(bid=1.00, ask=1.20, open_interest=1200))
    res3 = evaluate_reconcile_gate(wide, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert CODE_LIQUIDITY_SPREAD_TOO_WIDE in res3.primary_reason_codes

    low_oi = _valid_candidate(liquidity=OptionLiquidityInput(bid=2.10, ask=2.15, open_interest=250))
    res4 = evaluate_reconcile_gate(low_oi, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert CODE_LIQUIDITY_LOW_OI in res4.primary_reason_codes


# ---------------------------------------------------------------------------
# Gate 5: Honest Label & Invalidation + rejection_analytics integration
# ---------------------------------------------------------------------------


def test_blocks_live_label_auto_execution_and_missing_invalidation():
    live_cand = _valid_candidate(mode_label="LIVE")
    res1 = evaluate_reconcile_gate(live_cand, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert CODE_HONEST_LABEL_REQUIRED in res1.primary_reason_codes

    auto_cand = _valid_candidate(manual_only=False)
    res2 = evaluate_reconcile_gate(auto_cand, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert CODE_MANUAL_ONLY_REQUIRED in res2.primary_reason_codes

    no_inv = _valid_candidate(invalidation_level="   ")
    res3 = evaluate_reconcile_gate(no_inv, _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    assert CODE_INVALIDATION_MISSING in res3.primary_reason_codes


def test_rejection_analytics_summary_compatibility():
    pass_res = evaluate_reconcile_gate(_valid_candidate(symbol="AAPL"), _fresh_reconcile_report(), _valid_regime(), now_utc=NOW_UTC)
    regime_block = evaluate_reconcile_gate(
        _valid_candidate(symbol="MSFT"),
        _fresh_reconcile_report(),
        _valid_regime(regime="RISK_OFF"),
        now_utc=NOW_UTC,
    )
    event_block = evaluate_reconcile_gate(
        _valid_candidate(symbol="JPM", events=EventClearanceInput(status="CLEAR", earnings_date="2027-01-14")),
        _fresh_reconcile_report(),
        _valid_regime(),
        now_utc=NOW_UTC,
    )
    portfolio_block = evaluate_reconcile_gate(
        _valid_candidate(symbol="BAC"),
        None,
        _valid_regime(),
        now_utc=NOW_UTC,
    )

    summary = gate_results_to_rejection_summary(
        [pass_res, regime_block, event_block, portfolio_block],
        as_of=NOW_UTC.isoformat(),
    )
    assert summary["symbols_considered"] == 4
    assert summary["total_rejections"] == 3
    assert summary["by_stage"]["REGIME"] == 1
    assert summary["by_stage"]["ENVIRONMENT"] == 1
    assert summary["by_stage"]["PORTFOLIO"] == 1
    assert summary["by_reason"][CODE_REGIME_RISK_OFF] == 1
    assert summary["by_reason"][CODE_EARNINGS_WINDOW] == 1
    assert summary["by_reason"][CODE_RECONCILE_MISSING] == 1

    # Verify custom config override works cleanly
    strict_cfg = ReconcileGateConfig(min_open_interest=2000)
    res_strict = evaluate_reconcile_gate(
        _valid_candidate(), _fresh_reconcile_report(), _valid_regime(), config=strict_cfg, now_utc=NOW_UTC
    )
    assert res_strict.passed is False
    assert CODE_LIQUIDITY_LOW_OI in res_strict.primary_reason_codes
