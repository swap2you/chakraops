# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""R53: Manual holdings vs broker snapshot reconcile (read-only; no auto-mutation)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from app.core.broker.models import BrokerSnapshot, EquityPosition

CLASS_MATCH = "MATCH"
CLASS_BROKER_ONLY = "BROKER_ONLY"
CLASS_MANUAL_ONLY = "MANUAL_ONLY"
CLASS_QUANTITY_MISMATCH = "QUANTITY_MISMATCH"
CLASS_COST_BASIS_MISMATCH = "COST_BASIS_MISMATCH"
CLASS_ORDER_HOLD_DIFFERENCE = "ORDER_HOLD_DIFFERENCE"

QTY_TOLERANCE = 1e-6
COST_TOLERANCE = 0.01


@dataclass
class ManualHolding:
    symbol: str
    shares: float
    avg_cost: Optional[float] = None
    source: str = "manual"


@dataclass
class ReconcileDiff:
    symbol: str
    classification: str
    broker_qty: Optional[float] = None
    manual_qty: Optional[float] = None
    broker_avg_cost: Optional[float] = None
    manual_avg_cost: Optional[float] = None
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ReconcileReport:
    account_alias: str
    status: str
    diffs: List[ReconcileDiff] = field(default_factory=list)
    match_count: int = 0
    review_count: int = 0
    actions: List[str] = field(default_factory=list)
    broker_symbols: List[str] = field(default_factory=list)
    manual_symbols: List[str] = field(default_factory=list)
    auto_mutation: bool = False
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "account_alias": self.account_alias,
            "status": self.status,
            "diffs": [d.to_dict() for d in self.diffs],
            "match_count": self.match_count,
            "review_count": self.review_count,
            "actions": list(self.actions),
            "broker_symbols": list(self.broker_symbols),
            "manual_symbols": list(self.manual_symbols),
            "auto_mutation": False,
            "message": self.message,
        }


def _norm_symbol(s: str) -> str:
    return (s or "").strip().upper()


def _qty_close(a: float, b: float) -> bool:
    return abs(float(a) - float(b)) <= QTY_TOLERANCE


def _cost_close(a: Optional[float], b: Optional[float]) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return abs(float(a) - float(b)) <= COST_TOLERANCE


def _broker_equity_map(positions: Sequence[EquityPosition]) -> Dict[str, EquityPosition]:
    out: Dict[str, EquityPosition] = {}
    cost_num: Dict[str, float] = {}
    cost_den: Dict[str, float] = {}
    for p in positions:
        sym = _norm_symbol(p.symbol)
        if not sym:
            continue
        existing = out.get(sym)
        qty = float(p.quantity or 0.0)
        if existing is None:
            out[sym] = EquityPosition(
                symbol=sym,
                quantity=qty,
                average_cost=p.average_cost,
                market_value=p.market_value,
                side=p.side,
                meta=dict(p.meta or {}),
            )
        else:
            existing.quantity = float(existing.quantity) + qty
            if p.market_value is not None:
                existing.market_value = (existing.market_value or 0.0) + float(p.market_value)
        if p.average_cost is not None and qty:
            cost_num[sym] = cost_num.get(sym, 0.0) + float(p.average_cost) * qty
            cost_den[sym] = cost_den.get(sym, 0.0) + qty
    for sym, pos in out.items():
        den = cost_den.get(sym)
        if den and den > 0:
            pos.average_cost = cost_num[sym] / den
    return out


