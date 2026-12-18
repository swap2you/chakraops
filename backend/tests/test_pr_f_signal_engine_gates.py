# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR F fixture-only tests: signal engine, risk/regime gates, strategy bridge, ORATS freshness, WhatsApp tickets.

100% offline (ORATS transport mocked), synthetic fixtures only — no personal balances, no account numbers.
"""

from __future__ import annotations

import json
import socket
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core.alerts import whatsapp_ticket_formatter as wf
from app.core.decision_engine import strategy_registry as reg
from app.core.decision_engine.signal_engine import (
    MtfSignalInput,
    evaluate_signal,
    score_setup,
)
from app.core.gates import risk_regime_gates as rg
from app.core.orats import orats_freshness as of
from app.core.portfolio import strategy_signal_bridge as br

# ---------------------------------------------------------------------------
# Synthetic fixtures (generic numbers, not Swapnil's account)
# ---------------------------------------------------------------------------

SYN_NAV = 100_000.0


def _flat_setup(**over) -> MtfSignalInput:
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


def _open_gates(**over) -> rg.RiskGateInput:
    base = dict(
        as_of_date=date(2026, 12, 28),
        vix=15.0,
        vix3m=18.0,
        recent_regime_closes=["RISK_OFF", "CAUTION", "RISK_ON"],
        nav=SYN_NAV,
        existing_stock_value=20_000.0,
        settled_cash=80_000.0,
        short_put_assignment_reserve=5_000.0,
        open_net_new_risk=0.0,
        proposed_risk=5_000.0,
    )
    base.update(over)
    return rg.RiskGateInput(**base)


# ---------------------------------------------------------------------------
# Signal engine
# ---------------------------------------------------------------------------


def test_buy_setup_when_gates_allow():
    d = evaluate_signal(_flat_setup(), gates_allowed=True)
    assert d.action == "BUY"
    assert d.grade == "A"
    assert d.trend_ok is True
    assert d.score >= 75
    assert d.invalidation_price == pytest.approx(95.0 - 1.5 * 2.0)
    assert d.to_dict()["orders_enabled"] is False
    assert d.to_dict()["mode"] == "PAPER / WATCHLIST"


def test_grade_b_when_support_far():
    d = evaluate_signal(_flat_setup(support=90.0), gates_allowed=True)
    assert d.action == "BUY" and d.grade == "B"


def test_buy_downgraded_to_hold_when_gates_block_or_unknown():
    for allowed in (False, None):
        d = evaluate_signal(_flat_setup(), gates_allowed=allowed, gate_reason_codes=["REGIME_RISK_OFF"])
        assert d.action == "HOLD"
        assert d.raw_entry_action == "BUY"
        assert "PORTFOLIO_GATES_BLOCKED" in d.reason_codes


@pytest.mark.parametrize(
    "over,code",
    [
        ({"bar_confirmed": False}, "BAR_UNCONFIRMED"),
        ({"bar_confirmed": None}, "BAR_UNCONFIRMED"),
        ({"data_age_seconds": None}, "DATA_AGE_UNKNOWN"),
        ({"data_age_seconds": 90_000.0}, "DATA_STALE"),
        ({"data_age_seconds": -600.0}, "DATA_TIMESTAMP_FUTURE"),
        ({"rsi": None}, "DATA_MISSING"),
        ({"atr": float("nan")}, "DATA_MISSING"),
        ({"close": None}, "DATA_MISSING"),
        ({"weekly_ema": None}, "DATA_MISSING"),
        ({"rs_up": None}, "DATA_MISSING"),
        ({"regime": None}, "REGIME_UNKNOWN"),
        ({"regime": "WEIRD"}, "REGIME_UNKNOWN"),
        ({"position_state": None}, "POSITION_STATE_UNKNOWN"),
        ({"position_state": "UNKNOWN"}, "POSITION_STATE_UNKNOWN"),
        ({"symbol": ""}, "SYMBOL_MISSING"),
        ({"atr": 0.0}, "DATA_INVALID"),
    ],
)
def test_signal_fail_closed_on_missing_or_stale(over, code):
    d = evaluate_signal(_flat_setup(**over), gates_allowed=True)
    assert d.action == "BLOCKED"
    assert code in d.reason_codes


def test_unknown_ivr_blocks_csp_entry():
    d = evaluate_signal(_flat_setup(iv_rank=None), gates_allowed=True)
    assert d.action == "HOLD"
    assert "IVR_UNKNOWN" in d.reason_codes


def test_risk_off_regime_prevents_csp_setup():
    d = evaluate_signal(_flat_setup(regime="RISK_OFF"), gates_allowed=True)
    assert d.action == "HOLD"


def test_sell_stop_breach_on_shares():
    d = evaluate_signal(
        _flat_setup(position_state="OPEN_SHARES", close=91.0, ema_mid=95.0, atr=2.0), gates_allowed=True
    )
    assert d.action == "SELL"
    assert "STOP_BREACH" in d.reason_codes


def test_sell_trend_broken_and_risk_alert():
    d = evaluate_signal(
        _flat_setup(
            position_state="OPEN_SHARES",
            weekly_close=90.0,
            weekly_ema=96.0,
            ema_fast=93.0,
            ema_mid=95.0,
            close=94.0,
        ),
        gates_allowed=True,
    )
    assert d.action == "SELL" and "TREND_BROKEN" in d.reason_codes
    d2 = evaluate_signal(
        _flat_setup(position_state="OPEN_SHARES", rsi=30.0, ema_fast=94.0, ema_mid=95.0, close=94.5),
        gates_allowed=True,
    )
    assert d2.action == "SELL" and "RISK_ALERT" in d2.reason_codes


def test_sell_beats_trim_and_entry():
    d = evaluate_signal(
        _flat_setup(position_state="OPEN_SHARES", close=90.0, regime="RISK_OFF", trailing_stop_breached=True),
        gates_allowed=True,
    )
    assert d.action == "SELL"


def test_trim_risk_off_below_ema50_even_when_gates_block():
    d = evaluate_signal(
        _flat_setup(position_state="OPEN_SHARES", regime="RISK_OFF", close=94.0, ema_mid=95.0), gates_allowed=False
    )
    assert d.action == "TRIM"
    assert "RISK_OFF_BELOW_EMA50" in d.reason_codes


def test_trim_short_put_profit_target_and_21_dte():
    d = evaluate_signal(
        _flat_setup(position_state="OPEN_SHORT_PUT", profit_target_hit=True, short_put_tested=False),
        gates_allowed=True,
    )
    assert d.action == "TRIM" and "PROFIT_TARGET_50PCT" in d.reason_codes
    d2 = evaluate_signal(
        _flat_setup(position_state="OPEN_SHORT_PUT", dte=20, short_put_tested=False), gates_allowed=True
    )
    assert d2.action == "TRIM" and "MANAGE_21_DTE" in d2.reason_codes


def test_sell_short_put_stop_and_support_break():
    d = evaluate_signal(
        _flat_setup(position_state="OPEN_SHORT_PUT", short_put_stop_hit=True), gates_allowed=True
    )
    assert d.action == "SELL" and "SHORT_PREMIUM_STOP" in d.reason_codes
    d2 = evaluate_signal(
        _flat_setup(position_state="OPEN_SHORT_PUT", support=101.0), gates_allowed=True
    )
    assert d2.action == "SELL" and "SUPPORT_BREAK" in d2.reason_codes


def test_add_requires_risk_on_cost_and_spacing():
    ok = dict(position_state="OPEN_SHARES", at_or_above_cost=True, added_within_5d=False)
    assert evaluate_signal(_flat_setup(**ok), gates_allowed=True).action == "ADD"
    assert evaluate_signal(_flat_setup(**ok), gates_allowed=False).action == "HOLD"
    assert evaluate_signal(_flat_setup(**{**ok, "at_or_above_cost": False}), gates_allowed=True).action == "HOLD"
    assert evaluate_signal(_flat_setup(**{**ok, "added_within_5d": True}), gates_allowed=True).action == "HOLD"
    d = evaluate_signal(_flat_setup(**{**ok, "at_or_above_cost": None}), gates_allowed=True)
    assert d.action == "HOLD" and "ADD_PRECONDITION_UNKNOWN" in d.reason_codes
    assert evaluate_signal(_flat_setup(**{**ok, "regime": "CAUTION"}), gates_allowed=True).action == "HOLD"


def test_hold_when_no_trigger():
    d = evaluate_signal(_flat_setup(rsi=70.0), gates_allowed=True)
    assert d.action == "HOLD" and d.reason_codes == ["NO_TRIGGER"]


def test_score_components_bounded():
    comps = score_setup(_flat_setup())
    assert 0 <= sum(comps.values()) <= 100
    weak = score_setup(_flat_setup(weekly_close=90.0, regime="RISK_OFF", rs_up=False))
    assert sum(weak.values()) < sum(comps.values())


# ---------------------------------------------------------------------------
# Risk / regime gates
# ---------------------------------------------------------------------------


def test_all_gates_pass_gives_watchlist_not_live():
    ev = rg.evaluate_risk_regime_gates(_open_gates())
    assert ev.allowed is True
    assert ev.mode == "WATCHLIST"
    assert ev.blocking_reasons == []
    assert ev.unencumbered_cash == pytest.approx(75_000.0)
    assert ev.to_dict()["orders_enabled"] is False


def test_live_eligible_only_with_explicit_promotion_flag():
    ev = rg.evaluate_risk_regime_gates(_open_gates(), rg.RiskGateConfig(live_promotion_enabled=True))
    assert ev.allowed and ev.mode == "LIVE_ELIGIBLE"


@pytest.mark.parametrize("vix,vix3m", [(None, 18.0), (15.0, None), (0.0, 18.0), (15.0, 0.0), (float("nan"), 18.0), (-1, 18.0)])
def test_vix_missing_zero_nan_fails_closed(vix, vix3m):
    ev = rg.evaluate_risk_regime_gates(_open_gates(vix=vix, vix3m=vix3m))
    assert not ev.allowed and "REGIME_VIX_UNVERIFIED" in ev.blocking_codes
    assert ev.mode == "PAPER"


def test_vix_backwardation_and_equality_block():
    ev = rg.evaluate_risk_regime_gates(_open_gates(vix=22.3, vix3m=19.56))
    assert not ev.allowed and "REGIME_VIX_BACKWARDATION" in ev.blocking_codes
    eq = rg.evaluate_risk_regime_gates(_open_gates(vix=18.0, vix3m=18.0))
    assert not eq.allowed and "REGIME_VIX_BACKWARDATION" in eq.blocking_codes


def test_two_non_risk_off_closes_required():
    one = rg.evaluate_risk_regime_gates(_open_gates(recent_regime_closes=["RISK_ON", "RISK_OFF", "CAUTION"]))
    assert not one.allowed and "REGIME_NON_RISK_OFF_CLOSES" in one.blocking_codes
    assert one.non_risk_off_closes == 1
    two = rg.evaluate_risk_regime_gates(_open_gates(recent_regime_closes=["RISK_OFF", "RISK_ON", "CAUTION"]))
    assert two.allowed and two.non_risk_off_closes == 2


@pytest.mark.parametrize("closes", [None, [], ["RISK_ON", "UNKNOWN"], ["RISK_ON", None], "RISK_ON"])
def test_regime_history_unknown_fails_closed(closes):
    ev = rg.evaluate_risk_regime_gates(_open_gates(recent_regime_closes=closes))
    assert not ev.allowed and "REGIME_HISTORY_UNKNOWN" in ev.blocking_codes


@pytest.mark.parametrize("d", [date(2026, 12, 17), date(2026, 12, 18), date(2026, 12, 23)])
def test_pce_gate_blocks_before_dec_24(d):
    ev = rg.evaluate_risk_regime_gates(_open_gates(as_of_date=d))
    assert not ev.allowed and "EVENT_PCE_GATE_LOCKED" in ev.blocking_codes


def test_pce_gate_opens_dec_24_and_accepts_iso_string():
    assert rg.evaluate_risk_regime_gates(_open_gates(as_of_date=date(2026, 12, 24))).allowed
    assert rg.evaluate_risk_regime_gates(_open_gates(as_of_date="2026-12-28")).allowed


@pytest.mark.parametrize("d", [None, "not-a-date"])
def test_pce_gate_missing_date_fails_closed(d):
    ev = rg.evaluate_risk_regime_gates(_open_gates(as_of_date=d))
    assert not ev.allowed and "AS_OF_DATE_MISSING" in ev.blocking_codes


def test_net_new_risk_cap_40k():
    ev = rg.evaluate_risk_regime_gates(
        _open_gates(open_net_new_risk=36_000.0, proposed_risk=5_000.0, settled_cash=80_000.0)
    )
    assert not ev.allowed and "NET_NEW_RISK_CAP" in ev.blocking_codes
    ok = rg.evaluate_risk_regime_gates(
        _open_gates(nav=200_000.0, settled_cash=180_000.0, open_net_new_risk=35_000.0, proposed_risk=5_000.0)
    )
    assert ok.allowed


def test_total_risk_50pct_nav_cap_including_stocks():
    ev = rg.evaluate_risk_regime_gates(
        _open_gates(nav=100_000.0, existing_stock_value=46_000.0, proposed_risk=5_000.0)
    )
    assert not ev.allowed and "TOTAL_RISK_NAV_CAP" in ev.blocking_codes


def test_nav_or_stocks_unknown_fails_closed():
    assert "NAV_UNKNOWN" in rg.evaluate_risk_regime_gates(_open_gates(nav=None)).blocking_codes
    assert "EXISTING_STOCK_VALUE_UNKNOWN" in rg.evaluate_risk_regime_gates(
        _open_gates(existing_stock_value=None)
    ).blocking_codes
    assert "OPEN_NET_NEW_RISK_UNKNOWN" in rg.evaluate_risk_regime_gates(
        _open_gates(open_net_new_risk=None)
    ).blocking_codes


def test_assignment_reserve_deducted_from_cash():
    assert rg.compute_unencumbered_cash(50_000.0, 17_000.0) == pytest.approx(33_000.0)
    assert rg.compute_unencumbered_cash(50_000.0, None) is None
    ev = rg.evaluate_risk_regime_gates(
        _open_gates(settled_cash=20_000.0, short_put_assignment_reserve=17_000.0, proposed_risk=5_000.0)
    )
    assert not ev.allowed and "UNENCUMBERED_CASH_INSUFFICIENT" in ev.blocking_codes
    unk = rg.evaluate_risk_regime_gates(_open_gates(short_put_assignment_reserve=None))
    assert "ASSIGNMENT_RESERVE_UNKNOWN" in unk.blocking_codes
    cash = rg.evaluate_risk_regime_gates(_open_gates(settled_cash=None))
    assert "SETTLED_CASH_UNKNOWN" in cash.blocking_codes
    over = rg.evaluate_risk_regime_gates(_open_gates(settled_cash=1_000.0, short_put_assignment_reserve=2_000.0))
    assert "ASSIGNMENT_RESERVE_EXCEEDS_CASH" in over.blocking_codes


def test_proposed_risk_unknown_fails_closed():
    ev = rg.evaluate_risk_regime_gates(_open_gates(proposed_risk=None))
    assert not ev.allowed and "PROPOSED_RISK_UNKNOWN" in ev.blocking_codes


def test_request_orders_always_blocked_and_missing_input():
    ev = rg.evaluate_risk_regime_gates(_open_gates(request_orders=True))
    assert not ev.allowed and "ORDERS_DISABLED" in ev.blocking_codes
    missing = rg.evaluate_risk_regime_gates(None)
    assert not missing.allowed and missing.mode == "PAPER"


def test_current_risk_off_pre_pce_scenario_blocks_with_all_reasons():
    ev = rg.evaluate_risk_regime_gates(
        _open_gates(as_of_date=date(2026, 12, 17), vix=22.3, vix3m=19.56, recent_regime_closes=["RISK_OFF", "RISK_OFF"])
    )
    assert not ev.allowed and ev.mode == "PAPER"
    for code in ("REGIME_VIX_BACKWARDATION", "REGIME_NON_RISK_OFF_CLOSES", "EVENT_PCE_GATE_LOCKED"):
        assert code in ev.blocking_codes


# ---------------------------------------------------------------------------
# Strategy bridge / snapshot
# ---------------------------------------------------------------------------


def _snap_dict(**over):
    base = {
        "as_of_date": "2026-12-28",
        "nav": SYN_NAV,
        "existing_stock_value": 20_000.0,
        "settled_cash": 80_000.0,
        "short_put_assignment_reserve": 5_000.0,
        "holdings_reconciled": True,
        "margin_borrowed": 0.0,
        "commitments": [
            {"commitment_id": "lot1", "strategy_id": "existing_stock", "symbol": "XYZ", "sector": "TECH", "amount": 20_000.0}
        ],
    }
    base.update(over)
    return base


def test_track05_top4_registered_as_aliases_preserving_pr_e_entries():
    top4 = br.register_track05_top4()
    assert list(top4) == ["wheel_csp", "cc_overlay", "xsp_bpcs", "xsp_iron_condor"]
    assert top4["cc_overlay"].strategy_id == "covered_call_overlay"
    assert top4["xsp_bpcs"].strategy_id == "xsp_vertical_credit_spread"
    assert {d.strategy_id for d in reg.list_strategies()} == {
        "wheel_csp",
        "covered_call_overlay",
        "xsp_vertical_credit_spread",
        "xsp_iron_condor",
        "momentum_equity",
    }
    for d in top4.values():
        assert d.orders_enabled is False and d.paper_only is True


def test_snapshot_from_dict_and_json_file_outside_git(tmp_path: Path):
    snap = br.load_broker_snapshot(_snap_dict())
    assert snap is not None
    assert snap.unencumbered_cash == pytest.approx(75_000.0)
    p = tmp_path / "snapshot.json"
    p.write_text(json.dumps(_snap_dict()), encoding="utf-8")
    snap2 = br.load_broker_snapshot(p)
    assert snap2 is not None and snap2.unencumbered_cash == pytest.approx(75_000.0)
    assert br.load_broker_snapshot(tmp_path / "missing.json") is None
    assert br.load_broker_snapshot(None) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert br.load_broker_snapshot(bad) is None


def test_snapshot_unencumbered_cash_deducts_option_collateral_and_unknowns():
    snap = br.load_broker_snapshot(
        _snap_dict(
            commitments=[
                {"commitment_id": "lot1", "strategy_id": "existing_stock", "symbol": "XYZ", "sector": "TECH", "amount": 20_000.0},
                {"commitment_id": "sp1", "strategy_id": "xsp_bpcs", "symbol": "XSP", "sector": "INDEX", "amount": 1_000.0},
            ]
        )
    )
    assert snap.unencumbered_cash == pytest.approx(74_000.0)
    unk = br.load_broker_snapshot(_snap_dict(short_put_assignment_reserve=None))
    assert unk.unencumbered_cash is None


def test_snapshot_safe_summary_has_no_dollar_values():
    summary = br.load_broker_snapshot(_snap_dict()).safe_summary()
    text = json.dumps(summary)
    for v in ("100000", "80000", "20000", "5000", "100,000", "80,000"):
        assert v not in text
    assert summary["orders_enabled"] is False and summary["read_only"] is True


def test_snapshot_to_capital_state_includes_reserve_once():
    snap = br.load_broker_snapshot(_snap_dict())
    state = br.snapshot_to_capital_state(snap, regime="RISK_ON", vix_ratio=0.83, non_risk_off_closes=2, after_pce_gate=True)
    ids = [c.commitment_id for c in state.commitments]
    assert ids.count("short_put_assignment_reserve") == 1
    assert state.tranches.after_dec18_and_dec23_events is True


def test_bridge_missing_snapshot_fails_closed():
    out = br.evaluate_bridged_signal(
        _flat_setup(),
        None,
        strategy_track05_id="wheel_csp",
        sector="TECH",
        proposed_risk=5_000.0,
        vix=15.0,
        vix3m=18.0,
        recent_regime_closes=["RISK_ON", "RISK_ON"],
    )
    assert not out.gates.allowed
    assert out.signal.action in {"HOLD", "BLOCKED"}
    assert out.allocation is None
    assert out.orders_enabled is False


def test_bridge_blocks_entry_in_current_risk_off_pre_pce():
    snap = br.load_broker_snapshot(_snap_dict(as_of_date="2026-12-17"))
    out = br.evaluate_bridged_signal(
        _flat_setup(),
        snap,
        strategy_track05_id="wheel_csp",
        sector="TECH",
        proposed_risk=5_000.0,
        vix=22.3,
        vix3m=19.56,
        recent_regime_closes=["RISK_OFF"],
    )
    assert not out.gates.allowed
    assert out.signal.action != "BUY"
    assert out.to_dict()["mode_label"] == "PAPER / WATCHLIST"


def test_bridge_risk_reducing_signal_not_blocked_by_gates():
    snap = br.load_broker_snapshot(_snap_dict(as_of_date="2026-12-17"))
    out = br.evaluate_bridged_signal(
        _flat_setup(position_state="OPEN_SHARES", close=90.0),
        snap,
        strategy_track05_id="cc_overlay",
        sector="TECH",
        proposed_risk=0.0,
        vix=22.3,
        vix3m=19.56,
        recent_regime_closes=["RISK_OFF"],
    )
    assert out.signal.action == "SELL"
    assert out.registry_strategy_id == "covered_call_overlay"


# ---------------------------------------------------------------------------
# ORATS freshness (offline / mocked)
# ---------------------------------------------------------------------------

NOW = datetime(2026, 12, 17, 20, 0, 0, tzinfo=timezone.utc)
FAKE_TOKEN = "unit-test-fake-token"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def _blocked(*a, **k):
        raise AssertionError("network disabled in PR F tests")

    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(of.urllib.request, "urlopen", _blocked)
    monkeypatch.setenv("ORATS_API_TOKEN", FAKE_TOKEN)


def _body(updated: datetime | None = NOW - timedelta(seconds=60), **extra) -> str:
    row = {"ticker": "SPY", **extra}
    if updated is not None:
        row["updatedAt"] = updated.isoformat().replace("+00:00", "Z")
    return json.dumps({"data": [row]})


def _transport(status=200, body=None):
    payload = _body() if body is None else body

    def send(url, params, timeout):
        assert params["ticker"] == "SPY"
        return status, payload

    return send


def test_orats_fresh_ok():
    r = of.check_orats_freshness("SPY", now_utc=NOW, transport=_transport())
    assert r.fresh is True and r.http_status == 200
    assert r.age_seconds == pytest.approx(60.0)
    assert r.token_present is True
    assert FAKE_TOKEN not in json.dumps(r.to_dict())


def test_orats_missing_token_fails_closed(monkeypatch):
    monkeypatch.delenv("ORATS_API_TOKEN", raising=False)
    called = []

    def send(*a):
        called.append(1)
        return 200, _body()

    r = of.check_orats_freshness("SPY", now_utc=NOW, transport=send)
    assert not r.fresh and "ORATS_TOKEN_MISSING" in r.reason_codes
    assert called == [] and r.token_present is False


def test_orats_non_200_fails_closed():
    r = of.check_orats_freshness("SPY", now_utc=NOW, transport=_transport(status=403, body=""))
    assert not r.fresh and "ORATS_HTTP_STATUS" in r.reason_codes


def test_orats_timeout_and_network_error_fail_closed():
    def timeout(*a):
        raise TimeoutError("timed out")

    def neterr(*a):
        raise urllib.error.URLError("dns")

    def boom(*a):
        raise RuntimeError("https://x?token=" + FAKE_TOKEN)

    assert "ORATS_TIMEOUT" in of.check_orats_freshness(now_utc=NOW, transport=timeout).reason_codes
    assert "ORATS_NETWORK_ERROR" in of.check_orats_freshness(now_utc=NOW, transport=neterr).reason_codes
    r = of.check_orats_freshness(now_utc=NOW, transport=boom)
    assert "ORATS_NETWORK_ERROR" in r.reason_codes
    assert FAKE_TOKEN not in json.dumps(r.to_dict())


@pytest.mark.parametrize("body", ["not json", "{}", json.dumps({"data": []}), json.dumps({"data": ["x"]}), b"\xff\xfe"])
def test_orats_malformed_payload_fails_closed(body):
    r = of.check_orats_freshness(now_utc=NOW, transport=_transport(body=body))
    assert not r.fresh and "ORATS_MALFORMED_PAYLOAD" in r.reason_codes


def test_orats_missing_or_naive_timestamp_fails_closed():
    r = of.check_orats_freshness(now_utc=NOW, transport=_transport(body=_body(updated=None)))
    assert "ORATS_TIMESTAMP_MISSING" in r.reason_codes
    r2 = of.check_orats_freshness(now_utc=NOW, transport=_transport(body=_body(updated=None, quoteDate="2026-12-17")))
    assert not r2.fresh and "ORATS_TIMESTAMP_MISSING" in r2.reason_codes


def test_orats_stale_and_future_fail_closed():
    stale = of.check_orats_freshness(now_utc=NOW, transport=_transport(body=_body(NOW - timedelta(hours=2))))
    assert not stale.fresh and "ORATS_STALE" in stale.reason_codes
    fut = of.check_orats_freshness(now_utc=NOW, transport=_transport(body=_body(NOW + timedelta(minutes=10))))
    assert not fut.fresh and "ORATS_TIMESTAMP_FUTURE" in fut.reason_codes


def test_orats_latency_guard(monkeypatch):
    ticks = iter([100.0, 100.0 + 6.0])
    monkeypatch.setattr(of.time, "perf_counter", lambda: next(ticks))
    r = of.check_orats_freshness(now_utc=NOW, transport=_transport(), max_latency_ms=5_000)
    assert not r.fresh and "ORATS_LATENCY_EXCEEDED" in r.reason_codes
    assert r.latency_ms == pytest.approx(6000.0)


def test_orats_quote_date_fallback_with_tz():
    body = json.dumps({"data": [{"ticker": "SPY", "quoteDate": (NOW - timedelta(seconds=30)).isoformat()}]})
    r = of.check_orats_freshness(now_utc=NOW, transport=_transport(body=body))
    assert r.fresh is True


def test_orats_token_present_helper(monkeypatch):
    assert of.token_present() is True
    monkeypatch.setenv("ORATS_API_TOKEN", "   ")
    assert of.token_present() is False


# ---------------------------------------------------------------------------
# WhatsApp ticket formatter
# ---------------------------------------------------------------------------


def _ticket(**over) -> wf.RobinhoodTicket:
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
        gate_allowed=False,
        gate_mode="PAPER",
        blocking_reasons=["Market regime RISK_OFF"],
        data_fresh=True,
    )
    base.update(over)
    return wf.RobinhoodTicket(**base)


def test_ticket_contains_all_robinhood_fields_and_paper_badge_when_blocked():
    text = wf.format_whatsapp_ticket(_ticket())
    for label in (
        "**Ticker:** XYZ",
        "**Action:** BUY",
        "**Strategy:** wheel_csp",
        "**Strike / Exp / Qty:** $50.00 PUT / 2027-01-15 / 1",
        "**Limit Price:** $1.20",
        "**Collateral:** $5,000.00",
        "**🛡️ Gate Status**",
        "**🛑 Invalidation**",
        "**📱 Robinhood App Steps**",
    ):
        assert label in text
    assert wf.PAPER_BADGE in text
    assert "Do nothing yet" in text
    assert "\n\n" in text


def test_ticket_badge_always_present_unless_live_eligible():
    text = wf.format_whatsapp_ticket(_ticket(gate_allowed=True, gate_mode="WATCHLIST", blocking_reasons=[]))
    assert wf.PAPER_BADGE in text
    assert "Trade Options" in text
    # Nori P2: a caller-supplied LIVE_ELIGIBLE mode can never remove the paper badge while paper_only.
    live = wf.format_whatsapp_ticket(_ticket(gate_allowed=True, gate_mode="LIVE_ELIGIBLE", blocking_reasons=[]))
    assert wf.PAPER_BADGE in live


def test_ticket_stale_data_forces_badge_and_unknown_action_blocked():
    text = wf.format_whatsapp_ticket(_ticket(gate_allowed=True, gate_mode="LIVE_ELIGIBLE", data_fresh=False))
    assert wf.PAPER_BADGE in text and "stale" in text
    unk = wf.format_whatsapp_ticket(_ticket(action="YOLO"))
    assert "BLOCKED" in unk and wf.PAPER_BADGE in unk


def test_ticket_sell_trim_shares_steps_and_spread_text():
    sell = wf.format_whatsapp_ticket(
        _ticket(action="SELL", instrument="shares", gate_allowed=False, blocking_reasons=["RISK_OFF"])
    )
    assert "**🔴 SELL · XYZ**" in sell and "shares" in sell
    spread = wf.format_whatsapp_ticket(_ticket(instrument="spread", long_strike=45.0))
    assert "$50.00 / $45.00 PUT" in spread


def test_ticket_missing_limit_shows_na():
    text = wf.format_whatsapp_ticket(_ticket(limit_price=None, collateral=None))
    assert "**Limit Price:** N/A" in text and "**Collateral:** N/A" in text
