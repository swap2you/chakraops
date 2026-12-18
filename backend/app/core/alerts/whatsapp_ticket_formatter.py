# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR F: WhatsApp tap-to-trade Robinhood ticket formatter (formats only; sends nothing).

Renders concise, dyslexia-friendly alerts (bold headers, blank lines, bullets)
with exact Robinhood ticket fields. Whenever gates block live entry, or the
action is not a gated entry, the card carries the explicit
``PAPER / WATCHLIST — $0 LIVE ORDERS`` badge.

Privacy: callers pass ticket fields only; the formatter never reads account
snapshots, balances, or account numbers. Brokers stay hard read-only.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, List, Optional

PAPER_BADGE = "PAPER / WATCHLIST — $0 LIVE ORDERS"
GROUP_HEADER = "📈ChakraOps 💲🪙"

_ACTION_EMOJI = {
    "BUY": "🟢",
    "ADD": "🔵",
    "TRIM": "🟠",
    "SELL": "🔴",
    "HOLD": "⚪",
    "BLOCKED": "⛔",
}
_VALID_ACTIONS = frozenset(_ACTION_EMOJI)
_ENTRY_ACTIONS = frozenset({"BUY", "ADD"})


@dataclass
class RobinhoodTicket:
    ticker: str
    action: str
    strategy: str
    instrument: str = "option"  # "option" | "shares" | "spread"
    option_type: Optional[str] = None  # "PUT" | "CALL"
    order_side: Optional[str] = None  # e.g. "Sell to open"
    strike: Optional[float] = None
    long_strike: Optional[float] = None
    expiration: Optional[str] = None
    quantity: Optional[int] = None
    limit_price: Optional[float] = None
    collateral: Optional[float] = None
    invalidation: str = ""
    why: str = ""
    gate_allowed: Optional[bool] = None
    gate_mode: Optional[str] = None
    blocking_reasons: List[str] = field(default_factory=list)
    data_fresh: Optional[bool] = None
    paper_only: bool = True  # PR F/G is PAPER / WATCHLIST; badge is always shown while True
    # PR G: multi-leg & live ORATS payoff fields (optional for backward compatibility)
    call_short_strike: Optional[float] = None
    call_long_strike: Optional[float] = None
    max_loss: Optional[float] = None
    max_profit: Optional[float] = None
    dte: Optional[int] = None
    short_delta: Optional[float] = None
    data_timestamp_utc: Optional[str] = None


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _money(value: Optional[float]) -> str:
    v = _finite(value)
    if v is None or v < 0:
        return "N/A"
    return f"${v:,.2f}"


def _qty_text(value: Any) -> str:
    v = _finite(value)
    if v is None or v <= 0 or v != int(v):
        return "N/A"
    return str(int(v))


def ticket_field_issues(t: RobinhoodTicket) -> List[str]:
    """Return reasons the ticket cannot be acted on (fail-closed); empty list = fields OK."""
    issues: List[str] = []
    if not str(t.invalidation or "").strip():
        issues.append("Invalidation missing")
    q = _finite(t.quantity)
    if t.quantity is not None and (q is None or q <= 0 or q != int(q)):
        issues.append("Quantity invalid")
    for name, val in (
        ("Limit price", t.limit_price),
        ("Collateral", t.collateral),
        ("Strike", t.strike),
        ("Max loss", t.max_loss),
    ):
        if val is not None:
            v = _finite(val)
            if v is None or v < 0 or (name not in {"Collateral", "Max loss"} and v == 0):
                issues.append(f"{name} invalid")
    if t.instrument == "iron_condor":
        ic_legs = (t.strike, t.long_strike, t.call_short_strike, t.call_long_strike)
        if any(_finite(x) is None or float(x) <= 0 for x in ic_legs):
            issues.append("Iron condor legs incomplete")
    return issues


def _strike_text(t: RobinhoodTicket) -> str:
    if t.instrument == "shares":
        return "Shares (no strike)"
    sv = _finite(t.strike)
    if sv is None or sv <= 0:
        return "N/A"
    base = f"${t.strike:,.2f} {(t.option_type or '').upper()}".strip()
    if t.instrument == "iron_condor":
        if any(_finite(x) is None or float(x) <= 0 for x in (t.strike, t.long_strike, t.call_short_strike, t.call_long_strike)):
            return "N/A"
        return (
            f"Put ${t.strike:,.2f}/${t.long_strike:,.2f} · "
            f"Call ${t.call_short_strike:,.2f}/${t.call_long_strike:,.2f} IRON CONDOR"
        )
    if t.long_strike is not None:
        base = f"${t.strike:,.2f} / ${t.long_strike:,.2f} {(t.option_type or '').upper()}".strip()
    return base