def reconcile_manual_vs_broker(
    *,
    account_alias: str,
    snapshot: Optional[BrokerSnapshot],
    manual_holdings: Sequence[ManualHolding],
    open_order_symbols: Optional[Sequence[str]] = None,
) -> ReconcileReport:
    """Compare manual equity holdings to broker equities. Never mutates stores."""
    actions = [
        "Review diffs; broker becomes primary live source after operator validation.",
        "No auto-mutation — apply manual-to-broker cutover only via explicit operator action.",
        "Preserve unique historical journal data; do not delete journal rows from reconcile.",
    ]
    if snapshot is None:
        return ReconcileReport(
            account_alias=account_alias,
            status="NO_BROKER",
            message="No broker snapshot available — cannot reconcile.",
            actions=actions,
            manual_symbols=sorted({_norm_symbol(h.symbol) for h in manual_holdings if _norm_symbol(h.symbol)}),
        )

    broker_map = _broker_equity_map(snapshot.equity_positions or [])
    manual_map: Dict[str, ManualHolding] = {}
    for h in manual_holdings:
        sym = _norm_symbol(h.symbol)
        if not sym:
            continue
        if sym in manual_map:
            prev = manual_map[sym]
            combined_qty = float(prev.shares) + float(h.shares)
            avg = h.avg_cost if h.avg_cost is not None else prev.avg_cost
            manual_map[sym] = ManualHolding(symbol=sym, shares=combined_qty, avg_cost=avg, source=h.source)
        else:
            manual_map[sym] = ManualHolding(
                symbol=sym,
                shares=float(h.shares or 0),
                avg_cost=h.avg_cost,
                source=h.source or "manual",
            )

    symbols = sorted(set(broker_map) | set(manual_map))
    diffs: List[ReconcileDiff] = []
    match_count = 0
    order_syms = {_norm_symbol(s) for s in (open_order_symbols or []) if _norm_symbol(s)}

    for sym in symbols:
        b = broker_map.get(sym)
        m = manual_map.get(sym)
        if b is not None and m is None:
            diffs.append(
                ReconcileDiff(
                    symbol=sym,
                    classification=CLASS_BROKER_ONLY,
                    broker_qty=float(b.quantity),
                    broker_avg_cost=b.average_cost,
                    notes="Present in broker snapshot only.",
                )
            )
            continue
        if b is None and m is not None:
            diffs.append(
                ReconcileDiff(
                    symbol=sym,
                    classification=CLASS_MANUAL_ONLY,
                    manual_qty=float(m.shares),
                    manual_avg_cost=m.avg_cost,
                    notes="Present in manual holdings only.",
                )
            )
            continue
        assert b is not None and m is not None
        if not _qty_close(b.quantity, m.shares):
            diffs.append(
                ReconcileDiff(
                    symbol=sym,
                    classification=CLASS_QUANTITY_MISMATCH,
                    broker_qty=float(b.quantity),
                    manual_qty=float(m.shares),
                    broker_avg_cost=b.average_cost,
                    manual_avg_cost=m.avg_cost,
                    notes="Quantity differs between broker and manual.",
                )
            )
            continue
        if not _cost_close(b.average_cost, m.avg_cost):
            if b.average_cost is not None or m.avg_cost is not None:
                diffs.append(
                    ReconcileDiff(
                        symbol=sym,
                        classification=CLASS_COST_BASIS_MISMATCH,
                        broker_qty=float(b.quantity),
                        manual_qty=float(m.shares),
                        broker_avg_cost=b.average_cost,
                        manual_avg_cost=m.avg_cost,
                        notes="Cost basis differs (qty matches).",
                    )
                )
                continue
        if sym in order_syms:
            diffs.append(
                ReconcileDiff(
                    symbol=sym,
                    classification=CLASS_ORDER_HOLD_DIFFERENCE,
                    broker_qty=float(b.quantity),
                    manual_qty=float(m.shares),
                    broker_avg_cost=b.average_cost,
                    manual_avg_cost=m.avg_cost,
                    notes="Open broker order may affect held or reserved shares.",
                )
            )
            continue
        match_count += 1
        diffs.append(
            ReconcileDiff(
                symbol=sym,
                classification=CLASS_MATCH,
                broker_qty=float(b.quantity),
                manual_qty=float(m.shares),
                broker_avg_cost=b.average_cost,
                manual_avg_cost=m.avg_cost,
                notes="Match.",
            )
        )

    review_count = sum(1 for d in diffs if d.classification != CLASS_MATCH)
    if not symbols:
        status = "OK"
        message = "No equity symbols on either side — empty match."
    elif review_count == 0:
        status = "OK"
        message = f"All {match_count} symbol(s) MATCH. Broker is safe as primary live source after operator ack."
    else:
        status = "REVIEW"
        message = f"{review_count} diff(s) require operator review; {match_count} MATCH."

    return ReconcileReport(
        account_alias=account_alias,
        status=status,
        diffs=diffs,
        match_count=match_count,
        review_count=review_count,
        actions=actions,
        broker_symbols=sorted(broker_map.keys()),
        manual_symbols=sorted(manual_map.keys()),
        message=message,
    )


