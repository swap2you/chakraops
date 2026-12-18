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
    paper_only: bool = True  # PR F is PAPER / WATCHLIST; badge is always shown while True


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
    for name, val in (("Limit price", t.limit_price), ("Collateral", t.collateral), ("Strike", t.strike)):
        if val is not None:
            v = _finite(val)
            if v is None or v < 0 or (name != "Collateral" and v == 0):
                issues.append(f"{name} invalid")
    return issues


def _strike_text(t: RobinhoodTicket) -> str:
    if t.instrument == "shares":
        return "Shares (no strike)"
    sv = _finite(t.strike)
    if sv is None or sv <= 0:
        return "N/A"
    base = f"${t.strike:,.2f} {(t.option_type or '').upper()}".strip()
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
    legs = "spread / condor legs" if t.instrument == "spread" else f"**{_strike_text(t)}**"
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

    lines += ["", "**📱 Robinhood App Steps**"]
    if action in {"HOLD", "BLOCKED"} or field_issues or (not gates_pass and action in _ENTRY_ACTIONS):
        lines.append("- Do nothing yet — watchlist only")
    else:
        lines += [f"- {s}" for s in robinhood_app_steps(t)]

    lines += ["", "🔒 Manual only · broker read-only · $0 margin"]
    return "\n".join(lines)