def robinhood_app_steps(t: RobinhoodTicket) -> List[str]:
    """Exact manual tap sequence in the Robinhood app (advisory; nothing is routed)."""
    ticker = (t.ticker or "TICKER").upper()
    side = t.order_side or {"BUY": "Buy", "ADD": "Buy", "TRIM": "Sell", "SELL": "Sell"}.get(
        (t.action or "").upper(), "Review"
    )
    qty = _qty_text(t.quantity)
    if t.instrument == "shares":
        return [
            f"Open Robinhood → search **{ticker}**",
            f"Tap **Trade** → **{side}**",
            f"Order type: **Limit** · Qty **{qty}** shares · Limit **{_money(t.limit_price)}**",
            "Review the ticket → confirm manually (or skip)",
        ]
    legs = "spread / condor legs" if t.instrument in {"spread", "iron_condor"} else f"**{_strike_text(t)}**"
    return [
        f"Open Robinhood → search **{ticker}** → **Trade** → **Trade Options**",
        f"Pick expiry **{t.expiration or 'N/A'}** → select {legs}",
        f"Choose **{side}** · Qty **{qty}** · Order type **Limit** · Limit **{_money(t.limit_price)}**",
        "Review the ticket → confirm manually (or skip)",
    ]


def format_whatsapp_ticket(t: RobinhoodTicket) -> str:
    """Render one WhatsApp alert card. Never sends; returns text only."""
    action = (t.action or "").strip().upper()
    if action not in _VALID_ACTIONS:
        action = "BLOCKED"
    ticker = (t.ticker or "UNKNOWN").strip().upper()
    emoji = _ACTION_EMOJI[action]

    gates_pass = t.gate_allowed is True and t.data_fresh is True
    field_issues = ticket_field_issues(t)
    # Fail-closed: the PAPER badge is always shown while paper_only (default) — a caller-supplied
    # LIVE_ELIGIBLE mode can never remove it. data_fresh must be explicitly True.
    live_badge_needed = (
        bool(t.paper_only)
        or (not gates_pass)
        or bool(field_issues)
        or action not in _ENTRY_ACTIONS
        or (t.gate_mode or "").upper() != "LIVE_ELIGIBLE"
    )

    lines: List[str] = [GROUP_HEADER, "", f"**{emoji} {action} · {ticker}**", ""]
    if live_badge_needed:
        lines += [f"🏷️ **{PAPER_BADGE}**", ""]

    lines += [
        "**🎫 Robinhood Ticket**",
        f"- **Ticker:** {ticker}",
        f"- **Action:** {action}" + (f" ({t.order_side})" if t.order_side else ""),
        f"- **Strategy:** {t.strategy or 'N/A'}",
        f"- **Strike / Exp / Qty:** {_strike_text(t)} / {t.expiration or 'N/A'} / "
        f"{t.quantity if t.quantity is not None else 'N/A'}",
        f"- **Limit Price:** {_money(t.limit_price)}",
        f"- **Collateral:** {_money(t.collateral)}",
    ]
    if t.max_loss is not None:
        lines.append(f"- **Max Loss:** {_money(t.max_loss)}")
    if t.dte is not None:
        delta_txt = f" · |Δ| {abs(float(t.short_delta)):.2f}" if _finite(t.short_delta) is not None else ""
        lines.append(f"- **DTE / Delta:** {t.dte} DTE{delta_txt}")
    lines += [
        "",
        "**🛡️ Gate Status**",
    ]
    if t.gate_allowed is True:
        lines.append(f"- ✅ Gates pass · mode {t.gate_mode or 'WATCHLIST'}")
    elif t.gate_allowed is False:
        lines.append(f"- ⛔ Gates block new entries · mode {t.gate_mode or 'PAPER'}")
    else:
        lines.append("- ⛔ Gate status unknown · fail-closed")
    if t.data_fresh is False:
        lines.append("- ⛔ Market data stale · fail-closed")
    for reason in t.blocking_reasons[:6]:
        lines.append(f"- • {reason}")

    lines += ["", "**🛑 Invalidation**", f"- {t.invalidation.strip() if str(t.invalidation or '').strip() else 'Not specified → do not act'}"]
    for issue in field_issues:
        if issue != "Invalidation missing":
            lines.append(f"- ⛔ {issue} → do not act")
    if t.why:
        lines += ["", "**💡 Why**", f"- {t.why}"]
    if t.instrument in {"option", "spread", "iron_condor"}:
        lines += [
            "",
            "**🎯 Management Plan (Round 4/5)**",
            "- Quick partial: **20–30%** profit · Standard take: **50%** profit · Time: **21 DTE** · Stop: **2× credit**",
        ]

    lines += ["", "**📱 Robinhood App Steps**"]
    if action in {"HOLD", "BLOCKED"} or field_issues or (not gates_pass and action in _ENTRY_ACTIONS):
        lines.append("- Do nothing yet — watchlist only")
    else:
        lines += [f"- {s}" for s in robinhood_app_steps(t)]

    lines += ["", "🔒 Manual only · broker read-only · $0 margin"]
    return "\n".join(lines)