def load_manual_holdings_for_reconcile() -> List[ManualHolding]:
    """Load default-account manual holdings from holdings_db (read-only)."""
    try:
        from app.core.accounts import holdings_db
    except ImportError:
        return []
    holdings_db.init_db()
    rows = holdings_db.list_holdings()
    out: List[ManualHolding] = []
    for r in rows:
        out.append(
            ManualHolding(
                symbol=str(r.get("symbol") or ""),
                shares=float(r.get("shares") or 0),
                avg_cost=_opt_float(r.get("avg_cost")),
                source=str(r.get("source") or "manual"),
            )
        )
    return out


def _opt_float(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# reconcile.v2 — full read-only cash / holdings / open options / collateral
# ---------------------------------------------------------------------------

RECONCILE_SCHEMA_V2 = "reconcile.v2"
CASH_TOLERANCE = 0.01

CLASS_CASH_MATCH = "MATCH"
CLASS_CASH_MISMATCH = "MISMATCH"
CLASS_CASH_MISSING = "MISSING"
CLASS_CASH_MISSING_BOOK = "MISSING_BOOK"
CLASS_CASH_MISSING_BROKER = "MISSING_BROKER"

CLASS_OPTION_MATCH = "MATCH"
CLASS_OPTION_BROKER_ONLY = "BROKER_ONLY"
CLASS_OPTION_BOOK_ONLY = "BOOK_ONLY"
CLASS_OPTION_QTY_MISMATCH = "QUANTITY_MISMATCH"


@dataclass
class BookOptionPosition:
    """Internal open-option row. Compared to the broker snapshot; never sent to a broker."""

    symbol: str
    option_type: str
    strike: Optional[float] = None
    expiration: str = ""
    quantity: float = 0.0
    side: str = "short"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CashReconcileDiff:
    account_alias: str
    book_cash: Optional[float] = None
    broker_cash: Optional[float] = None
    book_buying_power: Optional[float] = None
    broker_buying_power: Optional[float] = None
    cash_delta: Optional[float] = None
    buying_power_delta: Optional[float] = None
    classification: str = CLASS_CASH_MISSING
    tolerance: float = CASH_TOLERANCE
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class OptionPositionDiff:
    account_alias: str
    symbol: str
    option_type: str
    classification: str
    strike: Optional[float] = None
    expiration: str = ""
    side: str = ""
    broker_qty: Optional[float] = None
    book_qty: Optional[float] = None
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CollateralReconcileSummary:
    account_alias: str
    cash_secured_required: float = 0.0
    broker_cash: Optional[float] = None
    buying_power: Optional[float] = None
    available_cash: Optional[float] = None
    shortfall: Optional[float] = None
    status: str = "UNKNOWN"
    open_short_put_contracts: float = 0.0
    open_option_contracts: int = 0
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FullReconcileReport:
    """Read-only reconcile.v2 receipt. Cannot place, cancel, or route orders."""

    account_alias: str
    status: str
    cash: CashReconcileDiff
    collateral: CollateralReconcileSummary
    schema_version: str = RECONCILE_SCHEMA_V2
    generated_at: str = ""
    holdings: List[ReconcileDiff] = field(default_factory=list)
    options: List[OptionPositionDiff] = field(default_factory=list)
    match_count: int = 0
    review_count: int = 0
    stale: bool = False
    errors: List[str] = field(default_factory=list)
    empty_broker_response: bool = False
    auto_mutation: bool = False
    trade_execution: bool = False
    broker_writes: bool = False
    manual_only: bool = True
    message: str = ""
    actions: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": RECONCILE_SCHEMA_V2,
            "account_alias": self.account_alias,
            "status": self.status,
            "generated_at": self.generated_at,
            "cash": self.cash.to_dict(),
            "holdings": [row.to_dict() for row in self.holdings],
            "options": [row.to_dict() for row in self.options],
            "collateral": self.collateral.to_dict(),
            "match_count": self.match_count,
            "review_count": self.review_count,
            "stale": bool(self.stale),
            "errors": list(self.errors),
            "empty_broker_response": bool(self.empty_broker_response),
            "auto_mutation": False,
            "trade_execution": False,
            "broker_writes": False,
            "manual_only": True,
            "message": self.message,
            "actions": list(self.actions),
        }


