# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR F: Automated fail-closed risk & regime gates for new entries.

Gates (strictest wins; every missing/invalid input fails closed):

1. VIX/VIX3M term structure: ``vix / vix3m < 1.0`` (contango) is REQUIRED for new
   short premium / new risk. ``>= 1.0`` (backwardation) blocks. Missing, zero,
   negative or NaN values block.
2. Consecutive non-RISK_OFF closes: >= 2 confirmed non-RISK_OFF daily closes
   (most recent last) are required to unlock new entries.
3. Post-Dec 23, 2026 PCE gate: Tranche 1 stays locked until
   ``as_of_date >= date(2026, 12, 24)``. Missing date blocks.
4. Net-new-risk cap: open + proposed net-new risk <= $40,000, and total risk
   including existing equity holdings <= 50% NAV.
5. Short-put assignment reserve: open short-put assignment notional (e.g.
   $17,000 for 1x $170P) is deducted from settled cash before sizing; proposed
   collateral must fit inside the remaining unencumbered cash.

Mode policy: ``LIVE_ELIGIBLE`` is reserved and unreachable in this phase
(owner promotion required after validation + Nori QA). Every evaluation is
``PAPER`` (blocked) or ``WATCHLIST`` (gates pass) and carries the canonical
``PAPER / WATCHLIST`` label. Brokers stay hard read-only; orders disabled.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo
from typing import Any, Dict, List, Optional, Sequence

MODE_PAPER = "PAPER"
MODE_WATCHLIST = "WATCHLIST"
MODE_LIVE_ELIGIBLE = "LIVE_ELIGIBLE"
CANONICAL_MODE_LABEL = "PAPER / WATCHLIST"

REGIME_RISK_OFF = "RISK_OFF"
NON_RISK_OFF_REGIMES = frozenset({"RISK_ON", "CAUTION"})

PCE_UNLOCK_DATE = date(2026, 12, 24)

CODE_VIX_UNVERIFIED = "REGIME_VIX_UNVERIFIED"
CODE_VIX_BACKWARDATION = "REGIME_VIX_BACKWARDATION"
CODE_NON_RISK_OFF_CLOSES = "REGIME_NON_RISK_OFF_CLOSES"
CODE_REGIME_HISTORY_UNKNOWN = "REGIME_HISTORY_UNKNOWN"
CODE_PCE_GATE = "EVENT_PCE_GATE_LOCKED"
CODE_AS_OF_DATE_MISSING = "AS_OF_DATE_MISSING"
CODE_NET_NEW_RISK_CAP = "NET_NEW_RISK_CAP"
CODE_TOTAL_RISK_CAP = "TOTAL_RISK_NAV_CAP"
CODE_NAV_UNKNOWN = "NAV_UNKNOWN"
CODE_CASH_UNKNOWN = "SETTLED_CASH_UNKNOWN"
CODE_RESERVE_UNKNOWN = "ASSIGNMENT_RESERVE_UNKNOWN"
CODE_RESERVE_EXCEEDS_CASH = "ASSIGNMENT_RESERVE_EXCEEDS_CASH"
CODE_UNENCUMBERED_CASH = "UNENCUMBERED_CASH_INSUFFICIENT"
CODE_PROPOSED_RISK_UNKNOWN = "PROPOSED_RISK_UNKNOWN"
CODE_OPEN_RISK_UNKNOWN = "OPEN_NET_NEW_RISK_UNKNOWN"
CODE_STOCKS_UNKNOWN = "EXISTING_STOCK_VALUE_UNKNOWN"
CODE_ORDERS_DISABLED = "ORDERS_DISABLED"

_EPS = 1e-6


@dataclass(frozen=True)
class RiskGateConfig:
    max_vix_ratio: float = 1.0
    min_non_risk_off_closes: int = 2
    pce_unlock_date: date = PCE_UNLOCK_DATE
    net_new_risk_cap: float = 40_000.0
    max_total_risk_nav_pct: float = 0.50
    live_promotion_enabled: bool = False  # reserved; owner decision only