def build_ticket_from_bridged_signal(
    bridged: Any,
    contract: Any = None,
    *,
    why: str = "",
    invalidation: str = "",
    paper_only: bool = True,
) -> RobinhoodTicket:
    """Populate a RobinhoodTicket from a BridgedSignal + SelectedOptionContract.

    Replaces N/A placeholders with live/cached ORATS strike, expiry, quantity,
    limit price, collateral, and max-loss math whenever freshness passes.
    Fails closed (data_fresh=False, paper_only=True) if contract data is stale/unavailable.
    """
    sig = bridged.signal
    gates = bridged.gates
    c = contract if contract is not None else getattr(bridged, "selected_contract", None)
    c_ok = bool(c is not None and getattr(c, "available", False) and getattr(c, "data_fresh", False))
    data_fresh = bool(getattr(c, "data_fresh", False)) if c is not None else False
    eff_paper_only = bool(paper_only or (c is not None and getattr(c, "paper_only", True)) or (not c_ok))
    blocking = list(getattr(gates, "blocking_codes", []) or [])
    for rc in getattr(sig, "reason_codes", []) or []:
        if rc not in blocking and sig.action in {"HOLD", "BLOCKED"}:
            blocking.append(rc)
    if c is not None:
        for rc in getattr(c, "reason_codes", []) or []:
            if rc not in blocking:
                blocking.append(rc)

    inv_text = invalidation.strip() or getattr(sig, "invalidation_rule", "") or ""
    why_text = why.strip() or ("; ".join(getattr(sig, "reasons", [])[:2]))
    return RobinhoodTicket(
        ticker=sig.symbol,
        action=sig.action,
        strategy=getattr(bridged, "strategy_track05_id", sig.strategy_id),
        instrument=getattr(c, "instrument", "option") if c_ok else "option",
        option_type=getattr(c, "option_type", None) if c_ok else None,
        order_side=getattr(c, "order_side", "Sell to open") if c_ok else None,
        strike=getattr(c, "short_strike", None) if c_ok else None,
        long_strike=getattr(c, "long_strike", None) if c_ok else None,
        call_short_strike=getattr(c, "call_short_strike", None) if c_ok else None,
        call_long_strike=getattr(c, "call_long_strike", None) if c_ok else None,
        expiration=getattr(c, "expiration", None) if c_ok else None,
        quantity=getattr(c, "quantity", None) if c_ok else None,
        limit_price=getattr(c, "limit_price", None) if c_ok else None,
        collateral=getattr(c, "collateral", None) if c_ok else None,
        max_loss=getattr(c, "max_loss", None) if c_ok else None,
        max_profit=getattr(c, "max_profit", None) if c_ok else None,
        dte=getattr(c, "dte", None) if c_ok else None,
        short_delta=getattr(c, "short_delta", None) if c_ok else None,
        data_timestamp_utc=getattr(c, "data_timestamp_utc", None) if c is not None else None,
        invalidation=inv_text,
        why=why_text,
        gate_allowed=bool(getattr(gates, "allowed", False) and (sig.gates_allowed is True)),
        gate_mode=getattr(gates, "mode", None),
        blocking_reasons=blocking,
        data_fresh=data_fresh,
        paper_only=eff_paper_only,
    )