def book_account_id_for_alias(account_alias: str) -> str:
    """Map a broker alias to its book id. Roth never falls through to the default book."""
    alias = (account_alias or "").strip()
    if alias == "acct_individual":
        return "default"
    if not alias:
        raise ValueError("account_alias is required")
    return alias


def _pair_classification(book: Optional[float], broker: Optional[float], tolerance: float) -> str:
    if book is None and broker is None:
        return CLASS_CASH_MISSING
    if book is None:
        return CLASS_CASH_MISSING_BOOK
    if broker is None:
        return CLASS_CASH_MISSING_BROKER
    if abs(float(book) - float(broker)) <= tolerance:
        return CLASS_CASH_MATCH
    return CLASS_CASH_MISMATCH


def _cash_classification(cash_class: str, buying_power_class: str) -> str:
    rank = {
        CLASS_CASH_MISMATCH: 5,
        CLASS_CASH_MISSING_BROKER: 4,
        CLASS_CASH_MISSING_BOOK: 3,
        CLASS_CASH_MISSING: 2,
        CLASS_CASH_MATCH: 1,
    }
    # Unknown buying power does not fail a matched cash figure.
    if cash_class == CLASS_CASH_MATCH and buying_power_class in {CLASS_CASH_MISSING, CLASS_CASH_MISSING_BOOK, CLASS_CASH_MISSING_BROKER}:
        return CLASS_CASH_MATCH
    if buying_power_class == CLASS_CASH_MATCH and cash_class in {CLASS_CASH_MISSING, CLASS_CASH_MISSING_BOOK, CLASS_CASH_MISSING_BROKER}:
        return cash_class
    return cash_class if rank[cash_class] >= rank[buying_power_class] else buying_power_class


def _option_identity(symbol: str, option_type: str, strike: Optional[float], expiration: str, side: str) -> tuple:
    strike_key = None if strike is None else round(float(strike), 4)
    return (
        _norm_symbol(symbol),
        (option_type or "").strip().lower(),
        strike_key,
        (expiration or "")[:10],
        (side or "").strip().lower(),
    )


def _as_book_option(row: Any) -> Optional[BookOptionPosition]:
    if isinstance(row, BookOptionPosition):
        return row
    if hasattr(row, "symbol") and hasattr(row, "option_type"):
        return BookOptionPosition(
            symbol=str(getattr(row, "symbol") or ""),
            option_type=str(getattr(row, "option_type") or ""),
            strike=_opt_float(getattr(row, "strike", None)),
            expiration=str(getattr(row, "expiration") or ""),
            quantity=float(getattr(row, "quantity") or 0.0),
            side=str(getattr(row, "side") or ""),
        )
    if isinstance(row, dict):
        return BookOptionPosition(
            symbol=str(row.get("symbol") or ""),
            option_type=str(row.get("option_type") or row.get("right") or ""),
            strike=_opt_float(row.get("strike")),
            expiration=str(row.get("expiration") or row.get("expiry") or ""),
            quantity=float(row.get("quantity") or row.get("contracts") or 0.0),
            side=str(row.get("side") or ""),
        )
    return None


def _is_short_put(option_type: str, side: str, quantity: float) -> bool:
    kind = (option_type or "").strip().lower()
    if kind not in {"put", "p"}:
        return False
    if (side or "").strip().lower() in {"short", "sell", "credit"}:
        return quantity != 0
    return quantity < 0


def _snapshot_is_empty_broker(snapshot: Optional[BrokerSnapshot]) -> bool:
    if snapshot is None:
        return True
    no_positions = not snapshot.equity_positions and not snapshot.option_positions
    balances = snapshot.balances
    blank = (
        balances.cash is None
        and balances.buying_power is None
        and balances.equity is None
        and balances.market_value is None
    )
    if snapshot.errors and blank and no_positions:
        return True
    if balances.looks_like_zero_wipe() and no_positions:
        return True
    return False