@dataclass(frozen=True)
class RiskGateInput:
    """Gate inputs. ``None`` always means unknown and fails closed."""

    as_of_date: Optional[date] = None
    vix: Optional[float] = None
    vix3m: Optional[float] = None
    recent_regime_closes: Optional[Sequence[Optional[str]]] = None
    nav: Optional[float] = None
    existing_stock_value: Optional[float] = None
    settled_cash: Optional[float] = None
    short_put_assignment_reserve: Optional[float] = None
    open_net_new_risk: Optional[float] = None
    proposed_risk: Optional[float] = None
    request_orders: bool = False


@dataclass(frozen=True)
class GateCheck:
    name: str
    passed: bool
    code: str = ""
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "code": self.code, "message": self.message}


@dataclass
class GateEvaluation:
    allowed: bool
    mode: str
    blocking_reasons: List[str] = field(default_factory=list)
    blocking_codes: List[str] = field(default_factory=list)
    checks: List[GateCheck] = field(default_factory=list)
    vix_ratio: Optional[float] = None
    non_risk_off_closes: Optional[int] = None
    unencumbered_cash: Optional[float] = None
    net_new_risk_capacity: Optional[float] = None
    total_risk_capacity: Optional[float] = None
    mode_label: str = CANONICAL_MODE_LABEL
    paper_only: bool = True
    orders_enabled: bool = False
    manual_only: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allowed": bool(self.allowed),
            "mode": self.mode,
            "blocking_reasons": list(self.blocking_reasons),
            "blocking_codes": list(self.blocking_codes),
            "checks": [c.to_dict() for c in self.checks],
            "vix_ratio": self.vix_ratio,
            "non_risk_off_closes": self.non_risk_off_closes,
            "unencumbered_cash": self.unencumbered_cash,
            "net_new_risk_capacity": self.net_new_risk_capacity,
            "total_risk_capacity": self.total_risk_capacity,
            "mode_label": CANONICAL_MODE_LABEL,
            "paper_only": True,
            "orders_enabled": False,
            "manual_only": True,
        }


def _num(value: Any, *, positive: bool = False) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out):
        return None
    if positive and out <= 0.0:
        return None
    return out


_ET = ZoneInfo("America/New_York")


def _as_date(value: Any) -> Optional[date]:
    """Normalize an as-of value to an America/New_York calendar date (fail-closed -> None).

    Aware datetimes and ISO timestamps with an offset/Z are converted to ET first, so
    e.g. 2026-12-24T02:00Z (= Dec 23 21:00 ET) is still Dec 23. Naive datetimes are
    treated as ET wall-clock. Date-only strings are that calendar date.
    """
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(_ET).date()
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if len(raw) == 10:
            try:
                return date.fromisoformat(raw)
            except ValueError:
                return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is not None:
            return dt.astimezone(_ET).date()
        return dt.date()
    return None


def compute_vix_ratio(vix: Any, vix3m: Any) -> Optional[float]:
    v = _num(vix, positive=True)
    v3 = _num(vix3m, positive=True)
    if v is None or v3 is None:
        return None
    return v / v3


def count_consecutive_non_risk_off(closes: Optional[Sequence[Optional[str]]]) -> Optional[int]:
    """Trailing consecutive non-RISK_OFF closes (most recent last). None if unknown."""
    if closes is None or isinstance(closes, (str, bytes)):
        return None
    labels = [str(c or "").strip().upper() for c in closes]
    if not labels:
        return None
    count = 0
    for label in reversed(labels):
        if label in NON_RISK_OFF_REGIMES:
            count += 1
        elif label == REGIME_RISK_OFF:
            break
        else:
            return None  # unknown label in the trailing window -> unverifiable
    return count


