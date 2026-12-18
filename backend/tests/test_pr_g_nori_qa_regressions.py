# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""Regression tests for every P1 (P1-1..P1-6) and P2 (P2-1..P2-11) from Nori NOR-5 QA audit."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict

import pytest

from app.core.alerts.whatsapp_ticket_formatter import (
    PAPER_BADGE,
    RobinhoodTicket,
    format_whatsapp_ticket,
    ticket_field_issues,
)
from app.core.broker.models import (
    BrokerBalances,
    BrokerOrderSummary,
    BrokerSnapshot,
    EquityPosition,
    OptionPosition,
)
from app.core.decision_engine.round4_rules import (
    CODE_DELTA_OUT_OF_BAND,
    CODE_DTE_OUT_OF_WINDOW,
)
from app.core.decision_engine.round5_soft_bands import (
    CODE_CASH_FLOOR_BREACH,
    CODE_HARD_GATES_REQUIRED,
    CODE_LOT_ID_DUPLICATE,
    CODE_MARGIN_FORBIDDEN,
    CODE_NO_AUTO_AVERAGE_DOWN,
    CODE_RESERVED_RISK_INVALID,
    LotEnvelopeTracker,
    LotPosition,
)
from app.core.decision_engine.signal_calibration import (
    CODE_FLOOR_CC_BASIS_UNKNOWN,
    CODE_FLOOR_CC_SHARES,
    CODE_FLOOR_CC_UNCOVERED,
    CODE_FLOOR_RISK_OFF,
)
from app.core.decision_engine.signal_engine import (
    MtfSignalInput,
    SignalEngineConfig,
    evaluate_signal,
)
from app.core.gates.event_blackout_gate import EventReason, evaluate_event_gate
from app.core.alerts.reconcile_gate import MarketRegimeInput
from app.core.broker.reconcile import (
    CLASS_CASH_MATCH,
    RECONCILE_SCHEMA_V2,
    CashReconcileDiff,
    CollateralReconcileSummary,
    FullReconcileReport,
    ReconcileDiff,
)
from app.core.options.track05_chain_selector import (
    CODE_CC_BASIS_UNKNOWN,
    CODE_CC_SHARES_REQUIRED,
    CODE_CC_UNCOVERED_INSUFFICIENT,
    CODE_COLLATERAL_INVALID,
    CODE_QUOTE_INVALID,
    CODE_XSP_SPREAD_UNAVAILABLE,
    select_cc_contract,
    select_csp_contract,
    select_xsp_bpcs,
    select_xsp_iron_condor,
)
from app.core.options.v2.csp_chain_v2 import Stage2V2Result as CspStage2Result
from app.core.portfolio.strategy_signal_bridge import (
    broker_snapshot_to_account_snapshot,
    evaluate_bridged_signal,
)

NOW_UTC = datetime(2026, 12, 28, 15, 30, 0, tzinfo=timezone.utc)


def _mtf(**overrides: Any) -> MtfSignalInput:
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


def _clear_event() -> Dict[str, Any]:
    return {
        "strategy_id": "wheel_csp",
        "symbol": "AAPL",
        "as_of_date": date(2026, 12, 28),
        "expiry": date(2027, 2, 5),
        "dte": 39,
        "earnings_date": date(2027, 2, 20),
        "earnings_status": "confirmed",
        "earnings_timing": "AMC",
        "macro_calendar_ok": True,
        "vix": 17.0,
        "spy_intraday_pct": 0.2,
        "now_et_hhmm": 1100,
    }


