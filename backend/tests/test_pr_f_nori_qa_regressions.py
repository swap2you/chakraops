# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""Regression tests for Nori's NOR-3 QA findings on PR #27 (PR F).

Synthetic fixtures only; 100% offline; no personal balances, account numbers or secrets.
"""

from __future__ import annotations

import json
import socket
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.core.alerts import whatsapp_ticket_formatter as wf
from app.core.decision_engine.signal_engine import MtfSignalInput, evaluate_signal
from app.core.gates import risk_regime_gates as rg
from app.core.orats import orats_freshness as of
from app.core.portfolio import strategy_signal_bridge as br

ET = ZoneInfo("America/New_York")
LOT = {"commitment_id": "lot1", "strategy_id": "existing_stock", "symbol": "XYZ", "sector": "TECH", "amount": 20_000.0}
SHORT_PUT_30K = {"commitment_id": "sp1", "strategy_id": "wheel_csp", "symbol": "ABC", "sector": "TECH", "amount": 30_000.0}


_UNSET = object()


def _snapd(commitments=_UNSET, **over):
    base = {
        "as_of_date": "2026-12-28",
        "nav": 100_000.0,
        "existing_stock_value": 20_000.0,
        "settled_cash": 80_000.0,
        "short_put_assignment_reserve": 5_000.0,
        "holdings_reconciled": True,
        "margin_borrowed": 0.0,
        "commitments": [LOT] if commitments is _UNSET else commitments,
    }
    base.update(over)
    return base


def _flat(**over) -> MtfSignalInput:
    base = dict(
        symbol="XYZ",
        position_state="FLAT",
        bar_confirmed=True,
        data_age_seconds=600.0,
        regime="RISK_ON",
        close=100.0,
        ema_fast=98.0,
        ema_mid=95.0,
        ema_slow=90.0,
        ema_mid_prev=94.0,
        weekly_close=101.0,
        weekly_ema=96.0,
        rsi=50.0,
        adx=25.0,
        atr=2.0,
        atr_pct=2.0,
        hv_ratio=1.0,
        rs_up=True,
        iv_rank=45.0,
        support=98.5,
    )
    base.update(over)
    return MtfSignalInput(**base)


def _bridge(snap, **kw):
    return br.evaluate_bridged_signal(
        _flat(),
        snap,
        strategy_track05_id=kw.pop("strat", "wheel_csp"),
        sector="TECH",
        proposed_risk=5_000.0,
        vix=15.0,
        vix3m=18.0,
        recent_regime_closes=["RISK_ON", "RISK_ON"],
        **kw,
    )


def _gate_from_snapshot(snap):
    open_risk = (
        None
        if snap.open_option_collateral is None or snap.short_put_assignment_reserve is None
        else snap.open_option_collateral + snap.short_put_assignment_reserve
    )
    return rg.evaluate_risk_regime_gates(
        rg.RiskGateInput(
            as_of_date=snap.as_of_date,
            vix=15.0,
            vix3m=18.0,
            recent_regime_closes=["RISK_ON", "RISK_ON"],
            nav=snap.nav,
            existing_stock_value=snap.existing_stock_value,
            settled_cash=snap.settled_cash,
            short_put_assignment_reserve=snap.short_put_assignment_reserve,
            open_net_new_risk=open_risk,
            proposed_risk=5_000.0,
        )
    )


# ---------------------------------------------------------------------------
# P1 — malformed / absent commitments must fail closed
# ---------------------------------------------------------------------------


def test_p1_wellformed_30k_short_put_is_counted_and_blocks():
    snap = br.load_broker_snapshot(_snapd([LOT, SHORT_PUT_30K]))
    assert snap.commitments_valid is True
    assert snap.open_option_collateral == pytest.approx(30_000.0)
    ev = _gate_from_snapshot(snap)
    assert ev.allowed is False and "TOTAL_RISK_NAV_CAP" in ev.blocking_codes


def test_p1_nori_repro_malformed_30k_short_put_row_as_string_fails_closed():
    snap = br.load_broker_snapshot(_snapd([LOT, "sp1 wheel_csp 30000"]))
    assert snap.commitments_valid is False
    assert snap.open_option_collateral is None  # never silently 0.0
    assert snap.unencumbered_cash is None
    ev = _gate_from_snapshot(snap)
    assert ev.allowed is False
    assert "OPEN_NET_NEW_RISK_UNKNOWN" in ev.blocking_codes
    out = _bridge(snap)
    assert out.gates.allowed is False
    assert out.allocation is None
    assert out.signal.action != "BUY"
    assert "SNAPSHOT_MALFORMED_COMMITMENTS" in out.signal.reason_codes


@pytest.mark.parametrize(
    "commitments",
    [
        {"a": SHORT_PUT_30K},  # dict instead of list
        "lot",  # string
        42,
        None,  # explicit null
        [LOT, None],
        [LOT, 30000],
        [LOT, ["sp1", 30000]],
    ],
)
def test_p1_non_list_or_malformed_rows_fail_closed(commitments):
    snap = br.load_broker_snapshot(_snapd(commitments))
    assert snap.commitments_valid is False
    assert snap.open_option_collateral is None
    assert _gate_from_snapshot(snap).allowed is False
    out = _bridge(snap)
    assert out.signal.action != "BUY"
    assert "SNAPSHOT_MALFORMED_COMMITMENTS" in out.signal.reason_codes


def test_p1_missing_commitments_key_fails_closed():
    data = _snapd()
    del data["commitments"]
    snap = br.load_broker_snapshot(data)
    assert snap.commitments_valid is False
    assert snap.open_option_collateral is None
    assert _gate_from_snapshot(snap).allowed is False


@pytest.mark.parametrize(
    "bad_row",
    [
        {k: v for k, v in SHORT_PUT_30K.items() if k != "amount"},
        {**SHORT_PUT_30K, "amount": "abc"},
        {**SHORT_PUT_30K, "amount": -1.0},
        {**SHORT_PUT_30K, "amount": float("nan")},
        {k: v for k, v in SHORT_PUT_30K.items() if k != "strategy_id"},
        {**SHORT_PUT_30K, "strategy_id": ""},
    ],
)
def test_p1_rows_with_missing_or_invalid_fields_fail_closed(bad_row):
    snap = br.load_broker_snapshot(_snapd([LOT, bad_row]))
    assert snap.commitments_valid is False
    assert snap.open_option_collateral is None
    assert _gate_from_snapshot(snap).allowed is False


def test_p1_empty_commitments_list_is_valid_and_malformed_json_file_fails_closed(tmp_path):
    snap = br.load_broker_snapshot(_snapd([]))
    assert snap.commitments_valid is True and snap.open_option_collateral == 0.0
    p = tmp_path / "snap.json"
    p.write_text(json.dumps(_snapd([LOT, "garbage"])), encoding="utf-8")
    loaded = br.load_broker_snapshot(p)
    assert loaded.commitments_valid is False and loaded.open_option_collateral is None


def test_p1_safe_summary_reports_invalid_ledger_without_dollars():
    summary = br.load_broker_snapshot(_snapd([LOT, "garbage"])).safe_summary()
    assert summary["commitments_valid"] is False
    assert summary["snapshot_issues"]
    assert "30000" not in json.dumps(summary)


# ---------------------------------------------------------------------------
# P2 — bridge datetime as_of TypeError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "as_of",
    [
        datetime(2026, 12, 28, 10, 0),
        datetime(2026, 12, 28, 10, 0, tzinfo=ET),
        datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc),
    ],
)
def test_p2_bridge_datetime_as_of_does_not_raise(as_of):
    snap = br.load_broker_snapshot(_snapd(as_of_date=as_of))
    assert snap.as_of_date == date(2026, 12, 28)
    out = _bridge(snap)
    assert out.gates.allowed is True
    direct = br.BrokerAccountSnapshot(
        as_of_date=as_of,
        nav=100_000.0,
        existing_stock_value=20_000.0,
        settled_cash=80_000.0,
        short_put_assignment_reserve=5_000.0,
        holdings_reconciled=True,
        margin_borrowed=0.0,
        commitments=[],
    )
    _bridge(direct)  # must not raise


def test_p2_bridge_datetime_as_of_uses_eastern_date_for_pce():
    # 2026-12-24T02:00Z == Dec 23 21:00 ET -> still locked
    snap = br.load_broker_snapshot(_snapd(as_of_date="2026-12-24T02:00:00Z"))
    assert snap.as_of_date == date(2026, 12, 23)
    out = _bridge(snap)
    assert out.gates.allowed is False
    assert "EVENT_PCE_GATE_LOCKED" in out.gates.blocking_codes


# ---------------------------------------------------------------------------
# P2 — PCE gate timezone normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "as_of",
    [
        datetime(2026, 12, 24, 2, 0, tzinfo=timezone.utc),
        "2026-12-24T02:00:00Z",
        "2026-12-24T04:59:00+00:00",
        datetime(2026, 12, 23, 23, 0, tzinfo=ET),
        datetime(2026, 12, 23, 23, 59),
        "2026-12-23T23:30:00",
    ],
)
def test_p2_pce_gate_locked_on_et_evening_of_dec_23(as_of):
    ev = rg.evaluate_risk_regime_gates(_gate_input(as_of_date=as_of))
    assert ev.allowed is False and "EVENT_PCE_GATE_LOCKED" in ev.blocking_codes


@pytest.mark.parametrize(
    "as_of",
    [
        datetime(2026, 12, 24, 5, 0, tzinfo=timezone.utc),  # Dec 24 00:00 ET
        "2026-12-24T05:00:00Z",
        datetime(2026, 12, 24, 0, 0, tzinfo=ET),
        date(2026, 12, 24),
        "2026-12-24",
    ],
)
def test_p2_pce_gate_opens_on_et_dec_24(as_of):
    ev = rg.evaluate_risk_regime_gates(_gate_input(as_of_date=as_of))
    assert ev.allowed is True


def _gate_input(**over):
    base = dict(
        as_of_date=date(2026, 12, 28),
        vix=15.0,
        vix3m=18.0,
        recent_regime_closes=["RISK_ON", "RISK_ON"],
        nav=100_000.0,
        existing_stock_value=20_000.0,
        settled_cash=80_000.0,
        short_put_assignment_reserve=5_000.0,
        open_net_new_risk=0.0,
        proposed_risk=5_000.0,
    )
    base.update(over)
    return rg.RiskGateInput(**base)


# ---------------------------------------------------------------------------
# P2 — future skew + ORATS row masking / quote checks
# ---------------------------------------------------------------------------

NOW = datetime(2026, 12, 17, 20, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def _blocked(*a, **k):
        raise AssertionError("network disabled")

    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(of.urllib.request, "urlopen", _blocked)
    monkeypatch.setenv("ORATS_API_TOKEN", "unit-test-fake-token")


def _iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def _check(payload):
    body = json.dumps(payload)
    return of.check_orats_freshness("SPY", now_utc=NOW, transport=lambda u, p, t: (200, body))


@pytest.mark.parametrize("secs", [1, 30, 59, 61, 600])
def test_p2_orats_any_future_timestamp_fails_closed(secs):
    r = _check({"data": [{"ticker": "SPY", "updatedAt": _iso(NOW + timedelta(seconds=secs))}]})
    assert r.fresh is False and "ORATS_TIMESTAMP_FUTURE" in r.reason_codes


@pytest.mark.parametrize("age", [-1.0, -30.0, -61.0])
def test_p2_signal_engine_future_data_age_fails_closed(age):
    d = evaluate_signal(_flat(data_age_seconds=age), gates_allowed=True)
    assert d.action == "BLOCKED" and "DATA_TIMESTAMP_FUTURE" in d.reason_codes


def test_p2_orats_fresh_row_cannot_mask_stale_row():
    r = _check(
        {
            "data": [
                {"ticker": "SPY", "updatedAt": _iso(NOW - timedelta(days=3))},
                {"ticker": "SPY", "updatedAt": _iso(NOW - timedelta(seconds=10))},
            ]
        }
    )
    assert r.fresh is False and "ORATS_STALE" in r.reason_codes


def test_p2_orats_fresh_row_cannot_mask_future_or_unparseable_row():
    fut = _check(
        {
            "data": [
                {"ticker": "SPY", "updatedAt": _iso(NOW - timedelta(days=3))},
                {"ticker": "SPY", "updatedAt": _iso(NOW + timedelta(minutes=10))},
            ]
        }
    )
    assert fut.fresh is False
    bad = _check(
        {"data": [{"ticker": "SPY", "updatedAt": _iso(NOW - timedelta(seconds=10))}, {"ticker": "SPY", "updatedAt": "x"}]}
    )
    assert bad.fresh is False and "ORATS_ROW_TIMESTAMP_INVALID" in bad.reason_codes
    missing = _check({"data": [{"ticker": "SPY", "updatedAt": _iso(NOW)}, {"ticker": "SPY"}]})
    assert missing.fresh is False


def test_p2_orats_ticker_mismatch_fails_closed():
    r = _check({"data": [{"ticker": "QQQ", "updatedAt": _iso(NOW - timedelta(seconds=10))}]})
    assert r.fresh is False and "ORATS_TICKER_MISMATCH" in r.reason_codes


@pytest.mark.parametrize(
    "quote",
    [
        {"bid": 5.0, "ask": 4.0},
        {"bid": 0, "ask": 0},
        {"bid": 0.0, "ask": 1.0},
        {"bid": 1.0},
        {"bid": "abc", "ask": 1.0},
        {"stockPrice": 0},
    ],
)
def test_p2_orats_invalid_quotes_fail_closed(quote):
    r = _check({"data": [{"ticker": "SPY", "updatedAt": _iso(NOW - timedelta(seconds=10)), **quote}]})
    assert r.fresh is False and "ORATS_QUOTE_INVALID" in r.reason_codes


def test_p2_orats_top_level_crossed_quote_fails_closed():
    r = _check({"data": [{"ticker": "SPY", "updatedAt": _iso(NOW - timedelta(seconds=10))}], "bid": 5.0, "ask": 4.0})
    assert r.fresh is False and "ORATS_QUOTE_INVALID" in r.reason_codes


def test_p2_orats_valid_quote_still_fresh():
    r = _check({"data": [{"ticker": "SPY", "updatedAt": _iso(NOW - timedelta(seconds=10)), "bid": 1.0, "ask": 1.1}]})
    assert r.fresh is True


# ---------------------------------------------------------------------------
# P2 — WhatsApp formatter
# ---------------------------------------------------------------------------


def _ticket(**over):
    base = dict(
        ticker="xyz",
        action="BUY",
        strategy="wheel_csp",
        option_type="PUT",
        order_side="Sell to open",
        strike=50.0,
        expiration="2027-01-15",
        quantity=1,
        limit_price=1.2,
        collateral=5_000.0,
        invalidation="Daily close < $47.00",
        gate_allowed=True,
        gate_mode="WATCHLIST",
        blocking_reasons=[],
        data_fresh=True,
    )
    base.update(over)
    return wf.RobinhoodTicket(**base)


@pytest.mark.parametrize(
    "over",
    [
        {"gate_mode": "LIVE_ELIGIBLE"},
        {"gate_mode": "LIVE_ELIGIBLE", "data_fresh": None},
        {"gate_allowed": None},
        {"gate_allowed": False, "gate_mode": "PAPER"},
        {"action": "SELL"},
        {"action": "TRIM"},
        {"invalidation": ""},
    ],
)
def test_p2_whatsapp_paper_badge_always_present(over):
    assert wf.PAPER_BADGE in wf.format_whatsapp_ticket(_ticket(**over))


def test_p2_whatsapp_missing_invalidation_blocks_trade_steps():
    for action in ("BUY", "SELL", "TRIM", "ADD"):
        text = wf.format_whatsapp_ticket(_ticket(action=action, invalidation="  "))
        assert "Do nothing yet" in text
        assert "Trade Options" not in text
        assert "Not specified" in text


def test_p2_whatsapp_data_fresh_unknown_blocks_entry_steps():
    text = wf.format_whatsapp_ticket(_ticket(data_fresh=None))
    assert "Do nothing yet" in text


@pytest.mark.parametrize(
    "over",
    [
        {"quantity": -1},
        {"limit_price": -2.0},
        {"quantity": -1, "limit_price": -2.0},
        {"limit_price": float("nan")},
        {"collateral": float("inf")},
        {"quantity": 1.5},
        {"strike": float("nan")},
    ],
)
def test_p2_whatsapp_negative_or_nan_fields_render_na_and_block_steps(over):
    text = wf.format_whatsapp_ticket(_ticket(**over))
    assert "$-" not in text and "nan" not in text.lower() and "inf" not in text.lower()
    assert "Do nothing yet" in text
    assert "invalid" in text


def test_p2_whatsapp_valid_paper_ticket_still_lists_manual_steps_with_badge():
    text = wf.format_whatsapp_ticket(_ticket())
    assert "Trade Options" in text and wf.PAPER_BADGE in text


# ---------------------------------------------------------------------------
# P2 — signal engine grade / dte / cc_overlay
# ---------------------------------------------------------------------------


def test_p2_grade_not_a_when_close_below_support():
    d = evaluate_signal(_flat(support=105.0), gates_allowed=True)
    assert d.action == "BUY" and d.grade == "B"
    assert evaluate_signal(_flat(support=98.5), gates_allowed=True).grade == "A"


@pytest.mark.parametrize("dte", ["abc", 20.5, "", "2.5", -3, True, [20]])
def test_p2_non_numeric_dte_fails_closed_without_exception(dte):
    d = evaluate_signal(_flat(position_state="OPEN_SHORT_PUT", dte=dte), gates_allowed=True)
    assert d.action == "BLOCKED" and "DATA_INVALID" in d.reason_codes


def test_p2_numeric_string_dte_still_works():
    d = evaluate_signal(_flat(position_state="OPEN_SHORT_PUT", dte="20"), gates_allowed=True)
    assert d.action == "TRIM" and "MANAGE_21_DTE" in d.reason_codes


def test_p2_flat_cc_overlay_never_emits_csp_buy():
    d = evaluate_signal(_flat(strategy_id="cc_overlay"), gates_allowed=True)
    assert d.action == "HOLD" and "CC_REQUIRES_HELD_SHARES" in d.reason_codes
    d2 = evaluate_signal(_flat(strategy_id="covered_call_overlay"), gates_allowed=True)
    assert d2.action != "BUY"