def compute_unencumbered_cash(
    settled_cash: Any,
    short_put_assignment_reserve: Any,
    other_reserved: Any = 0.0,
) -> Optional[float]:
    cash = _num(settled_cash)
    reserve = _num(short_put_assignment_reserve)
    other = _num(other_reserved)
    if cash is None or reserve is None or other is None or cash < 0 or reserve < 0 or other < 0:
        return None
    return cash - reserve - other


def evaluate_risk_regime_gates(
    gate_input: Optional[RiskGateInput],
    config: Optional[RiskGateConfig] = None,
) -> GateEvaluation:
    """Evaluate all fail-closed risk/regime gates for NEW risk (BUY/ADD/OPEN)."""
    cfg = config or RiskGateConfig()
    checks: List[GateCheck] = []
    ev = GateEvaluation(allowed=False, mode=MODE_PAPER)

    if gate_input is None:
        ev.blocking_codes = ["GATE_INPUT_MISSING"]
        ev.blocking_reasons = ["Gate input missing; fail-closed."]
        return ev
    gi = gate_input

    # 1) VIX/VIX3M term structure
    ratio = compute_vix_ratio(gi.vix, gi.vix3m)
    ev.vix_ratio = ratio
    if ratio is None:
        checks.append(GateCheck("vix_term", False, CODE_VIX_UNVERIFIED, "VIX/VIX3M missing, zero or invalid; fail-closed."))
    elif ratio >= cfg.max_vix_ratio:
        checks.append(
            GateCheck(
                "vix_term",
                False,
                CODE_VIX_BACKWARDATION,
                f"VIX/VIX3M {ratio:.2f} >= {cfg.max_vix_ratio:.2f} (backwardation) blocks new short premium.",
            )
        )
    else:
        checks.append(GateCheck("vix_term", True, "", f"VIX/VIX3M {ratio:.2f} < {cfg.max_vix_ratio:.2f} (contango)."))

    # 2) consecutive non-RISK_OFF closes
    closes = count_consecutive_non_risk_off(gi.recent_regime_closes)
    ev.non_risk_off_closes = closes
    if closes is None:
        checks.append(
            GateCheck("non_risk_off_closes", False, CODE_REGIME_HISTORY_UNKNOWN, "Regime close history missing/unknown.")
        )
    elif closes < cfg.min_non_risk_off_closes:
        checks.append(
            GateCheck(
                "non_risk_off_closes",
                False,
                CODE_NON_RISK_OFF_CLOSES,
                f"{closes} consecutive non-RISK_OFF close(s); {cfg.min_non_risk_off_closes} required.",
            )
        )
    else:
        checks.append(GateCheck("non_risk_off_closes", True, "", f"{closes} consecutive non-RISK_OFF closes."))

    # 3) post-Dec 23 PCE gate
    as_of = _as_date(gi.as_of_date)
    if as_of is None:
        checks.append(GateCheck("pce_date", False, CODE_AS_OF_DATE_MISSING, "As-of date missing/invalid; fail-closed."))
    elif as_of < cfg.pce_unlock_date:
        checks.append(
            GateCheck(
                "pce_date",
                False,
                CODE_PCE_GATE,
                f"Tranche 1 locked until {cfg.pce_unlock_date.isoformat()} (after Dec 23 PCE); as of {as_of.isoformat()}.",
            )
        )
    else:
        checks.append(GateCheck("pce_date", True, "", f"Post-PCE gate open ({as_of.isoformat()})."))

    # 5) assignment reserve -> unencumbered cash (computed before sizing)
    unenc = compute_unencumbered_cash(gi.settled_cash, gi.short_put_assignment_reserve)
    ev.unencumbered_cash = unenc
    cash = _num(gi.settled_cash)
    reserve = _num(gi.short_put_assignment_reserve)
    proposed = _num(gi.proposed_risk)
    if cash is None or cash < 0:
        checks.append(GateCheck("assignment_reserve", False, CODE_CASH_UNKNOWN, "Settled cash unknown; fail-closed."))
    elif reserve is None or reserve < 0:
        checks.append(
            GateCheck("assignment_reserve", False, CODE_RESERVE_UNKNOWN, "Short-put assignment reserve unknown.")
        )
    elif unenc is not None and unenc < -_EPS:
        checks.append(
            GateCheck("assignment_reserve", False, CODE_RESERVE_EXCEEDS_CASH, "Assignment reserve exceeds settled cash.")
        )
    elif proposed is None or proposed < 0:
        checks.append(GateCheck("assignment_reserve", False, CODE_PROPOSED_RISK_UNKNOWN, "Proposed risk unknown."))
    elif proposed > (unenc or 0.0) + _EPS:
        checks.append(
            GateCheck(
                "assignment_reserve",
                False,
                CODE_UNENCUMBERED_CASH,
                f"Proposed ${proposed:,.0f} exceeds unencumbered cash after assignment reserve.",
            )
        )
    else:
        checks.append(GateCheck("assignment_reserve", True, "", "Proposed risk fits unencumbered cash after reserve."))

    # 4) net-new-risk cap + 50% NAV total risk cap
    nav = _num(gi.nav, positive=True)
    stocks = _num(gi.existing_stock_value)
    open_new = _num(gi.open_net_new_risk)
    cap_reasons: List[GateCheck] = []
    if open_new is None or open_new < 0:
        cap_reasons.append(GateCheck("risk_caps", False, CODE_OPEN_RISK_UNKNOWN, "Open net-new risk unknown."))
    if proposed is None or proposed < 0:
        cap_reasons.append(GateCheck("risk_caps", False, CODE_PROPOSED_RISK_UNKNOWN, "Proposed risk unknown."))
    if not cap_reasons:
        net_new_after = float(open_new) + float(proposed)
        ev.net_new_risk_capacity = max(0.0, cfg.net_new_risk_cap - float(open_new))
        if net_new_after > cfg.net_new_risk_cap + _EPS:
            cap_reasons.append(
                GateCheck(
                    "risk_caps",
                    False,
                    CODE_NET_NEW_RISK_CAP,
                    f"Net-new risk ${net_new_after:,.0f} exceeds ${cfg.net_new_risk_cap:,.0f} cap.",
                )
            )
        if nav is None:
            cap_reasons.append(GateCheck("risk_caps", False, CODE_NAV_UNKNOWN, "NAV unknown; fail-closed."))
        elif stocks is None or stocks < 0:
            cap_reasons.append(GateCheck("risk_caps", False, CODE_STOCKS_UNKNOWN, "Existing stock value unknown."))
        else:
            total_cap = cfg.max_total_risk_nav_pct * nav
            total_after = float(stocks) + net_new_after
            ev.total_risk_capacity = max(0.0, total_cap - float(stocks) - float(open_new))
            if total_after > total_cap + _EPS:
                cap_reasons.append(
                    GateCheck(
                        "risk_caps",
                        False,
                        CODE_TOTAL_RISK_CAP,
                        f"Total risk ${total_after:,.0f} exceeds {cfg.max_total_risk_nav_pct:.0%} NAV "
                        f"${total_cap:,.0f}.",
                    )
                )
    if cap_reasons:
        checks.extend(cap_reasons)
    else:
        checks.append(GateCheck("risk_caps", True, "", "Net-new-risk and total NAV risk caps satisfied."))

    if gi.request_orders:
        checks.append(GateCheck("read_only", False, CODE_ORDERS_DISABLED, "Order placement disabled (hard read-only)."))

    ev.checks = checks
    failed = [c for c in checks if not c.passed]
    ev.blocking_codes = [c.code for c in failed]
    ev.blocking_reasons = [c.message for c in failed]
    ev.allowed = not failed
    if ev.allowed:
        ev.mode = MODE_LIVE_ELIGIBLE if cfg.live_promotion_enabled else MODE_WATCHLIST
    else:
        ev.mode = MODE_PAPER
    return ev