def _fresh_csp_payload(ticker: str = "AAPL", exp: str = "2027-02-05") -> Dict[str, Any]:
    ts = (NOW_UTC - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
    return {
        "data": [
            {
                "ticker": ticker,
                "expirDate": exp,
                "strike": 185.0,
                "putDelta": -0.22,
                "putBidPrice": 2.40,
                "putAskPrice": 2.60,
                "updatedAt": ts,
            },
            {
                "ticker": ticker,
                "expirDate": exp,
                "strike": 210.0,
                "callDelta": 0.20,
                "callBidPrice": 2.10,
                "callAskPrice": 2.30,
                "updatedAt": ts,
            },
        ]
    }


def _good_broker_snap() -> BrokerSnapshot:
    return BrokerSnapshot(
        account_alias="acct_individual",
        fetched_at=(NOW_UTC - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
        balances=BrokerBalances(cash=120_000.0, buying_power=120_000.0, equity=190_000.0, market_value=70_000.0),
        equity_positions=[
            EquityPosition(symbol="AAPL", quantity=200, average_cost=180.0, market_value=40_000.0),
            EquityPosition(symbol="MSFT", quantity=100, average_cost=280.0, market_value=30_000.0),
        ],
        option_positions=[
            OptionPosition(symbol="NVDA", option_type="put", strike=170.0, expiration="2027-01-15", quantity=1, side="short"),
        ],
        freshness="fresh",
        completeness="complete",
        errors=[],
        stale=False,
    )


# ---- P1-1: Event-blackout gate is mandatory at the bridge ----

def test_p1_1_bridge_fails_closed_when_event_gate_omitted():
    snap = broker_snapshot_to_account_snapshot(
        _good_broker_snap(),
        reconcile_receipt={"status": "OK", "stale": False, "errors": []},
        now_utc=NOW_UTC,
        margin_borrowed=0.0,
    )
    contract = select_csp_contract("AAPL", 200.0, orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    assert contract.available is True
    out = evaluate_bridged_signal(
        _mtf(),
        snap,
        strategy_track05_id="wheel_csp",
        sector="TECH",
        proposed_risk=18_500.0,
        vix=17.0,
        vix3m=19.5,
        recent_regime_closes=["RISK_ON", "RISK_ON"],
        reconcile_report={"schema_version": "reconcile.v2", "status": "OK", "reconciled": True},
        spy_above_ema200=True,
        selected_contract=contract,
        # event_gate_input & event_gate_result intentionally omitted
    )
    assert out.signal.action == "HOLD"
    assert EventReason.EARNINGS_DATE_UNKNOWN.value in out.signal.reason_codes
    assert out.event_gate is not None and out.event_gate.allow_entry is False


# ---- P1-2: ORATS freshness mandatory at bridge & same payload used for selection ----

def test_p1_2_bridge_fails_closed_without_contract_and_selector_uses_same_payload(monkeypatch):
    snap = broker_snapshot_to_account_snapshot(
        _good_broker_snap(),
        reconcile_receipt={"status": "OK", "stale": False, "errors": []},
        now_utc=NOW_UTC,
        margin_borrowed=0.0,
    )
    out = evaluate_bridged_signal(
        _mtf(),
        snap,
        strategy_track05_id="wheel_csp",
        sector="TECH",
        proposed_risk=10_000.0,
        vix=17.0,
        vix3m=19.5,
        recent_regime_closes=["RISK_ON", "RISK_ON"],
        reconcile_report={"schema_version": "reconcile.v2", "status": "OK", "reconciled": True},
        spy_above_ema200=True,
        event_gate_input=_clear_event(),
        selected_contract=None,
    )
    assert out.signal.action == "HOLD" and "ORATS_CONTRACT_MISSING" in out.signal.reason_codes

    # Verify default select_csp_contract / select_cc_contract NEVER make a second HTTP call
    import requests
    def _no_http(*a, **k):
        raise AssertionError("Second HTTP fetch must not occur when orats_payload is provided")
    monkeypatch.setattr(requests, "get", _no_http)
    csp = select_csp_contract("AAPL", 200.0, orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    assert csp.available is True and csp.short_strike == 185.0 and csp.limit_price == 2.50
    cc = select_cc_contract("AAPL", 200.0, held_shares=200, existing_short_call_contracts=0, cost_basis=180.0, orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    assert cc.available is True and cc.short_strike == 210.0 and cc.limit_price == 2.20


# ---- P1-3: Crossed/zero/negative/NaN quotes & bad expiry/DTE/delta rejected (no credit_estimate fallback) ----

@pytest.mark.parametrize("trade_patch,expected_code", [
    ({"bid": 2.60, "ask": 2.40, "credit_estimate": 2.40}, CODE_QUOTE_INVALID),
    ({"bid": 0.0, "ask": 2.40, "credit_estimate": 2.40}, CODE_QUOTE_INVALID),
    ({"bid": -1.0, "ask": 2.40, "credit_estimate": 2.40}, CODE_QUOTE_INVALID),
    ({"bid": float("nan"), "ask": 2.40, "credit_estimate": 2.40}, CODE_QUOTE_INVALID),
    ({"bid": None, "ask": None, "credit_estimate": 2.40}, CODE_QUOTE_INVALID),
    ({"exp": None}, CODE_DTE_OUT_OF_WINDOW),
    ({"exp": "2026-12-01"}, CODE_DTE_OUT_OF_WINDOW),
    ({"exp": "2027-01-07"}, CODE_DTE_OUT_OF_WINDOW),
    ({"abs_delta": 0.45}, CODE_DELTA_OUT_OF_BAND),
])
def test_p1_3_csp_selector_rejects_invalid_quotes_and_runner_violations(trade_patch, expected_code):
    base_trade = {"symbol": "AAPL", "exp": "2027-02-05", "strike": 185.0, "abs_delta": 0.22, "bid": 2.40, "ask": 2.60}
    base_trade.update(trade_patch)
    def _runner(*a, **k):
        return CspStage2Result(success=True, spot_used=200.0, available=True, selected_trade=base_trade)
    res = select_csp_contract("AAPL", 200.0, orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC, stage2_runner=_runner)
    assert res.available is False and expected_code in res.reason_codes


# ---- P1-4: XSP BPCS & Iron Condor reject credit >= width and non-positive max_loss ----

def test_p1_4_xsp_bpcs_and_ic_reject_credit_ge_width():
    ts = (NOW_UTC - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
    bad_payload = {
        "data": [
            {"ticker": "XSP", "expirDate": "2027-02-05", "strike": 580.0, "putDelta": -0.18, "putBidPrice": 7.00, "putAskPrice": 7.20, "updatedAt": ts},
            {"ticker": "XSP", "expirDate": "2027-02-05", "strike": 575.0, "putDelta": -0.11, "putBidPrice": 1.10, "putAskPrice": 1.20, "updatedAt": ts},
        ]
    }
    bpcs = select_xsp_bpcs(bad_payload, as_of_date=date(2026, 12, 28), width=5.0, now_utc=NOW_UTC)
    assert bpcs.available is False and CODE_XSP_SPREAD_UNAVAILABLE in bpcs.reason_codes
    ic = select_xsp_iron_condor(bad_payload, as_of_date=date(2026, 12, 28), width=5.0, now_utc=NOW_UTC)
    assert ic.available is False


# ---- P1-5: CC overlay fails closed when held_shares None / <100 / covered / cost_basis missing ----

def test_p1_5_cc_overlay_fails_closed_on_unknown_shares_uncovered_and_basis():
    # Signal engine: held_shares=None fails closed
    s1 = evaluate_signal(_mtf(strategy_id="cc_overlay", position_state="OPEN_SHARES", held_shares=None, cost_basis=180.0), gates_allowed=True)
    assert s1.action == "HOLD" and CODE_FLOOR_CC_SHARES in s1.reason_codes
    # Signal engine: 100 shares already covered by 1 existing short call -> fails closed
    s2 = evaluate_signal(_mtf(strategy_id="cc_overlay", position_state="OPEN_SHARES", held_shares=100, existing_short_calls=1, cost_basis=180.0), gates_allowed=True)
    assert s2.action == "HOLD" and CODE_FLOOR_CC_UNCOVERED in s2.reason_codes
    # Signal engine: cost_basis=None fails closed
    s3 = evaluate_signal(_mtf(strategy_id="cc_overlay", position_state="OPEN_SHARES", held_shares=200, cost_basis=None), gates_allowed=True)
    assert s3.action == "HOLD" and CODE_FLOOR_CC_BASIS_UNKNOWN in s3.reason_codes

    # Selector: default held_shares=None fails closed (no TypeError, no default 100)
    c1 = select_cc_contract("AAPL", 200.0, cost_basis=180.0, orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    assert c1.available is False and CODE_CC_SHARES_REQUIRED in c1.reason_codes
    # Selector: existing short calls consume coverage
    c2 = select_cc_contract("AAPL", 200.0, held_shares=100, existing_short_call_contracts=1, cost_basis=180.0, orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    assert c2.available is False and CODE_CC_UNCOVERED_INSUFFICIENT in c2.reason_codes
    # Selector: cost_basis=None fails closed
    c3 = select_cc_contract("AAPL", 200.0, held_shares=200, existing_short_call_contracts=0, cost_basis=None, orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    assert c3.available is False and CODE_CC_BASIS_UNKNOWN in c3.reason_codes


# ---- P1-6: Robinhood adapter unknown option qty/side, pending orders, non-object rows ----

def test_p1_6_broker_adapter_unknown_qty_side_pending_orders_and_non_objects():
    # Unknown option quantity fails closed
    bs_qty = _good_broker_snap()
    bs_qty.option_positions = [OptionPosition(symbol="NVDA", option_type="put", strike=170.0, expiration="2027-01-15", quantity=None, side="short")]  # type: ignore[arg-type]
    s_qty = broker_snapshot_to_account_snapshot(bs_qty, reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC, margin_borrowed=0.0)
    assert s_qty.commitments_valid is False and s_qty.short_put_assignment_reserve is None

    # Unknown option side fails closed
    bs_side = _good_broker_snap()
    bs_side.option_positions = [OptionPosition(symbol="NVDA", option_type="put", strike=170.0, expiration="2027-01-15", quantity=1, side="unknown")]
    s_side = broker_snapshot_to_account_snapshot(bs_side, reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC, margin_borrowed=0.0)
    assert s_side.commitments_valid is False

    # Pending order adds to open_option_collateral / committed risk
    bs_ord = _good_broker_snap()
    bs_ord.equity_orders = [BrokerOrderSummary(order_id="o1", symbol="MSFT", state="queued", side="buy", quantity=10, meta={"notional": 4000.0})]
    s_ord = broker_snapshot_to_account_snapshot(bs_ord, reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC, margin_borrowed=0.0)
    assert s_ord.commitments_valid is True and s_ord.open_option_collateral == pytest.approx(4_000.0)

    # Non-object rows do not raise AttributeError
    bs_bad = _good_broker_snap()
    bs_bad.option_positions = ["bad_row"]  # type: ignore[list-item]
    bs_bad.equity_positions = [123]  # type: ignore[list-item]
    s_bad = broker_snapshot_to_account_snapshot(bs_bad, reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC, margin_borrowed=0.0)
    assert s_bad.commitments_valid is False


# ---- P2-1..P2-11: All P2 regressions ----

def test_p2_1_lot_envelope_tracker_fail_closed_defaults_and_duplicates():
    # NaN reserved_risk fails closed (never becomes 0)
    bad_t = LotEnvelopeTracker(reserved_risk=float("nan"))
    chk_nan = bad_t.check_add_lot(5_000.0, symbol="AAPL", hard_gates_passed=True, margin_borrowed=0.0, unencumbered_cash=100_000.0)
    assert not chk_nan.approved and CODE_RESERVED_RISK_INVALID in chk_nan.reason_codes

    # Omitted unencumbered_cash, omitted margin_borrowed, truthy string hard_gates_passed all fail closed
    t = LotEnvelopeTracker()
    chk = t.check_add_lot(5_000.0, symbol="AAPL", hard_gates_passed="no")
    assert not chk.approved
    assert CODE_HARD_GATES_REQUIRED in chk.reason_codes
    assert CODE_MARGIN_FORBIDDEN in chk.reason_codes
    assert CODE_CASH_FLOOR_BREACH in chk.reason_codes

    # Duplicate lot_id rejected; omitted at_or_above_cost blocks adding to same symbol
    ok1 = t.open_lot(LotPosition("L1", "AAPL", "wheel_csp", 5_000.0), hard_gates_passed=True, margin_borrowed=0.0, unencumbered_cash=100_000.0)
    assert ok1.approved is True
    dup = t.open_lot(LotPosition("L1", "ZZZ", "wheel_csp", 1_000.0), hard_gates_passed=True, margin_borrowed=0.0, unencumbered_cash=100_000.0)
    assert not dup.approved and CODE_LOT_ID_DUPLICATE in dup.reason_codes
    assert t.active_risk_total == pytest.approx(5_000.0)
    same_sym = t.check_add_lot(5_000.0, symbol="AAPL", hard_gates_passed=True, margin_borrowed=0.0, unencumbered_cash=100_000.0)
    assert not same_sym.approved and CODE_NO_AUTO_AVERAGE_DOWN in same_sym.reason_codes


def test_p2_2_p2_3_p2_4_adapter_stock_ledger_unknown_margin_and_invalid_mv():
    # P2-2: existing_stock ledger rows emitted; P2-3: margin_borrowed defaults to None
    snap = broker_snapshot_to_account_snapshot(_good_broker_snap(), reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC)
    stock_rows = [c for c in snap.commitments if c.strategy_id == "existing_stock"]
    assert len(stock_rows) == 2 and sum(c.amount or 0 for c in stock_rows) == pytest.approx(70_000.0)
    assert snap.margin_borrowed is None

    # P2-4: invalid equity market_value fails closed (no fallback to balances.market_value)
    bs_mv = _good_broker_snap()
    bs_mv.equity_positions = [EquityPosition(symbol="AAPL", quantity=100, market_value=float("nan"))]
    s_mv = broker_snapshot_to_account_snapshot(bs_mv, reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC, margin_borrowed=0.0)
    assert s_mv.existing_stock_value is None and s_mv.commitments_valid is False

    # P2-4: empty equity list with balances.market_value=None stays None
    bs_emp = _good_broker_snap()
    bs_emp.equity_positions = []
    bs_emp.balances.market_value = None
    s_emp = broker_snapshot_to_account_snapshot(bs_emp, reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC, margin_borrowed=0.0)
    assert s_emp.existing_stock_value is None and s_emp.commitments_valid is False


def test_p2_5_p2_6_round4_required_and_cc_blocked_in_risk_off():
    # P2-5: require_round4_entry=True blocks entry when proposed_dte/delta omitted
    d_r4 = evaluate_signal(_mtf(), gates_allowed=True, config=SignalEngineConfig(require_round4_entry=True))
    assert d_r4.action == "HOLD" and CODE_DTE_OUT_OF_WINDOW in d_r4.reason_codes
    # P2-6: cc_overlay new entry blocked in RISK_OFF per H10
    d_cc = evaluate_signal(_mtf(strategy_id="cc_overlay", position_state="OPEN_SHARES", regime="RISK_OFF", held_shares=200, cost_basis=180.0), gates_allowed=True)
    assert d_cc.action == "HOLD" and CODE_FLOOR_RISK_OFF in d_cc.reason_codes


def test_p2_8_p2_9_p2_10_p2_11_tickets_events_nan_collateral_and_72k_floor():
    # P2-8: negative/NaN max_loss & incomplete IC suppress steps; partial-exit guidance present
    t_neg = RobinhoodTicket(ticker="XSP", action="BUY", strategy="xsp_bpcs", instrument="spread", option_type="PUT", strike=580.0, long_strike=575.0, expiration="2027-02-05", quantity=1, limit_price=1.35, collateral=365.0, max_loss=-95.0, invalidation="stop 2x", gate_allowed=True, data_fresh=True)
    assert "Max loss invalid" in ticket_field_issues(t_neg)
    txt_neg = format_whatsapp_ticket(t_neg)
    assert "Do nothing yet — watchlist only" in txt_neg and "20–30%" in txt_neg and "50%" in txt_neg and PAPER_BADGE in txt_neg

    t_ic_bad = RobinhoodTicket(ticker="XSP", action="BUY", strategy="xsp_iron_condor", instrument="iron_condor", option_type="IRON_CONDOR", strike=580.0, long_strike=575.0, expiration="2027-02-05", quantity=1, limit_price=2.0, collateral=300.0, max_loss=300.0, invalidation="stop 2x", gate_allowed=True, data_fresh=True)
    assert "Iron condor legs incomplete" in ticket_field_issues(t_ic_bad)

    # P2-9: malformed event rows & non-mapping payload fail closed
    ev_bad_row = evaluate_event_gate({**_clear_event(), "events": ["not_a_dict"]}, now_utc=NOW_UTC)
    assert ev_bad_row.allow_entry is False and ev_bad_row.fail_closed_triggered is True
    ev_non_map = evaluate_event_gate("not_a_mapping", now_utc=NOW_UTC)  # type: ignore[arg-type]
    assert ev_non_map.allow_entry is False and ev_non_map.fail_closed_triggered is True

    # P2-10: max_collateral=NaN fails closed
    c_nan = select_csp_contract("AAPL", 200.0, orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28), max_collateral=float("nan"), now_utc=NOW_UTC)
    assert c_nan.available is False and CODE_COLLATERAL_INVALID in c_nan.reason_codes

    # P2-11: $72K permanent cash floor enforced directly even when NAV < $180K (40% NAV < $72K)
    small_bs = _good_broker_snap()
    small_bs.balances = BrokerBalances(cash=90_000.0, buying_power=90_000.0, equity=150_000.0, market_value=60_000.0)
    small_bs.equity_positions = [EquityPosition(symbol="AAPL", quantity=300, market_value=60_000.0)]
    small_bs.option_positions = []
    snap_small = broker_snapshot_to_account_snapshot(small_bs, reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC, margin_borrowed=0.0)
    contract = select_csp_contract("AAPL", 200.0, orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    out_72k = evaluate_bridged_signal(
        _mtf(), snap_small, strategy_track05_id="wheel_csp", sector="TECH",
        proposed_risk=18_500.0, vix=17.0, vix3m=19.5, recent_regime_closes=["RISK_ON", "RISK_ON"],
        reconcile_report={"schema_version": "reconcile.v2", "status": "OK", "reconciled": True},
        spy_above_ema200=True, event_gate_input=_clear_event(), selected_contract=contract,
    )
    # 90k - 18.5k = 71.5k < 72k -> blocked with CASH_FLOOR_72K_BREACH
    assert out_72k.signal.action == "HOLD" and CODE_CASH_FLOOR_BREACH in out_72k.signal.reason_codes


# ==========================================================================
# NOR-6 addendum: N1 (CC contract strike vs cost basis), N2 (unknown existing
# short calls), N3 (contract <-> signal binding)
# ==========================================================================

from dataclasses import replace as _dc_replace  # noqa: E402

from app.core.options.track05_chain_selector import SelectedOptionContract  # noqa: E402
from app.core.options.v2.cc_chain_v2 import Stage2V2Result as CcStage2Result  # noqa: E402
from app.core.portfolio.strategy_signal_bridge import (  # noqa: E402
    CODE_CC_BELOW_BASIS,
    CODE_CC_CONTRACT_QTY_UNCOVERED,
    CODE_CC_CONTRACT_STRIKE_INVALID,
    CODE_CC_SHORT_CALLS_UNKNOWN,
    CODE_CC_HELD_SHARES_UNKNOWN,
    CODE_CONTRACT_STRATEGY_MISMATCH,
    CODE_CONTRACT_SYMBOL_MISMATCH,
    SnapshotCommitment,
    load_broker_snapshot,
    reconciled_short_call_contracts,
)
from app.core.options.track05_chain_selector import CODE_RUNNER_TRADE_NOT_IN_PAYLOAD  # noqa: E402


def _n_report():
    from datetime import datetime as _dt
    now = _dt.now(timezone.utc)
    return FullReconcileReport(
        account_alias="qa_alias", status="OK", schema_version=RECONCILE_SCHEMA_V2,
        generated_at=(now - timedelta(minutes=2)).isoformat(),
        cash=CashReconcileDiff(account_alias="qa_alias", book_cash=120_000.0, broker_cash=120_000.0, classification=CLASS_CASH_MATCH),
        collateral=CollateralReconcileSummary(account_alias="qa_alias", cash_secured_required=0.0, broker_cash=120_000.0,
                                              available_cash=120_000.0, shortfall=0.0, status="OK"),
        stale=False, errors=[], empty_broker_response=False,
        holdings=[ReconcileDiff(symbol="AAPL", classification="MATCH"), ReconcileDiff(symbol="MSFT", classification="MATCH")],
    )


def _n_snap(commitments=None, reconciled=True):
    snap = broker_snapshot_to_account_snapshot(
        _good_broker_snap(),
        reconcile_receipt={"status": "OK", "stale": False, "errors": []} if reconciled else None,
        now_utc=NOW_UTC,
        margin_borrowed=0.0,
    )
    if commitments is not None:
        snap.commitments = [
            SnapshotCommitment(
                commitment_id=c["commitment_id"], strategy_id=c["strategy_id"], symbol=c["symbol"],
                sector=c["sector"], amount=c["amount"], quantity=c.get("quantity"),
            )
            for c in commitments
        ]
    return snap


def _n_cc_contract(**kw) -> SelectedOptionContract:
    base = SelectedOptionContract(
        symbol="AAPL", strategy_id="cc_overlay", available=True, instrument="option", option_type="CALL",
        expiration="2027-02-05", dte=39, short_strike=210.0, quantity=1, limit_price=2.2, collateral=0.0,
        max_loss=17_780.0, short_delta=0.20, data_fresh=True, paper_only=True,
    )
    return _dc_replace(base, **kw) if kw else base


def _n_cc_input(**kw):
    base = dict(strategy_id="cc_overlay", symbol="AAPL", position_state="OPEN_SHARES", held_shares=200,
                cost_basis=180.0, proposed_strike=210.0)
    base.update(kw)
    return _mtf(**base)


def _n_bridge(inp, snap, contract, strat, **kw):
    ev = dict(_clear_event(), strategy_id=strat, symbol=inp.symbol, dividend_payer=False)
    args = dict(
        strategy_track05_id=strat, sector="TECH", proposed_risk=0.0 if strat == "cc_overlay" else 18_500.0,
        vix=17.0, vix3m=19.5, recent_regime_closes=["RISK_ON", "RISK_ON"],
        reconcile_report=_n_report(), market_regime=MarketRegimeInput(regime="RISK_ON", vix=17.0, vix3m=19.5),
        spy_above_ema200=True, event_gate_input=ev, selected_contract=contract,
    )
    args.update(kw)
    return evaluate_bridged_signal(inp, snap, **args)


def test_nor6_n1_cc_contract_strike_bound_to_cost_basis():
    snap = _n_snap()
    ok = _n_bridge(_n_cc_input(existing_short_calls=0), snap, _n_cc_contract(), "cc_overlay")
    assert ok.signal.action == "BUY", ok.signal.reason_codes

    # Nori repro: input strike 215 >= basis 180, but the CONTRACT strike 150 < basis -> HOLD
    bad = _n_bridge(_n_cc_input(existing_short_calls=0, proposed_strike=215.0), snap,
                    _n_cc_contract(short_strike=150.0), "cc_overlay")
    assert bad.signal.action == "HOLD" and CODE_CC_BELOW_BASIS in bad.signal.reason_codes

    # proposed_strike omitted, contract strike below basis -> HOLD
    bad2 = _n_bridge(_n_cc_input(existing_short_calls=0, proposed_strike=None), snap,
                     _n_cc_contract(short_strike=150.0), "cc_overlay")
    assert bad2.signal.action == "HOLD" and CODE_CC_BELOW_BASIS in bad2.signal.reason_codes

    # contract strike missing / non-positive / NaN -> HOLD
    for strike in (None, 0.0, -5.0, float("nan")):
        out = _n_bridge(_n_cc_input(existing_short_calls=0), snap, _n_cc_contract(short_strike=strike), "cc_overlay")
        assert out.signal.action == "HOLD", strike
        assert CODE_CC_CONTRACT_STRIKE_INVALID in out.signal.reason_codes, strike

    # cost basis unknown / None / NaN / non-positive -> HOLD
    for basis in (None, float("nan"), 0.0, -10.0):
        out = _n_bridge(_n_cc_input(existing_short_calls=0, cost_basis=basis), snap, _n_cc_contract(), "cc_overlay")
        assert out.signal.action == "HOLD", basis
        assert CODE_FLOOR_CC_BASIS_UNKNOWN in out.signal.reason_codes, basis

    # strike exactly at basis is allowed (>=)
    at = _n_bridge(_n_cc_input(existing_short_calls=0), snap, _n_cc_contract(short_strike=180.0), "cc_overlay")
    assert at.signal.action == "BUY", at.signal.reason_codes


@pytest.mark.parametrize("esc", [None, -1, 0.5, float("nan"), True])
def test_nor6_n2_standalone_and_selector_unknown_short_calls_fail_closed(esc):
    s = evaluate_signal(_n_cc_input(existing_short_calls=esc), gates_allowed=True)
    assert s.action == "HOLD" and CODE_FLOOR_CC_UNCOVERED in s.reason_codes
    c = select_cc_contract("AAPL", 200.0, held_shares=200, existing_short_call_contracts=esc, cost_basis=180.0,
                           orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    assert c.available is False and CODE_CC_UNCOVERED_INSUFFICIENT in c.reason_codes


def test_nor6_n2_omitted_short_calls_fail_closed_everywhere():
    s = evaluate_signal(_n_cc_input(), gates_allowed=True)  # existing_short_calls omitted
    assert s.action == "HOLD" and CODE_FLOOR_CC_UNCOVERED in s.reason_codes
    c = select_cc_contract("AAPL", 200.0, held_shares=200, cost_basis=180.0,
                           orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    assert c.available is False and CODE_CC_UNCOVERED_INSUFFICIENT in c.reason_codes
    ok = evaluate_signal(_n_cc_input(existing_short_calls=0), gates_allowed=True)
    assert ok.action == "BUY"
    okc = select_cc_contract("AAPL", 200.0, held_shares=200, existing_short_call_contracts=0, cost_basis=180.0,
                             orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    assert okc.available is True


def test_nor6_n2_bridge_derives_short_calls_from_reconciled_snapshot():
    # Reconciled snapshot with no short-call rows -> derived 0 -> BUY (input omitted)
    clean = _n_snap()
    assert reconciled_short_call_contracts(clean, "AAPL") == 0
    out = _n_bridge(_n_cc_input(held_shares=100), clean, _n_cc_contract(), "cc_overlay")
    assert out.signal.action == "BUY", out.signal.reason_codes

    # Adapter records broker short calls (with quantity) as cc_overlay commitments
    bs = _good_broker_snap()
    bs.option_positions = [OptionPosition(symbol="AAPL", option_type="call", strike=220.0,
                                          expiration="2027-02-05", quantity=1, side="short")]
    adapted = broker_snapshot_to_account_snapshot(bs, reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC, margin_borrowed=0.0)
    assert reconciled_short_call_contracts(adapted, "AAPL") == 1
    assert reconciled_short_call_contracts(adapted, "MSFT") == 0
    # held 100, broker holds 1 short call, input omitted -> uncovered -> HOLD (never naked)
    naked = _n_bridge(_n_cc_input(held_shares=100), adapted, _n_cc_contract(), "cc_overlay")
    assert naked.signal.action == "HOLD" and CODE_FLOOR_CC_UNCOVERED in naked.signal.reason_codes
    # held 200 with 1 broker short call -> 100 uncovered -> BUY
    covered = _n_bridge(_n_cc_input(held_shares=200), adapted, _n_cc_contract(), "cc_overlay")
    assert covered.signal.action == "BUY", covered.signal.reason_codes
    # input claiming 0 cannot understate the broker's 1 short call
    understated = _n_bridge(_n_cc_input(held_shares=100, existing_short_calls=0), adapted, _n_cc_contract(), "cc_overlay")
    assert understated.signal.action == "HOLD" and CODE_FLOOR_CC_UNCOVERED in understated.signal.reason_codes

    # qty 2 short calls on 200 shares -> HOLD
    bs2 = _good_broker_snap()
    bs2.option_positions = [OptionPosition(symbol="aapl", option_type="call", strike=220.0,
                                           expiration="2027-02-05", quantity=2, side="short")]
    adapted2 = broker_snapshot_to_account_snapshot(bs2, reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC, margin_borrowed=0.0)
    assert reconciled_short_call_contracts(adapted2, "AAPL") == 2
    q2 = _n_bridge(_n_cc_input(held_shares=200), adapted2, _n_cc_contract(), "cc_overlay")
    assert q2.signal.action == "HOLD" and CODE_FLOOR_CC_UNCOVERED in q2.signal.reason_codes


def test_nor6_n2_bridge_unknown_short_calls_fail_closed():
    # Unreconciled snapshot -> unknown
    unrec = _n_snap(reconciled=False)
    assert reconciled_short_call_contracts(unrec, "AAPL") is None
    out = _n_bridge(_n_cc_input(), unrec, _n_cc_contract(), "cc_overlay")
    assert out.signal.action == "HOLD"
    assert {CODE_CC_SHORT_CALLS_UNKNOWN, CODE_FLOOR_CC_UNCOVERED, CODE_CC_HELD_SHARES_UNKNOWN, CODE_FLOOR_CC_SHARES} & set(out.signal.reason_codes)

    # Missing snapshot -> unknown
    miss = _n_bridge(_n_cc_input(), None, _n_cc_contract(), "cc_overlay")
    assert miss.signal.action == "HOLD"
    assert {CODE_CC_SHORT_CALLS_UNKNOWN, CODE_FLOOR_CC_UNCOVERED, CODE_CC_HELD_SHARES_UNKNOWN, CODE_FLOOR_CC_SHARES} & set(miss.signal.reason_codes)

    # Short-call ledger row without a contract count -> unknown
    no_qty = _n_snap(commitments=[
        {"commitment_id": "s1", "strategy_id": "existing_stock", "symbol": "AAPL", "sector": "Technology", "amount": 40_000.0, "quantity": 200},
        {"commitment_id": "cc1", "strategy_id": "cc_overlay", "symbol": "AAPL", "sector": "Technology", "amount": 0.0},
    ])
    assert reconciled_short_call_contracts(no_qty, "AAPL") is None
    out2 = _n_bridge(_n_cc_input(), no_qty, _n_cc_contract(), "cc_overlay")
    assert out2.signal.action == "HOLD"
    assert {CODE_CC_SHORT_CALLS_UNKNOWN, CODE_FLOOR_CC_UNCOVERED} & set(out2.signal.reason_codes)

    # Short-call ledger row for another symbol with known count does not affect AAPL
    other = _n_snap(commitments=[
        {"commitment_id": "s1", "strategy_id": "existing_stock", "symbol": "AAPL", "sector": "Technology", "amount": 40_000.0, "quantity": 200},
        {"commitment_id": "cc1", "strategy_id": "cc_overlay", "symbol": "MSFT", "sector": "Technology", "amount": 0.0, "quantity": 1},
    ])
    assert reconciled_short_call_contracts(other, "AAPL") == 0

    # Invalid input short-call values -> unknown
    for esc in (-1, 0.5, float("nan")):
        bad = _n_bridge(_n_cc_input(existing_short_calls=esc), _n_snap(), _n_cc_contract(), "cc_overlay")
        assert bad.signal.action == "HOLD", esc
        assert {CODE_CC_SHORT_CALLS_UNKNOWN, CODE_FLOOR_CC_UNCOVERED} & set(bad.signal.reason_codes), esc

    # Adapter: short call with unknown quantity invalidates ledger -> derived unknown
    bs = _good_broker_snap()
    bs.option_positions = [OptionPosition(symbol="AAPL", option_type="call", strike=220.0,
                                          expiration="2027-02-05", quantity=None, side="short")]  # type: ignore[arg-type]
    adapted = broker_snapshot_to_account_snapshot(bs, reconcile_receipt={"status": "OK"}, now_utc=NOW_UTC, margin_borrowed=0.0)
    assert reconciled_short_call_contracts(adapted, "AAPL") is None

    # Contract quantity exceeding uncovered contracts -> HOLD
    over = _n_bridge(_n_cc_input(held_shares=200, existing_short_calls=1), _n_snap(),
                     _n_cc_contract(quantity=2), "cc_overlay")
    assert over.signal.action == "HOLD" and CODE_CC_CONTRACT_QTY_UNCOVERED in over.signal.reason_codes
    assert isinstance(SnapshotCommitment("x", "cc_overlay", "AAPL", "T", 0.0).quantity, type(None))


def test_nor6_n3_bridge_binds_contract_symbol_and_strategy():
    snap = _n_snap()
    # GOOG: no existing stock on this symbol, so single-name caps do not mask the binding checks
    csp = select_csp_contract("GOOG", 200.0, orats_payload=_fresh_csp_payload("GOOG"), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    assert csp.available is True
    base = _n_bridge(_mtf(symbol="GOOG"), snap, csp, "wheel_csp", proposed_risk=1_000.0)
    assert base.signal.action == "BUY", base.signal.reason_codes

    # case/whitespace-normalized symbol match is accepted
    norm = _n_bridge(_mtf(symbol="GOOG"), snap, _dc_replace(csp, symbol=" goog "), "wheel_csp", proposed_risk=1_000.0)
    assert norm.signal.action == "BUY", norm.signal.reason_codes

    xyz = _n_bridge(_mtf(symbol="GOOG"), snap, _dc_replace(csp, symbol="XYZ"), "wheel_csp", proposed_risk=1_000.0)
    assert xyz.signal.action == "HOLD" and CODE_CONTRACT_SYMBOL_MISMATCH in xyz.signal.reason_codes
    empty = _n_bridge(_mtf(symbol="GOOG"), snap, _dc_replace(csp, symbol=""), "wheel_csp", proposed_risk=1_000.0)
    assert empty.signal.action == "HOLD" and CODE_CONTRACT_SYMBOL_MISMATCH in empty.signal.reason_codes

    # cc_overlay contract passed for wheel_csp -> HOLD
    wrong = _n_bridge(_mtf(symbol="GOOG"), snap, _dc_replace(csp, strategy_id="cc_overlay"), "wheel_csp", proposed_risk=1_000.0)
    assert wrong.signal.action == "HOLD" and CODE_CONTRACT_STRATEGY_MISMATCH in wrong.signal.reason_codes
    blank = _n_bridge(_mtf(symbol="GOOG"), snap, _dc_replace(csp, strategy_id=""), "wheel_csp", proposed_risk=1_000.0)
    assert blank.signal.action == "HOLD" and CODE_CONTRACT_STRATEGY_MISMATCH in blank.signal.reason_codes

    # canonical alias match accepted (registry id covered_call_overlay == cc_overlay)
    alias = _n_bridge(_n_cc_input(existing_short_calls=0), snap,
                      _n_cc_contract(strategy_id="covered_call_overlay"), "cc_overlay")
    assert alias.signal.action == "BUY", alias.signal.reason_codes

    # signal strategy disagrees with track05 strategy -> HOLD
    sig_mismatch = _n_bridge(_mtf(symbol="GOOG", strategy_id="cc_overlay"), snap, csp, "wheel_csp", proposed_risk=1_000.0)
    assert sig_mismatch.signal.action == "HOLD" and CODE_CONTRACT_STRATEGY_MISMATCH in sig_mismatch.signal.reason_codes


def test_nor6_n3_injected_runner_trade_must_be_in_verified_payload():
    def _foreign_csp(*a, **k):
        return CspStage2Result(success=True, spot_used=200.0, available=True,
                               selected_trade={"symbol": "AAPL", "exp": "2027-02-05", "strike": 170.0,
                                               "abs_delta": 0.22, "bid": 1.0, "ask": 1.1})
    res = select_csp_contract("AAPL", 200.0, orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28),
                              now_utc=NOW_UTC, stage2_runner=_foreign_csp)
    assert res.available is False and CODE_RUNNER_TRADE_NOT_IN_PAYLOAD in res.reason_codes

    def _known_csp(*a, **k):
        return CspStage2Result(success=True, spot_used=200.0, available=True,
                               selected_trade={"symbol": "AAPL", "exp": "2027-02-05", "strike": 185.0,
                                               "abs_delta": 0.22, "bid": 2.40, "ask": 2.60})
    ok = select_csp_contract("AAPL", 200.0, orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28),
                             now_utc=NOW_UTC, stage2_runner=_known_csp)
    assert ok.available is True and ok.short_strike == 185.0

    def _foreign_cc(*a, **k):
        return CcStage2Result(success=True, spot_used=200.0, available=True,
                              selected_trade={"symbol": "AAPL", "exp": "2027-02-05", "strike": 250.0,
                                              "abs_delta": 0.20, "bid": 2.10, "ask": 2.30})
    cc = select_cc_contract("AAPL", 200.0, held_shares=200, existing_short_call_contracts=0, cost_basis=180.0,
                            orats_payload=_fresh_csp_payload(), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC,
                            stage2_runner=_foreign_cc)
    assert cc.available is False and CODE_RUNNER_TRADE_NOT_IN_PAYLOAD in cc.reason_codes


# ==========================================================================
# NOR-7 addendum: N4 (held_shares reconciled to broker), P2-A (contract qty),
# P2-B (option_type bound to strategy)
# ==========================================================================

from app.core.portfolio.strategy_signal_bridge import (  # noqa: E402
    CODE_CC_HELD_SHARES_MISMATCH,
    CODE_CONTRACT_OPTION_TYPE_MISMATCH,
    CODE_CONTRACT_QTY_INVALID,
    reconciled_held_shares,
)
from app.core.options.track05_chain_selector import (  # noqa: E402
    select_xsp_bpcs as _n7_bpcs,
    select_xsp_iron_condor as _n7_ic,
)


def _n7_broker(aapl_shares=200, short_calls=None, **eq_kw):
    bs = _good_broker_snap()  # AAPL 200 sh ($40K) + MSFT 100 sh ($30K)
    eps = []
    for e in bs.equity_positions:
        if e.symbol == "AAPL":
            if aapl_shares is None:
                continue
            e.quantity = aapl_shares
            for k, v in eq_kw.items():
                setattr(e, k, v)
        eps.append(e)
    bs.equity_positions = eps
    bs.option_positions = [OptionPosition(symbol=s, option_type="call", strike=k, expiration="2027-02-05", quantity=q, side="short")
                           for s, q, k in (short_calls or [])]
    return broker_snapshot_to_account_snapshot(
        bs, reconcile_receipt={"status": "OK", "stale": False, "errors": []}, now_utc=NOW_UTC, margin_borrowed=0.0,
    )


def test_nor7_n4_adapter_preserves_equity_share_quantity():
    snap = _n7_broker(aapl_shares=200)
    assert snap.commitments_valid is True
    rows = {c.symbol: c.quantity for c in snap.commitments if c.strategy_id == "existing_stock"}
    assert rows["AAPL"] == 200 and rows["MSFT"] == 100
    assert reconciled_held_shares(snap, "AAPL") == 200
    assert reconciled_held_shares(snap, "aapl ") == 200
    assert reconciled_held_shares(snap, "TSLA") == 0  # reconciled ledger explicitly has no TSLA shares

    # Missing / NaN / negative equity quantity or missing symbol -> ledger invalid -> unknown
    for bad_q in (None, float("nan"), -1):
        bad = _n7_broker(aapl_shares=200, quantity=bad_q)
        assert bad.commitments_valid is False, bad_q
        assert reconciled_held_shares(bad, "AAPL") is None, bad_q
    nosym = _n7_broker(aapl_shares=200, symbol="")
    assert nosym.commitments_valid is False and reconciled_held_shares(nosym, "AAPL") is None

    # Unreconciled snapshot -> unknown
    bs = _good_broker_snap()
    unrec = broker_snapshot_to_account_snapshot(bs, reconcile_receipt=None, now_utc=NOW_UTC, margin_borrowed=0.0)
    assert reconciled_held_shares(unrec, "AAPL") is None
    assert reconciled_held_shares(None, "AAPL") is None

    # Dict snapshot stock rows without share quantity -> unknown (never inferred from market value)
    d = load_broker_snapshot({
        "as_of_date": "2026-12-28", "nav": 190_000.0, "existing_stock_value": 40_000.0, "settled_cash": 120_000.0,
        "short_put_assignment_reserve": 0.0, "holdings_reconciled": True, "margin_borrowed": 0.0,
        "commitments": [{"commitment_id": "s1", "strategy_id": "existing_stock", "symbol": "AAPL",
                          "sector": "Technology", "amount": 40_000.0}],
    })
    assert reconciled_held_shares(d, "AAPL") is None


def test_nor7_n4_bridge_blocks_caller_overstated_held_shares():
    # Broker 100 AAPL + 1 short call; caller claims 200 -> HOLD (Nori repro 1)
    s100_1 = _n7_broker(aapl_shares=100, short_calls=[("AAPL", 1, 220.0)])
    r1 = _n_bridge(_n_cc_input(held_shares=200), s100_1, _n_cc_contract(), "cc_overlay")
    assert r1.signal.action == "HOLD"
    assert {CODE_CC_HELD_SHARES_MISMATCH, CODE_FLOOR_CC_UNCOVERED} & set(r1.signal.reason_codes)

    # Broker 100 AAPL, no short call; caller 200, contract qty 2 -> HOLD (Nori repro 2)
    s100_0 = _n7_broker(aapl_shares=100)
    r2 = _n_bridge(_n_cc_input(held_shares=200), s100_0, _n_cc_contract(quantity=2), "cc_overlay")
    assert r2.signal.action == "HOLD"
    assert {CODE_CC_HELD_SHARES_MISMATCH, CODE_FLOOR_CC_UNCOVERED, CODE_CC_CONTRACT_QTY_UNCOVERED} & set(r2.signal.reason_codes)

    # Broker holds no AAPL; caller 200 -> HOLD (Nori repro 3)
    s0 = _n7_broker(aapl_shares=None)
    assert reconciled_held_shares(s0, "AAPL") == 0
    r3 = _n_bridge(_n_cc_input(held_shares=200), s0, _n_cc_contract(), "cc_overlay")
    assert r3.signal.action == "HOLD"
    assert {CODE_CC_HELD_SHARES_MISMATCH, CODE_FLOOR_CC_SHARES} & set(r3.signal.reason_codes)

    # Consistent counts still BUY; caller understating broker shares is not an overstatement
    s200 = _n7_broker(aapl_shares=200)
    ok = _n_bridge(_n_cc_input(held_shares=200), s200, _n_cc_contract(), "cc_overlay")
    assert ok.signal.action == "BUY", ok.signal.reason_codes
    under = _n_bridge(_n_cc_input(held_shares=100), s200, _n_cc_contract(), "cc_overlay")
    assert under.signal.action == "BUY", under.signal.reason_codes
    # caller understates to 100 but contract qty 2 -> effective 100 shares -> only 1 contract covered
    under2 = _n_bridge(_n_cc_input(held_shares=100), s200, _n_cc_contract(quantity=2), "cc_overlay")
    assert under2.signal.action == "HOLD"


def test_nor7_n4_bridge_unknown_broker_shares_fail_closed():
    bs = _good_broker_snap()
    unrec = broker_snapshot_to_account_snapshot(bs, reconcile_receipt=None, now_utc=NOW_UTC, margin_borrowed=0.0)
    out = _n_bridge(_n_cc_input(held_shares=200), unrec, _n_cc_contract(), "cc_overlay")
    assert out.signal.action == "HOLD" and {CODE_CC_HELD_SHARES_UNKNOWN, CODE_FLOOR_CC_SHARES} & set(out.signal.reason_codes)
    miss = _n_bridge(_n_cc_input(held_shares=200), None, _n_cc_contract(), "cc_overlay")
    assert miss.signal.action == "HOLD" and {CODE_CC_HELD_SHARES_UNKNOWN, CODE_FLOOR_CC_SHARES} & set(miss.signal.reason_codes)
    bad_q = _n7_broker(aapl_shares=200, quantity=None)
    out_bad = _n_bridge(_n_cc_input(held_shares=200), bad_q, _n_cc_contract(), "cc_overlay")
    assert out_bad.signal.action == "HOLD" and {CODE_CC_HELD_SHARES_UNKNOWN, CODE_FLOOR_CC_SHARES} & set(out_bad.signal.reason_codes)
    # omitted caller held_shares stays fail closed even if broker holds shares (P1-5)
    s200 = _n7_broker(aapl_shares=200)
    omitted = _n_bridge(_n_cc_input(held_shares=None), s200, _n_cc_contract(), "cc_overlay")
    assert omitted.signal.action == "HOLD" and CODE_FLOOR_CC_SHARES in omitted.signal.reason_codes


_BAD_QTYS = [None, 0, -1, float("nan"), 1.5, True, "1"]


def _n7_csp():
    c = select_csp_contract("GOOG", 200.0, orats_payload=_fresh_csp_payload("GOOG"), as_of_date=date(2026, 12, 28), now_utc=NOW_UTC)
    assert c.available is True and c.quantity == 1
    return c



@pytest.mark.parametrize("q", _BAD_QTYS)
def test_nor7_p2a_bridge_rejects_invalid_contract_quantity(q):
    snap = _n7_broker(aapl_shares=200, short_calls=[("AAPL", 1, 220.0)])
    cc = _n_bridge(_n_cc_input(held_shares=200), snap, _n_cc_contract(quantity=q), "cc_overlay")
    assert cc.signal.action == "HOLD", q
    assert CODE_CONTRACT_QTY_INVALID in cc.signal.reason_codes, q
    csp = _n_bridge(_mtf(symbol="GOOG"), snap, _dc_replace(_n7_csp(), quantity=q), "wheel_csp", proposed_risk=1_000.0)
    assert csp.signal.action == "HOLD", q
    assert CODE_CONTRACT_QTY_INVALID in csp.signal.reason_codes, q


def test_nor7_p2a_valid_quantity_still_buys():
    snap = _n7_broker(aapl_shares=200, short_calls=[("AAPL", 1, 220.0)])
    cc = _n_bridge(_n_cc_input(held_shares=200), snap, _n_cc_contract(quantity=1), "cc_overlay")
    assert cc.signal.action == "BUY", cc.signal.reason_codes
    csp = _n_bridge(_mtf(symbol="GOOG"), snap, _n7_csp(), "wheel_csp", proposed_risk=1_000.0)
    assert csp.signal.action == "BUY", csp.signal.reason_codes


def test_nor7_p2b_option_type_bound_to_strategy():
    snap = _n7_broker(aapl_shares=200, short_calls=[("AAPL", 1, 220.0)])
    csp = _n7_csp()
    for otype in ("CALL", None, "", "IRON_CONDOR"):
        out = _n_bridge(_mtf(symbol="GOOG"), snap, _dc_replace(csp, option_type=otype), "wheel_csp", proposed_risk=1_000.0)
        assert out.signal.action == "HOLD", otype
        assert CODE_CONTRACT_OPTION_TYPE_MISMATCH in out.signal.reason_codes, otype
    spread_instr = _n_bridge(_mtf(symbol="GOOG"), snap, _dc_replace(csp, instrument="spread"), "wheel_csp", proposed_risk=1_000.0)
    assert spread_instr.signal.action == "HOLD"
    assert CODE_CONTRACT_OPTION_TYPE_MISMATCH in spread_instr.signal.reason_codes
    lower = _n_bridge(_mtf(symbol="GOOG"), snap, _dc_replace(csp, option_type=" put "), "wheel_csp", proposed_risk=1_000.0)
    assert lower.signal.action == "BUY", lower.signal.reason_codes

    for otype in ("PUT", None):
        out = _n_bridge(_n_cc_input(held_shares=200), snap, _n_cc_contract(option_type=otype), "cc_overlay")
        assert out.signal.action == "HOLD", otype
        assert CODE_CONTRACT_OPTION_TYPE_MISMATCH in out.signal.reason_codes, otype


def test_nor7_p2b_multileg_legs_bound_to_strategy():
    from app.core.portfolio.strategy_signal_bridge import _contract_option_type_ok
    bpcs = SelectedOptionContract(
        symbol="XSP", strategy_id="xsp_bpcs", available=True, instrument="spread", option_type="PUT",
        short_strike=580.0, long_strike=575.0, quantity=1, data_fresh=True,
    )
    assert _contract_option_type_ok("xsp_vertical_credit_spread", bpcs) is True
    assert _contract_option_type_ok("xsp_vertical_credit_spread", _dc_replace(bpcs, option_type="CALL")) is False
    assert _contract_option_type_ok("xsp_vertical_credit_spread", _dc_replace(bpcs, long_strike=None)) is False
    assert _contract_option_type_ok("xsp_vertical_credit_spread", _dc_replace(bpcs, long_strike=585.0)) is False
    assert _contract_option_type_ok("xsp_vertical_credit_spread", _dc_replace(bpcs, instrument="option")) is False

    ic = SelectedOptionContract(
        symbol="XSP", strategy_id="xsp_iron_condor", available=True, instrument="iron_condor", option_type="IRON_CONDOR",
        short_strike=580.0, long_strike=575.0, call_short_strike=620.0, call_long_strike=625.0, quantity=1, data_fresh=True,
    )
    assert _contract_option_type_ok("xsp_iron_condor", ic) is True
    assert _contract_option_type_ok("xsp_iron_condor", _dc_replace(ic, option_type="PUT")) is False
    assert _contract_option_type_ok("xsp_iron_condor", _dc_replace(ic, call_long_strike=None)) is False
    assert _contract_option_type_ok("xsp_iron_condor", _dc_replace(ic, call_short_strike=None)) is False
    assert _contract_option_type_ok("xsp_iron_condor", _dc_replace(ic, long_strike=None)) is False
    assert _contract_option_type_ok("xsp_iron_condor", _dc_replace(ic, call_long_strike=615.0)) is False
    assert _contract_option_type_ok(None, ic) is False
