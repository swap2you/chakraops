# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR G comprehensive unit & regression tests (fixture-only, zero live network calls)."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Tuple

import pytest

from app.core.alerts.whatsapp_ticket_formatter import (
    PAPER_BADGE,
    build_ticket_from_bridged_signal,
    format_whatsapp_ticket,
)
from app.core.broker.models import (
    BrokerBalances,
    BrokerSnapshot,
    EquityPosition,
    OptionPosition,
)
from app.core.broker.snapshot_store import (
    reset_snapshot_store_dir,
    save_reconcile_receipt,
    save_snapshot,
    set_snapshot_store_dir,
)
from app.core.decision_engine.round4_rules import (
    CODE_CC_EXDIV_ASSIGNMENT_RISK,
    CODE_CC_PROFIT_TAKE_BAND,
    CODE_DELTA_BREACH,
    CODE_DELTA_OUT_OF_BAND,
    CODE_DTE_OUT_OF_WINDOW,
    CODE_EXIT_21_DTE,
    CODE_PROFIT_TAKE_50PCT,
    CODE_STOP_2X_CREDIT,
    CODE_STRIKE_BREACH,
    CODE_VIX_DELTA_TIGHTENED,
    CODE_XSP_MANDATORY_21_DTE,
    check_round4_entry,
    evaluate_round4_management,
    get_round4_entry_window,
)
from app.core.decision_engine.round5_soft_bands import (
    CODE_CASH_FLOOR_BREACH,
    CODE_DTE_SOFT_REVIEW_BAND,
    CODE_ENVELOPE_CAP_EXCEEDED,
    CODE_MARGIN_FORBIDDEN,
    CODE_NO_AUTO_AVERAGE_DOWN,
    CODE_QUICK_PROFIT_20_30PCT,
    CODE_STANDARD_PROFIT_50PCT,
    LotEnvelopeTracker,
    LotPosition,
    evaluate_round5_soft_bands,
)
from app.core.decision_engine.signal_calibration import (
    CODE_FLOOR_DISORDERLY_TAPE,
    CODE_FLOOR_RISK_OFF,
    CODE_FLOOR_XSP_IC_REGIME,
    CODE_GRADE_C_PAPER_ONLY,
    rank_daily_candidates,
    score_texture_0_100,
)
from app.core.decision_engine.signal_engine import (
    MtfSignalInput,
    SignalDecision,
    evaluate_calibrated_signal,
    evaluate_signal,
)
from app.core.events.event_feeds_adapter import (
    DailyEventFeedAdapter,
    parse_fed_rss_xml,
    parse_federal_register_json,
    parse_nasdaq_dividends_json,
    parse_nasdaq_earnings_json,
    parse_orats_cores_events,
    parse_sec_edgar_submissions_8k,
    score_catalyst_headline,
)
from app.core.gates.event_blackout_gate import (
    ALLOW_IV_CRUSH,
    EventAction,
    EventReason,
    RegimeOverride,
    evaluate_event_gate,
)
from app.core.observability.rejection_analytics import _code_to_stage
from app.core.options.track05_chain_selector import (
    CODE_CC_BELOW_COST_BASIS,
    CODE_ORATS_STALE_OR_INVALID,
    select_cc_contract,
    select_csp_contract,
    select_xsp_bpcs,
    select_xsp_iron_condor,
)
from app.core.options.v2.cc_chain_v2 import Stage2V2Result as CcStage2Result
from app.core.options.v2.csp_chain_v2 import Stage2V2Result as CspStage2Result
from app.core.portfolio.strategy_signal_bridge import (
    broker_snapshot_to_account_snapshot,
    evaluate_bridged_signal,
    load_broker_snapshot,
)

NOW_UTC = datetime(2026, 12, 28, 15, 30, 0, tzinfo=timezone.utc)


def _mtf_input(**overrides: Any) -> MtfSignalInput:
    base: Dict[str, Any] = {
        "symbol": "AAPL",
        "position_state": "FLAT",
        "bar_confirmed": True,
        "data_age_seconds": 60.0,
        "regime": "RISK_ON",
        "close": 200.0,
        "ema_fast": 198.0,
        "ema_mid": 192.0,
        "ema_slow": 180.0,
        "ema_mid_prev": 190.0,
        "weekly_close": 200.0,
        "weekly_ema": 190.0,
        "rsi": 50.0,
        "adx": 24.0,
        "atr": 3.0,
        "atr_pct": 1.5,
        "hv_ratio": 1.0,
        "rs_up": True,
        "iv_rank": 42.0,
        "support": 197.0,
        "resistance": 203.0,
        "strategy_id": "wheel_csp",
    }
    base.update(overrides)
    return MtfSignalInput(**base)