def _manual_only_diffs(manual_holdings: Sequence[ManualHolding]) -> List[ReconcileDiff]:
    diffs: List[ReconcileDiff] = []
    for holding in manual_holdings:
        sym = _norm_symbol(holding.symbol)
        if not sym:
            continue
        diffs.append(
            ReconcileDiff(
                symbol=sym,
                classification=CLASS_MANUAL_ONLY,
                manual_qty=float(holding.shares or 0.0),
                manual_avg_cost=holding.avg_cost,
                notes="Broker snapshot missing.",
            )
        )
    return diffs


def reconcile_cash(
    *,
    account_alias: str,
    book_cash: Optional[float],
    broker_cash: Optional[float],
    book_buying_power: Optional[float] = None,
    broker_buying_power: Optional[float] = None,
    tolerance: float = CASH_TOLERANCE,
) -> CashReconcileDiff:
    cash_class = _pair_classification(book_cash, broker_cash, tolerance)
    bp_class = _pair_classification(book_buying_power, broker_buying_power, tolerance)
    cash_delta = None if book_cash is None or broker_cash is None else float(broker_cash) - float(book_cash)
    bp_delta = (
        None
        if book_buying_power is None or broker_buying_power is None
        else float(broker_buying_power) - float(book_buying_power)
    )
    return CashReconcileDiff(
        account_alias=account_alias,
        book_cash=book_cash,
        broker_cash=broker_cash,
        book_buying_power=book_buying_power,
        broker_buying_power=broker_buying_power,
        cash_delta=cash_delta,
        buying_power_delta=bp_delta,
        classification=_cash_classification(cash_class, bp_class),
        tolerance=tolerance,
        notes="broker_cash - book_cash",
    )


def reconcile_option_positions(
    *,
    account_alias: str,
    broker_options: Sequence[Any],
    book_options: Sequence[Any],
) -> List[OptionPositionDiff]:
    broker_map: Dict[tuple, Dict[str, Any]] = {}
    book_map: Dict[tuple, Dict[str, Any]] = {}

    def _accumulate(target: Dict[tuple, Dict[str, Any]], row: Any, *, from_broker: bool) -> None:
        parsed = row if from_broker and hasattr(row, "symbol") and not isinstance(row, BookOptionPosition) else _as_book_option(row)
        if from_broker and hasattr(row, "symbol") and not isinstance(row, dict):
            symbol = str(getattr(row, "symbol") or "")
            option_type = str(getattr(row, "option_type") or "")
            strike = _opt_float(getattr(row, "strike", None))
            expiration = str(getattr(row, "expiration") or "")
            quantity = float(getattr(row, "quantity") or 0.0)
            side = str(getattr(row, "side") or "")
        else:
            book = parsed
            if book is None:
                return
            symbol, option_type, strike = book.symbol, book.option_type, book.strike
            expiration, quantity, side = book.expiration, float(book.quantity or 0.0), book.side
        key = _option_identity(symbol, option_type, strike, expiration, side)
        if not key[0]:
            return
        current = target.get(key)
        if current is None:
            target[key] = {
                "symbol": key[0],
                "option_type": key[1],
                "strike": key[2],
                "expiration": key[3],
                "side": key[4],
                "quantity": quantity,
            }
        else:
            current["quantity"] = float(current["quantity"]) + quantity

    for row in broker_options or []:
        _accumulate(broker_map, row, from_broker=True)
    for row in book_options or []:
        _accumulate(book_map, row, from_broker=False)

    diffs: List[OptionPositionDiff] = []
    keys = set(broker_map) | set(book_map)

    def _sort_key(item: tuple) -> tuple:
        return tuple("" if part is None else part for part in item)

    for key in sorted(keys, key=_sort_key):
        broker = broker_map.get(key)
        book = book_map.get(key)
        sample = broker or book or {}
        if broker is not None and book is None:
            classification = CLASS_OPTION_BROKER_ONLY
            notes = "Open option is on the broker snapshot only."
        elif broker is None and book is not None:
            classification = CLASS_OPTION_BOOK_ONLY
            notes = "Open option is on the book only."
        else:
            bq = float((broker or {}).get("quantity") or 0.0)
            mq = float((book or {}).get("quantity") or 0.0)
            if _qty_close(bq, mq):
                classification = CLASS_OPTION_MATCH
                notes = "Match."
            else:
                classification = CLASS_OPTION_QTY_MISMATCH
                notes = "Open-option quantity differs."
        diffs.append(
            OptionPositionDiff(
                account_alias=account_alias,
                symbol=str(sample.get("symbol") or ""),
                option_type=str(sample.get("option_type") or ""),
                strike=sample.get("strike"),
                expiration=str(sample.get("expiration") or ""),
                side=str(sample.get("side") or ""),
                classification=classification,
                broker_qty=None if broker is None else float(broker["quantity"]),
                book_qty=None if book is None else float(book["quantity"]),
                notes=notes,
            )
        )
    return diffs


def summarize_collateral(
    *,
    account_alias: str,
    broker_options: Sequence[Any],
    broker_cash: Optional[float],
    buying_power: Optional[float],
) -> CollateralReconcileSummary:
    required = 0.0
    short_puts = 0.0
    open_contracts = 0
    for row in broker_options or []:
        option_type = str(getattr(row, "option_type", None) or (row.get("option_type") if isinstance(row, dict) else "") or "")
        side = str(getattr(row, "side", None) or (row.get("side") if isinstance(row, dict) else "") or "")
        quantity = float(getattr(row, "quantity", None) or (row.get("quantity") if isinstance(row, dict) else 0.0) or 0.0)
        strike = _opt_float(getattr(row, "strike", None) if not isinstance(row, dict) else row.get("strike"))
        open_contracts += 1
        if not _is_short_put(option_type, side, quantity):
            continue
        contracts = abs(quantity)
        short_puts += contracts
        if strike is not None:
            required += contracts * float(strike) * 100.0
    if broker_cash is None:
        status = "UNKNOWN"
        shortfall = None
        available = None
        notes = "Broker cash is missing; collateral is not trusted."
    else:
        available = float(broker_cash)
        shortfall = max(0.0, required - available)
        status = "SHORTFALL" if shortfall > CASH_TOLERANCE else "OK"
        notes = "Cash-secured requirement uses broker short puts only."
    return CollateralReconcileSummary(
        account_alias=account_alias,
        cash_secured_required=required,
        broker_cash=broker_cash,
        buying_power=buying_power,
        available_cash=available,
        shortfall=shortfall,
        status=status,
        open_short_put_contracts=short_puts,
        open_option_contracts=open_contracts,
        notes=notes,
    )