def _good_broker_snapshot() -> BrokerSnapshot:
    return BrokerSnapshot(
        account_alias="acct_individual",
        fetched_at=(NOW_UTC - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
        balances=BrokerBalances(cash=110_000.0, buying_power=110_000.0, equity=180_000.0, market_value=70_000.0),
        equity_positions=[EquityPosition(symbol="AAPL", quantity=200, average_cost=180.0, market_value=40_000.0),
                          EquityPosition(symbol="MSFT", quantity=100, average_cost=280.0, market_value=30_000.0)],
        option_positions=[
            OptionPosition(symbol="NVDA", option_type="put", strike=170.0, expiration="2027-01-15", quantity=1, side="short"),
            OptionPosition(symbol="AAPL", option_type="call", strike=215.0, expiration="2027-01-15", quantity=1, side="short"),
        ],
        freshness="fresh",
        completeness="complete",
        errors=[],
        stale=False,
    )


# ==========================================================================
# 1. Robinhood read-only snapshot bridge & fail-closed tests
# ==========================================================================

def test_broker_snapshot_adapter_computes_reserves_without_double_counting():
    snap = broker_snapshot_to_account_snapshot(
        _good_broker_snapshot(),
        reconcile_receipt={"status": "OK", "stale": False, "errors": []},
        now_utc=NOW_UTC,
    )
    assert snap.read_only is True
    assert snap.commitments_valid is True
    assert snap.holdings_reconciled is True
    assert snap.nav == pytest.approx(180_000.0)
    assert snap.existing_stock_value == pytest.approx(70_000.0)
    assert snap.settled_cash == pytest.approx(110_000.0)
    assert snap.short_put_assignment_reserve == pytest.approx(17_000.0)
    # Unencumbered cash = 110k - 17k reserve - 0 CC collateral = 93k (no double-count)
    assert snap.unencumbered_cash == pytest.approx(93_000.0)
    assert "acct_individual" in snap.source
    summary = snap.safe_summary()
    assert summary["orders_enabled"] is False and summary["read_only"] is True


def test_broker_snapshot_store_and_provider_read_only(tmp_path):
    set_snapshot_store_dir(tmp_path)
    try:
        bs = _good_broker_snapshot()
        save_snapshot(bs)
        save_reconcile_receipt({"account_alias": "acct_individual", "status": "OK", "stale": False, "errors": []})
        loaded = load_broker_snapshot(account_alias="acct_individual", now_utc=NOW_UTC)
        assert loaded is not None and loaded.commitments_valid is True and loaded.holdings_reconciled is True

        class _FakeReadProvider:
            def sync_snapshot(self, alias: str) -> BrokerSnapshot:
                assert alias == "acct_individual"
                return bs

        via_provider = load_broker_snapshot(account_alias="acct_individual", provider=_FakeReadProvider(), now_utc=NOW_UTC)
        assert via_provider is not None and via_provider.unencumbered_cash == pytest.approx(93_000.0)
    finally:
        reset_snapshot_store_dir()


def test_broker_snapshot_fail_closed_on_stale_errored_zero_wipe_or_unreconciled():
    stale_bs = _good_broker_snapshot()
    stale_bs.stale = True
    s1 = broker_snapshot_to_account_snapshot(stale_bs, reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC)
    assert s1.commitments_valid is False and s1.unencumbered_cash is None

    zero_bs = _good_broker_snapshot()
    zero_bs.balances = BrokerBalances(cash=0.0, buying_power=0.0, equity=0.0, market_value=0.0)
    s2 = broker_snapshot_to_account_snapshot(zero_bs, reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC)
    assert s2.commitments_valid is False

    unrec = broker_snapshot_to_account_snapshot(_good_broker_snapshot(), reconcile_receipt=None, now_utc=NOW_UTC)
    assert unrec.holdings_reconciled is None

    old_bs = _good_broker_snapshot()
    old_bs.fetched_at = (NOW_UTC - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    s3 = broker_snapshot_to_account_snapshot(old_bs, reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC)
    assert s3.commitments_valid is False


# ==========================================================================
# 2. Live ORATS chain selector + freshness + WhatsApp tickets + XSP multi-leg
# ==========================================================================

def _fresh_orats_rows(ticker: str, exp: str = "2027-02-05") -> Dict[str, Any]:
    ts = (NOW_UTC - timedelta(seconds=120)).isoformat().replace("+00:00", "Z")
    return {
        "data": [
            {
                "ticker": ticker,
                "expirDate": exp,
                "strike": 580.0,
                "putDelta": -0.18,
                "callDelta": 0.82,
                "putBidPrice": 2.40,
                "putAskPrice": 2.60,
                "callBidPrice": 25.0,
                "callAskPrice": 25.4,
                "updatedAt": ts,
            },
            {
                "ticker": ticker,
                "expirDate": exp,
                "strike": 575.0,
                "putDelta": -0.11,
                "callDelta": 0.89,
                "putBidPrice": 1.10,
                "putAskPrice": 1.20,
                "callBidPrice": 29.0,
                "callAskPrice": 29.4,
                "updatedAt": ts,
            },
            {
                "ticker": ticker,
                "expirDate": exp,
                "strike": 585.0,
                "putDelta": -0.14,
                "callDelta": 0.86,
                "putBidPrice": 3.40,
                "putAskPrice": 3.60,
                "callBidPrice": 20.0,
                "callAskPrice": 20.4,
                "updatedAt": ts,
            },
            {
                "ticker": ticker,
                "expirDate": exp,
                "strike": 615.0,
                "putDelta": -0.86,
                "callDelta": 0.15,
                "putBidPrice": 18.0,
                "putAskPrice": 18.4,
                "callBidPrice": 1.80,
                "callAskPrice": 2.00,
                "updatedAt": ts,
            },
            {
                "ticker": ticker,
                "expirDate": exp,
                "strike": 620.0,
                "putDelta": -0.91,
                "callDelta": 0.09,
                "putBidPrice": 22.0,
                "putAskPrice": 22.4,
                "callBidPrice": 0.70,
                "callAskPrice": 0.80,
                "updatedAt": ts,
            },
        ]
    }


def test_csp_selector_fresh_populates_whatsapp_ticket_no_na():
    def _fake_csp_runner(sym, spot, **kwargs):
        assert kwargs["dte_min"] == 30 and kwargs["dte_max"] == 45
        assert kwargs["delta_lo"] == 0.20 and kwargs["delta_hi"] == 0.25
        return CspStage2Result(
            success=True,
            spot_used=spot,
            available=True,
            selected_trade={
                "symbol": sym,
                "exp": "2027-02-05",
                "strike": 185.0,
                "abs_delta": 0.22,
                "bid": 2.40,
                "ask": 2.60,
                "credit_estimate": 2.40,
            },
        )

    contract = select_csp_contract(
        "AAPL",
        200.0,
        # N3: injected runner trade (AAPL 185 put) must be listed in the verified payload
        orats_payload={
            "data": _fresh_orats_rows("AAPL")["data"]
            + [dict(_fresh_orats_rows("AAPL")["data"][0], strike=185.0, putDelta=-0.22, putBidPrice=2.40, putAskPrice=2.60)]
        },
        as_of_date=date(2026, 12, 28),
        vix=17.0,
        max_collateral=20_000.0,
        now_utc=NOW_UTC,
        stage2_runner=_fake_csp_runner,
    )
    assert contract.available is True and contract.data_fresh is True
    assert contract.short_strike == 185.0 and contract.limit_price == 2.50
    assert contract.quantity == 1 and contract.collateral == 18_500.0
    assert contract.max_loss == 18_250.0 and contract.dte == 39

    snap = broker_snapshot_to_account_snapshot(
        _good_broker_snapshot(),
        reconcile_receipt={"status": "OK", "stale": False, "errors": []},
        now_utc=NOW_UTC,
    )
    bridged = evaluate_bridged_signal(
        _mtf_input(),
        snap,
        strategy_track05_id="wheel_csp",
        sector="Technology",
        proposed_risk=contract.collateral,
        vix=17.0,
        vix3m=19.5,
        recent_regime_closes=["RISK_ON", "RISK_ON"],
        reconcile_report={"schema_version": "reconcile.v2", "status": "OK", "reconciled": True},
        spy_above_ema200=True,
        selected_contract=contract,
    )
    ticket = build_ticket_from_bridged_signal(bridged, contract)
    rendered = format_whatsapp_ticket(ticket)
    assert "$185.00 PUT / 2027-02-05 / 1" in rendered
    assert "$2.50" in rendered and "$18,500.00" in rendered and "$18,250.00" in rendered
    assert "N/A" not in rendered
    assert PAPER_BADGE in rendered


def test_orats_selector_fails_closed_when_stale():
    stale_payload = _fresh_orats_rows("AAPL")
    stale_ts = (NOW_UTC - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    for r in stale_payload["data"]:
        r["updatedAt"] = stale_ts
    contract = select_csp_contract("AAPL", 200.0, orats_payload=stale_payload, now_utc=NOW_UTC)
    assert contract.available is False and contract.data_fresh is False
    assert CODE_ORATS_STALE_OR_INVALID in contract.reason_codes


def test_cc_selector_enforces_cost_basis_and_repair_window():
    def _fake_cc(sym, spot, **kwargs):
        assert kwargs["dte_min"] == 21 and kwargs["dte_max"] == 35
        return CcStage2Result(
            success=True, spot_used=spot, available=True,
            selected_trade={"symbol": sym, "exp": "2027-01-22", "strike": 195.0, "abs_delta": 0.18, "bid": 1.80, "ask": 2.00},
        )
    blocked = select_cc_contract(
        "AAPL", 190.0, held_shares=200, existing_short_call_contracts=0, cost_basis=200.0, is_repair=True,
        # N3: injected runner trade (AAPL 195 call) must be listed in the verified payload
        orats_payload={
            "data": _fresh_orats_rows("AAPL")["data"]
            + [dict(_fresh_orats_rows("AAPL")["data"][0], expirDate="2027-01-22", strike=195.0)]
        },
        now_utc=NOW_UTC, stage2_runner=_fake_cc,
    )
    assert blocked.available is False and CODE_CC_BELOW_COST_BASIS in blocked.reason_codes


def test_xsp_bpcs_and_iron_condor_multileg_selection_and_paper_gating():
    payload = _fresh_orats_rows("XSP", exp="2027-02-05")
    bpcs = select_xsp_bpcs(payload, as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    assert bpcs.available is True and bpcs.data_fresh is True
    assert bpcs.paper_only is True  # PAPER until XSP permissions explicitly verified
    assert bpcs.short_strike == 580.0 and bpcs.long_strike == 575.0
    # short mid 2.50 - long mid 1.15 = 1.35 >= 25% of $5 width ($1.25)
    assert bpcs.limit_price == pytest.approx(1.35)
    assert bpcs.max_loss == pytest.approx(365.0) and bpcs.max_profit == pytest.approx(135.0)

    ic = select_xsp_iron_condor(payload, as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    assert ic.available is True and ic.paper_only is True
    assert ic.instrument == "iron_condor"
    assert ic.short_strike == 580.0 or ic.short_strike == 585.0
    assert ic.call_short_strike == 615.0 and ic.call_long_strike == 620.0
    assert ic.max_loss is not None and ic.limit_price is not None and ic.limit_price > 0

    ic_verified = select_xsp_iron_condor(payload, as_of_date=date(2026, 12, 28), now_utc=NOW_UTC, xsp_permissions_verified=True)
    assert ic_verified.paper_only is False


# ==========================================================================
# 3. Quant Council Round 4 (30-45 DTE, VIX > 22, management checkpoints)
# ==========================================================================

def test_round4_entry_windows_and_vix_tightening():
    w_std = get_round4_entry_window("wheel_csp", vix=18.0)
    assert w_std is not None and (w_std.dte_min, w_std.dte_max) == (30, 45)
    assert (w_std.delta_lo, w_std.delta_hi) == (0.20, 0.25) and w_std.vix_tightened is False

    w_hi = get_round4_entry_window("wheel_csp", vix=24.5)
    assert w_hi is not None and (w_hi.delta_lo, w_hi.delta_hi) == (0.15, 0.20) and w_hi.vix_tightened is True

    w_xsp = get_round4_entry_window("xsp_bpcs")
    assert w_xsp is not None and (w_xsp.preferred_dte_min, w_xsp.preferred_dte_max) == (35, 45)

    w_rep = get_round4_entry_window("cc_overlay", is_repair=True)
    assert w_rep is not None and (w_rep.dte_min, w_rep.dte_max) == (21, 35) and w_rep.delta_hi == 0.20

    chk_bad = check_round4_entry("wheel_csp", dte=14, abs_delta=0.23, vix=24.0)
    assert not chk_bad.allowed
    assert CODE_DTE_OUT_OF_WINDOW in chk_bad.reason_codes
    assert CODE_DELTA_OUT_OF_BAND in chk_bad.reason_codes
    assert CODE_VIX_DELTA_TIGHTENED in chk_bad.warnings


def test_round4_management_checkpoints_profit_time_stop_breach():
    # 2x credit stop -> P0 SELL
    stop = evaluate_round4_management("wheel_csp", dte=30, original_credit=2.0, current_debit=4.1)
    assert stop.action == "SELL" and stop.priority == "P0" and CODE_STOP_2X_CREDIT in stop.reason_codes

    # 50% profit take -> P1 TRIM
    prof = evaluate_round4_management("wheel_csp", dte=32, original_credit=2.0, current_debit=0.95)
    assert prof.action == "TRIM" and prof.priority == "P1" and CODE_PROFIT_TAKE_50PCT in prof.reason_codes

    # CC 50-65% profit band -> P1 TRIM
    cc_prof = evaluate_round4_management("cc_overlay", dte=28, original_credit=2.0, current_debit=0.80)
    assert cc_prof.action == "TRIM" and CODE_CC_PROFIT_TAKE_BAND in cc_prof.reason_codes

    # 21 DTE checkpoint: CSP TRIM vs XSP mandatory SELL
    t_csp = evaluate_round4_management("wheel_csp", dte=21, original_credit=2.0, current_debit=1.5)
    assert t_csp.action == "TRIM" and CODE_EXIT_21_DTE in t_csp.reason_codes
    t_xsp = evaluate_round4_management("xsp_bpcs", dte=21, original_credit=1.35, current_debit=1.10)
    assert t_xsp.action == "SELL" and CODE_XSP_MANDATORY_21_DTE in t_xsp.reason_codes

    # Delta & strike breach + CC ex-div risk
    br = evaluate_round4_management("wheel_csp", dte=30, original_credit=2.0, current_debit=2.5, short_abs_delta=0.38, spot=169.0, short_strike=170.0)
    assert CODE_DELTA_BREACH in br.reason_codes and CODE_STRIKE_BREACH in br.reason_codes

    cc_div = evaluate_round4_management("cc_overlay", dte=30, original_credit=2.0, current_debit=2.1, call_extrinsic=0.15, upcoming_dividend=0.30, is_itm=True)
    assert CODE_CC_EXDIV_ASSIGNMENT_RISK in cc_div.reason_codes


def test_signal_engine_integrates_round4_stop_and_entry_window():
    stop_sig = evaluate_signal(
        _mtf_input(position_state="OPEN_SHORT_PUT", original_credit=2.0, current_debit=4.2, dte=30),
        gates_allowed=False,
    )
    assert stop_sig.action == "SELL" and CODE_STOP_2X_CREDIT in stop_sig.reason_codes

    bad_dte = evaluate_signal(_mtf_input(proposed_dte=10, proposed_delta=0.22), gates_allowed=True)
    assert bad_dte.action == "HOLD" and CODE_DTE_OUT_OF_WINDOW in bad_dte.reason_codes


# ==========================================================================
# 4. Ren & Kai Event-Blackout Gates + $0 Daily-Polled Feed Adapter
# ==========================================================================

def _clear_event_payload(**overrides: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "strategy_id": "wheel_csp",
        "symbol": "AAPL",
        "as_of_date": date(2026, 12, 28),
        "expiry": date(2027, 1, 22),
        "dte": 25,
        "earnings_date": date(2027, 2, 20),
        "earnings_status": "confirmed",
        "earnings_timing": "AMC",
        "macro_calendar_ok": True,
        "vix": 17.5,
        "spy_intraday_pct": 0.2,
        "now_et_hhmm": 1100,
        "holidays": [date(2026, 12, 25), date(2027, 1, 1)],
    }
    base.update(overrides)
    return base


def test_event_gate_earnings_blackout_iv_crush_and_fail_closed():
    assert ALLOW_IV_CRUSH is False
    ok = evaluate_event_gate(_clear_event_payload(), now_utc=NOW_UTC)
    assert ok.allow_entry is True and ok.allow_close is True and ok.allow_iv_crush is False

    # T-4 TD earnings window
    in_win = evaluate_event_gate(_clear_event_payload(as_of_date=date(2026, 12, 18), expiry=date(2026, 12, 23), earnings_date=date(2026, 12, 24)), now_utc=NOW_UTC)
    assert not in_win.allow_entry and EventReason.EARNINGS_WINDOW.value in in_win.reasons

    # Expiry spans earnings
    spans = evaluate_event_gate(_clear_event_payload(expiry=date(2027, 2, 20), earnings_date=date(2027, 2, 20)), now_utc=NOW_UTC)
    assert not spans.allow_entry and EventReason.EARNINGS_EXPIRY_SPANS.value in spans.reasons

    # Unknown earnings / ORATS 0000-00-00 fails closed
    unk = evaluate_event_gate(_clear_event_payload(earnings_date="0000-00-00"), now_utc=NOW_UTC)
    assert not unk.allow_entry and unk.fail_closed_triggered is True
    assert EventReason.EARNINGS_DATE_UNKNOWN.value in unk.reasons

    # IV_CRUSH hard OFF
    ivc = evaluate_event_gate(_clear_event_payload(iv_crush_requested=True), now_utc=NOW_UTC)
    assert not ivc.allow_entry and ivc.allow_iv_crush is False
    assert EventReason.IV_CRUSH_DISABLED.value in ivc.reasons


def test_event_gate_exdiv_cc_overlay_and_macro_and_tier_b():
    # Ex-div T-3 TD with extrinsic <= 1.25 * dividend
    cc_blk = evaluate_event_gate(
        _clear_event_payload(
            strategy_id="cc_overlay",
            as_of_date=date(2027, 2, 5),
            expiry=date(2027, 2, 19),
            earnings_date=date(2027, 5, 1),
            dividend_payer=True,
            ex_div_date=date(2027, 2, 10),
            dividend_amount=0.30,
            short_call_extrinsic=0.35,
        ),
        now_utc=NOW_UTC,
    )
    assert not cc_blk.allow_entry and EventReason.EXDIV_EARLY_ASSIGNMENT_RISK.value in cc_blk.reasons

    # Tier-1 macro FOMC before 15:00 ET
    fomc = evaluate_event_gate(_clear_event_payload(fomc_today=True, now_et_hhmm=1330), now_utc=NOW_UTC)
    assert not fomc.allow_entry and EventReason.MACRO_TIER1_WINDOW.value in fomc.reasons

    # Tier B systemic shock -> regime_override RISK_OFF
    shock = evaluate_event_gate(_clear_event_payload(vix=33.0, spy_intraday_pct=-3.1), now_utc=NOW_UTC)
    assert not shock.allow_entry and shock.regime_override == RegimeOverride.RISK_OFF.value
    assert EventReason.GEO_TIER_B_RISK_OFF.value in shock.reasons

    # Risk-increasing roll blocked; closing always allowed
    roll = evaluate_event_gate(_clear_event_payload(action=EventAction.ROLL_RISK_INCREASING.value), now_utc=NOW_UTC)
    assert roll.allow_roll is False and roll.allow_close is True
    assert EventReason.ROLL_RISK_INCREASING.value in roll.reasons

    # Rejection analytics stage mapping
    assert _code_to_stage(EventReason.EARNINGS_DATE_UNKNOWN.value) == "ENVIRONMENT"
    assert _code_to_stage(EventReason.EXDIV_EARLY_ASSIGNMENT_RISK.value) == "ENVIRONMENT"
    assert _code_to_stage(EventReason.GEO_TIER_B_RISK_OFF.value) == "REGIME"


def test_zero_dollar_event_feeds_adapter_parsers_caching_and_fail_closed():
    # 1) ORATS /datav2/cores: rejects nextErn="0000-00-00", keeps divDate
    cores = parse_orats_cores_events({"data": [{"ticker": "AAPL", "nextErn": "0000-00-00", "lastErn": "2026-11-02", "wksNextErn": 6, "divDate": "2027-02-10", "divAmt": 0.27}]})
    assert cores["AAPL"].next_earnings_date is None
    assert cores["AAPL"].ex_div_date == date(2027, 2, 10) and cores["AAPL"].div_amount == pytest.approx(0.27)

    # 2) Nasdaq earnings & dividends JSON
    ne = parse_nasdaq_earnings_json({"data": {"rows": [{"symbol": "BAC", "time": "time-pre-market"}]}}, date(2027, 1, 15))
    assert ne["BAC"].timing == "BMO" and ne["BAC"].earnings_date == date(2027, 1, 15)
    nd = parse_nasdaq_dividends_json({"data": {"calendar": {"rows": [{"symbol": "AAPL", "dividend_Ex_Date": "02/10/2027", "dividend_Rate": "0.27"}]}}})
    assert nd["AAPL"].ex_div_date == date(2027, 2, 10)

    # 3) SEC EDGAR 8-K submissions
    sec = parse_sec_edgar_submissions_8k({"filings": {"recent": {"form": ["8-K", "10-Q"], "filingDate": ["2026-11-17", "2026-11-01"], "items": [["2.02", "9.01"], []], "accessionNumber": ["0001", "0002"]}}}, "NVDA")
    assert len(sec) == 1 and "2.02" in sec[0].items

    # 4) Federal Register + Fed RSS (with UTF-8 BOM!) + S0-S3 scoring
    fr = parse_federal_register_json({"results": [{"title": "Final rule imposes export control on Nvidia chips", "publication_date": "2026-12-18"}]}, ticker_aliases={"nvidia": "NVDA"})
    assert fr[0].severity >= 2 and "NVDA" in fr[0].matched_symbols
    spec_h = score_catalyst_headline("Fed reportedly considers emergency FOMC cut", source="news", source_tier=2)
    assert spec_h.severity < 3  # speculative can never be S3
    bom_rss = b"\xef\xbb\xbf<?xml version=\"1.0\"?><rss><channel><item><title>Emergency FOMC inter-meeting statement effective immediately</title><pubDate>Thu, 17 Dec 2026</pubDate></item></channel></rss>"
    fed_items = parse_fed_rss_xml(bom_rss)
    assert len(fed_items) == 1 and fed_items[0].severity == 3 and fed_items[0].tier_classification == "TIER_B"

    # 5) Daily cache & fail-closed on error
    calls: List[str] = []
    def _ok_fetcher(url: str, headers: Mapping[str, str], timeout: float) -> Tuple[int, bytes]:
        calls.append(url)
        if "calendar/earnings" in url:
            return 200, json.dumps({"data": {"rows": [{"symbol": "BAC", "time": "time-pre-market"}]}}).encode()
        if "calendar/dividends" in url:
            return 200, json.dumps({"data": {"calendar": {"rows": []}}}).encode()
        if "federalregister.gov" in url:
            return 200, json.dumps({"results": []}).encode()
        return 200, bom_rss

    adapter = DailyEventFeedAdapter(fetcher=_ok_fetcher, clock=lambda: 100.0)
    b1 = adapter.poll_daily(calendar_date=date(2027, 1, 15), now_utc=NOW_UTC)
    b2 = adapter.poll_daily(calendar_date=date(2027, 1, 15), now_utc=NOW_UTC)
    assert b1.fail_closed is False and b2.fail_closed is False
    assert len(calls) == 4  # second poll hit TTL cache (0 extra requests)

    def _err_fetcher(url: str, headers: Mapping[str, str], timeout: float) -> Tuple[int, bytes]:
        return 503, b"service unavailable"
    bad_adapter = DailyEventFeedAdapter(fetcher=_err_fetcher)
    b_err = bad_adapter.poll_daily(calendar_date=date(2027, 1, 15), now_utc=NOW_UTC)
    assert b_err.fail_closed is True and len(b_err.feed_errors) >= 4


# ==========================================================================
# 5. REN-6 Bug Fixes, 0-100 Texture Scoring & Round 5 Soft Bands / Lots
# ==========================================================================

def test_bugfix1_cc_overlay_entry_path_with_open_shares():
    # FLAT still blocks with CC_REQUIRES_HELD_SHARES
    flat_cc = evaluate_signal(_mtf_input(strategy_id="cc_overlay", position_state="FLAT"), gates_allowed=True)
    assert flat_cc.action == "HOLD" and "CC_REQUIRES_HELD_SHARES" in flat_cc.reason_codes

    # OPEN_SHARES now fires dedicated CC_INCOME_SETUP instead of falling into share-ADD
    open_cc = evaluate_signal(
        _mtf_input(strategy_id="cc_overlay", position_state="OPEN_SHARES", rsi=58.0, held_shares=200, existing_short_calls=0, cost_basis=190.0, proposed_strike=210.0),
        gates_allowed=True,
    )
    assert open_cc.action == "BUY" and "CC_INCOME_SETUP" in open_cc.reason_codes
    assert open_cc.grade in {"A", "B"}


def test_bugfix2_xsp_bpcs_and_iron_condor_bypass_single_stock_csp_gate():
    # XSP BPCS works even with rs_up=False and without strict single-stock dailyStack
    bpcs = evaluate_signal(
        _mtf_input(strategy_id="xsp_bpcs", symbol="XSP", rs_up=False, ema_fast=191.0, ema_mid=192.0, close=195.0, vix=20.0),
        gates_allowed=True,
    )
    assert bpcs.action == "BUY" and "XSP_BPCS_SETUP" in bpcs.reason_codes

    # XSP Iron Condor wants a RANGE (low ADX, no dailyStack) in RISK_ON, and blocks in CAUTION
    ic_ok = evaluate_signal(
        _mtf_input(strategy_id="xsp_iron_condor", symbol="XSP", regime="RISK_ON", adx=15.0, ema_fast=201.0, ema_mid=199.0, close=200.0, weekly_close=185.0, rs_up=False, iv_rank=38.0),
        gates_allowed=True,
    )
    assert ic_ok.action == "BUY" and "XSP_IRON_CONDOR_SETUP" in ic_ok.reason_codes

    ic_caution = evaluate_signal(
        _mtf_input(strategy_id="xsp_iron_condor", symbol="XSP", regime="CAUTION", adx=15.0),
        gates_allowed=True,
    )
    assert ic_caution.action == "HOLD" and CODE_FLOOR_XSP_IC_REGIME in ic_caution.reason_codes


def test_ren6_texture_scoring_tiers_hard_gates_and_top3_ranking():
    # Grade A (>=80) -> 1.0x
    a = evaluate_calibrated_signal(_mtf_input(rsi=50.0, iv_rank=45.0), gates_allowed=True)
    assert a.action == "BUY" and a.grade == "A" and a.size_multiplier == pytest.approx(1.0)

    # Grade B (65-79) -> 0.60x; CAUTION applies extra 0.5x -> 0.30x
    b_res = score_texture_0_100(_mtf_input(rsi=66.0, adx=15.0, rs_up=False, support=None, iv_rank=35.0), strategy_id="wheel_csp")
    assert b_res.grade == "B" and b_res.base_size_multiplier == pytest.approx(0.60)
    b_caut = score_texture_0_100(_mtf_input(regime="CAUTION", rsi=66.0, adx=15.0, rs_up=False, support=None, iv_rank=35.0), strategy_id="wheel_csp")
    assert b_caut.grade == "B" and b_caut.effective_size_multiplier == pytest.approx(0.30)

    # Grade C (50-64) -> PAPER only (0.0x, HOLD)
    c_sig = evaluate_calibrated_signal(
        _mtf_input(regime="CAUTION", ema_fast=190.0, ema_mid=192.0, rsi=65.0, adx=12.0, rs_up=False, support=None, iv_rank=25.0),
        gates_allowed=True,
    )
    assert c_sig.action == "HOLD" and c_sig.grade == "C" and c_sig.size_multiplier == 0.0
    assert CODE_GRADE_C_PAPER_ONLY in c_sig.reason_codes

    # Hard RISK_OFF and ATR% >= 8.0 remain hard blocks
    ro = score_texture_0_100(_mtf_input(regime="RISK_OFF"), strategy_id="wheel_csp")
    assert ro.floor_passed is False and CODE_FLOOR_RISK_OFF in ro.floor_reasons
    dis = score_texture_0_100(_mtf_input(atr_pct=8.5), strategy_id="wheel_csp")
    assert dis.floor_passed is False and CODE_FLOOR_DISORDERLY_TAPE in dis.floor_reasons

    # Top-3/day ranking + repeat suppression unless grade improves
    cands = [
        SignalDecision(symbol="AAPL", action="BUY", strategy_id="wheel_csp", position_state="FLAT", score=92, grade="A"),
        SignalDecision(symbol="MSFT", action="BUY", strategy_id="wheel_csp", position_state="FLAT", score=88, grade="A"),
        SignalDecision(symbol="NVDA", action="BUY", strategy_id="wheel_csp", position_state="FLAT", score=85, grade="A"),
        SignalDecision(symbol="META", action="BUY", strategy_id="wheel_csp", position_state="FLAT", score=82, grade="A"),
        SignalDecision(symbol="AMD", action="HOLD", strategy_id="wheel_csp", position_state="FLAT", score=58, grade="C"),
    ]
    top3 = rank_daily_candidates(cands, max_per_day=3, recent_symbol_grades={"MSFT": "A", "NVDA": "B"})
    syms = [c.symbol for c in top3]
    # MSFT suppressed (same grade A); NVDA allowed (improved B->A); AMD excluded (grade C)
    assert syms == ["AAPL", "NVDA", "META"]


def test_round5_soft_profit_bands_and_per_lot_envelope_tracker():
    # 20-30% quick partial exit band + 21-28 DTE review warning
    quick = evaluate_round5_soft_bands(original_credit=2.0, current_debit=1.50, dte=25, allow_quick_partial=True)
    assert quick.band == "QUICK_20_30PCT" and quick.suggested_action == "TRIM"
    assert CODE_QUICK_PROFIT_20_30PCT in quick.reason_codes
    assert CODE_DTE_SOFT_REVIEW_BAND in quick.warnings

    # 50% standard take
    std = evaluate_round5_soft_bands(original_credit=2.0, current_debit=0.95, dte=30)
    assert std.band == "STANDARD_50PCT" and CODE_STANDARD_PROFIT_50PCT in std.reason_codes

    # Per-lot envelope strictly capped at $40K even if caller passes higher cap
    tracker = LotEnvelopeTracker(envelope_cap=60_000.0, max_lots=5, reserved_risk=17_000.0)
    assert tracker.envelope_cap == 40_000.0
    assert tracker.remaining_envelope == 23_000.0

    # Open Lot 1 ($10K)
    d1 = tracker.open_lot(
        LotPosition(lot_id="L1", symbol="AAPL", strategy_id="wheel_csp", initial_max_loss=10_000.0, entry_credit=250.0),
        hard_gates_passed=True, margin_borrowed=0.0, unencumbered_cash=95_000.0,
    )
    assert d1.approved is True and tracker.remaining_envelope == 13_000.0

    # Margin > 0 rejected (hard $0 margin)
    d_margin = tracker.check_add_lot(5_000.0, symbol="MSFT", hard_gates_passed=True, margin_borrowed=100.0)
    assert not d_margin.approved and CODE_MARGIN_FORBIDDEN in d_margin.reason_codes

    # Averaging down on same symbol rejected
    d_avg = tracker.check_add_lot(5_000.0, symbol="AAPL", hard_gates_passed=True, at_or_above_cost=False)
    assert not d_avg.approved and CODE_NO_AUTO_AVERAGE_DOWN in d_avg.reason_codes

    # Exceeding $40K cap rejected
    d_cap = tracker.check_add_lot(15_000.0, symbol="MSFT", hard_gates_passed=True)
    assert not d_cap.approved and CODE_ENVELOPE_CAP_EXCEEDED in d_cap.reason_codes

    # Breaching $72K cash floor rejected
    d_floor = tracker.check_add_lot(10_000.0, symbol="MSFT", hard_gates_passed=True, unencumbered_cash=75_000.0)
    assert not d_floor.approved and CODE_CASH_FLOOR_BREACH in d_floor.reason_codes

    # Partial exit (50% of L1) frees $5K inside the $40K envelope
    tracker.record_partial_exit("L1", exit_fraction=0.50, realized_profit_pct=0.25)
    assert tracker.remaining_envelope == 18_000.0