def reconcile_full(
    *,
    account_alias: str,
    snapshot: Optional[BrokerSnapshot],
    book_cash: Optional[float],
    book_buying_power: Optional[float] = None,
    manual_holdings: Sequence[ManualHolding] = (),
    book_options: Sequence[Any] = (),
) -> FullReconcileReport:
    """Compare one account's book to that account's broker snapshot. No broker writes."""
    from app.core.broker.models import utc_now_iso

    alias = (account_alias or "").strip()
    if alias == "acct_ira_roth" and book_account_id_for_alias(alias) == "default":
        raise RuntimeError("acct_ira_roth must not read the default book")

    empty_broker = _snapshot_is_empty_broker(snapshot)
    errors = list(snapshot.errors) if snapshot is not None else ["NO_BROKER_SNAPSHOT"]
    broker_options = list(snapshot.option_positions) if snapshot is not None else []
    broker_cash = snapshot.balances.cash if snapshot is not None else None
    broker_bp = snapshot.balances.buying_power if snapshot is not None else None

    cash = reconcile_cash(
        account_alias=alias,
        book_cash=book_cash,
        broker_cash=broker_cash,
        book_buying_power=book_buying_power,
        broker_buying_power=broker_bp,
    )
    if snapshot is None:
        holdings = _manual_only_diffs(manual_holdings)
    else:
        equity_report = reconcile_manual_vs_broker(
            account_alias=alias,
            snapshot=snapshot,
            manual_holdings=manual_holdings,
        )
        holdings = list(equity_report.diffs)
    options = reconcile_option_positions(
        account_alias=alias,
        broker_options=broker_options,
        book_options=book_options,
    )
    collateral = summarize_collateral(
        account_alias=alias,
        broker_options=broker_options,
        broker_cash=broker_cash,
        buying_power=broker_bp,
    )

    review_rows = 0
    match_rows = 0
    if cash.classification == CLASS_CASH_MATCH:
        match_rows += 1
    else:
        review_rows += 1
    for row in holdings:
        if row.classification == CLASS_MATCH:
            match_rows += 1
        else:
            review_rows += 1
    for row in options:
        if row.classification == CLASS_OPTION_MATCH:
            match_rows += 1
        else:
            review_rows += 1
    if collateral.status == "OK":
        match_rows += 1
    else:
        review_rows += 1

    stale = bool(snapshot.stale) if snapshot is not None else True
    if snapshot is None:
        status = "MISSING"
    elif empty_broker:
        status = "ERROR"
    elif stale:
        status = "STALE"
    elif review_rows:
        status = "REVIEW"
    else:
        status = "OK"

    if status == "OK":
        message = "Cash, holdings, open options, and collateral match."
    elif status == "MISSING":
        message = "Broker snapshot missing. Sizing stays closed."
    elif status == "ERROR":
        message = "Broker response was empty or errored. Stored state was not treated as current."
    elif status == "STALE":
        message = "Broker snapshot is stale. Sizing stays closed."
    else:
        message = "Reconciliation diffs require operator review. No broker mutation was performed."

    return FullReconcileReport(
        account_alias=alias,
        status=status,
        generated_at=utc_now_iso(),
        cash=cash,
        holdings=holdings,
        options=options,
        collateral=collateral,
        match_count=match_rows,
        review_count=review_rows,
        stale=stale or status in {"STALE", "MISSING", "ERROR"},
        errors=errors,
        empty_broker_response=empty_broker,
        message=message,
        actions=["READ_ONLY", "NO_BROKER_WRITES", "NO_ORDER_ROUTING"],
    )


def load_book_state(account_alias: str) -> Dict[str, Any]:
    """Read cash and holdings for this alias only. Roth never reads the default book."""
    from app.core.accounts import holdings_db

    alias = (account_alias or "").strip()
    aid = book_account_id_for_alias(alias)
    if alias == "acct_ira_roth" and aid == "default":
        raise RuntimeError("acct_ira_roth must not read the default book")
    summary = holdings_db.get_account_summary(aid)
    present = bool(summary.get("balances_present"))
    if aid == "default":
        rows = holdings_db.list_holdings() or []
        holdings = [
            ManualHolding(
                symbol=str(row.get("symbol") or ""),
                shares=float(row.get("shares") or 0),
                avg_cost=_opt_float(row.get("avg_cost")),
                source=str(row.get("source") or "manual"),
            )
            for row in rows
            if isinstance(row, dict)
        ]
    else:
        shares = holdings_db.get_total_shares_for_evaluation(aid) or {}
        holdings = [
            ManualHolding(symbol=str(sym), shares=float(qty or 0), avg_cost=None, source=aid)
            for sym, qty in sorted(shares.items())
        ]
    return {
        "account_alias": alias,
        "book_account_id": aid,
        "book_cash": _opt_float(summary.get("cash")) if present else None,
        "book_buying_power": _opt_float(summary.get("buying_power")) if present else None,
        "holdings": holdings,
        "options": [],
    }


def build_full_reconcile_for_alias(account_alias: str) -> FullReconcileReport:
    """Build a v2 report from the stored snapshot and the isolated book. Read-only."""
    from app.core.broker.snapshot_store import load_snapshot

    alias = (account_alias or "").strip()
    book = load_book_state(alias)
    return reconcile_full(
        account_alias=alias,
        snapshot=load_snapshot(alias),
        book_cash=book["book_cash"],
        book_buying_power=book["book_buying_power"],
        manual_holdings=book["holdings"],
        book_options=book["options"],
    )
