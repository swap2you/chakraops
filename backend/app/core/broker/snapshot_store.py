# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""R52 last-good broker snapshot store (SQLite + JSON under data/).

Fail-closed: never replace a good snapshot with zeros / empty wipe on failure.
On sync failure, keep last-good and mark stale.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from app.core.broker.models import BrokerSnapshot, utc_now_iso

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_OVERRIDE_DIR: Optional[Path] = None


def set_snapshot_store_dir(path: Path) -> None:
    global _OVERRIDE_DIR
    _OVERRIDE_DIR = Path(path).resolve()
    _OVERRIDE_DIR.mkdir(parents=True, exist_ok=True)


def reset_snapshot_store_dir() -> None:
    global _OVERRIDE_DIR
    _OVERRIDE_DIR = None


def _store_dir() -> Path:
    if _OVERRIDE_DIR is not None:
        d = _OVERRIDE_DIR
        d.mkdir(parents=True, exist_ok=True)
        return d
    data_dir_env = os.environ.get("DATA_DIR")
    if data_dir_env:
        base = Path(data_dir_env).resolve()
    else:
        base = Path(__file__).resolve().parents[3] / "data"
    d = base / "broker_snapshots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _db_path() -> Path:
    return _store_dir() / "broker_snapshots_r52.db"


def _safe_alias(account_alias: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in account_alias)


def _json_path(account_alias: str) -> Path:
    return _store_dir() / f"snapshot_{_safe_alias(account_alias)}.json"


def _reconcile_json_path(account_alias: str) -> Path:
    return _store_dir() / f"reconcile_{_safe_alias(account_alias)}.json"


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path()), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_snapshot_store() -> None:
    sql = """
    CREATE TABLE IF NOT EXISTS broker_snapshots (
        account_alias TEXT PRIMARY KEY,
        fetched_at TEXT NOT NULL,
        stale INTEGER NOT NULL DEFAULT 0,
        payload_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS reconcile_receipts (
        account_alias TEXT PRIMARY KEY,
        generated_at TEXT NOT NULL,
        status TEXT NOT NULL,
        stale INTEGER NOT NULL DEFAULT 0,
        payload_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """
    with _LOCK:
        c = _conn()
        try:
            c.executescript(sql)
            c.commit()
        finally:
            c.close()


def load_snapshot(account_alias: str) -> Optional[BrokerSnapshot]:
    init_snapshot_store()
    alias = (account_alias or "").strip()
    with _LOCK:
        c = _conn()
        try:
            row = c.execute(
                "SELECT payload_json FROM broker_snapshots WHERE account_alias=?",
                (alias,),
            ).fetchone()
            if row:
                return BrokerSnapshot.from_dict(json.loads(row["payload_json"]))
        finally:
            c.close()
    # JSON fallback
    path = _json_path(alias)
    if path.is_file():
        try:
            return BrokerSnapshot.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            return None
    return None


def save_snapshot(snapshot: BrokerSnapshot, *, allow_zero_wipe: bool = False) -> Dict[str, Any]:
    """Persist snapshot. Rejects suspicious all-zero wipe over a prior non-zero good snapshot."""
    init_snapshot_store()
    alias = snapshot.account_alias
    existing = load_snapshot(alias)

    if existing and not allow_zero_wipe and _is_zero_wipe(snapshot) and not _is_zero_wipe(existing):
        logger.warning(
            "Refusing to replace last-good snapshot with zeros alias=%s",
            alias,
        )
        marked = BrokerSnapshot.from_dict(existing.to_dict())
        marked.stale = True
        marked.freshness = "stale"
        if "zero_wipe_rejected" not in marked.errors:
            marked.errors = list(marked.errors) + ["zero_wipe_rejected"]
        _write(marked)
        return {
            "saved": False,
            "reason": "zero_wipe_rejected",
            "stale": True,
            "account_alias": alias,
        }

    if snapshot.errors and existing and _is_empty_failure(snapshot) and not _is_empty_failure(existing):
        # Failure payload: keep last good, mark stale.
        marked = BrokerSnapshot.from_dict(existing.to_dict())
        marked.stale = True
        marked.freshness = "stale"
        for err in snapshot.errors:
            if err not in marked.errors:
                marked.errors = list(marked.errors) + [err]
        _write(marked)
        return {
            "saved": False,
            "reason": "sync_failure_kept_last_good",
            "stale": True,
            "account_alias": alias,
        }

    _write(snapshot)
    return {"saved": True, "stale": bool(snapshot.stale), "account_alias": alias}


def mark_stale(account_alias: str, *, error: Optional[str] = None) -> Optional[BrokerSnapshot]:
    snap = load_snapshot(account_alias)
    if not snap:
        return None
    snap.stale = True
    snap.freshness = "stale"
    if error and error not in snap.errors:
        snap.errors = list(snap.errors) + [error]
    _write(snap)
    return snap


def persist_sync_result(account_alias: str, snapshot: Optional[BrokerSnapshot], *, failed: bool = False) -> Dict[str, Any]:
    """High-level helper used by API/provider: on failure keep last-good and mark stale."""
    if failed or snapshot is None:
        existing = mark_stale(account_alias, error="sync_failed")
        return {
            "saved": False,
            "reason": "sync_failed",
            "stale": True,
            "has_last_good": existing is not None,
            "account_alias": account_alias,
            "snapshot": existing.masked_for_api() if existing else None,
        }
    return save_snapshot(snapshot)


def _write(snapshot: BrokerSnapshot) -> None:
    init_snapshot_store()
    payload = snapshot.to_dict()
    # Ensure no full account numbers in persisted JSON.
    blob = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    now = utc_now_iso()
    with _LOCK:
        c = _conn()
        try:
            c.execute(
                """
                INSERT INTO broker_snapshots (account_alias, fetched_at, stale, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(account_alias) DO UPDATE SET
                    fetched_at=excluded.fetched_at,
                    stale=excluded.stale,
                    payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at
                """,
                (
                    snapshot.account_alias,
                    snapshot.fetched_at or now,
                    1 if snapshot.stale else 0,
                    blob,
                    now,
                ),
            )
            c.commit()
        finally:
            c.close()
        try:
            from app.core.io.atomic import atomic_write_json

            atomic_write_json(_json_path(snapshot.account_alias), payload, indent=2)
        except OSError as exc:
            logger.warning("JSON snapshot write failed: %s", type(exc).__name__)


def _is_zero_wipe(snapshot: BrokerSnapshot) -> bool:
    if not snapshot.balances.looks_like_zero_wipe():
        return False
    return not snapshot.equity_positions and not snapshot.option_positions


def load_reconcile_receipt(account_alias: str) -> Optional[Dict[str, Any]]:
    """Return the stored read-only reconcile receipt for this alias only."""
    init_snapshot_store()
    alias = (account_alias or "").strip()
    if not alias:
        return None
    with _LOCK:
        c = _conn()
        try:
            row = c.execute(
                "SELECT payload_json FROM reconcile_receipts WHERE account_alias=?",
                (alias,),
            ).fetchone()
            if row:
                payload = json.loads(row["payload_json"])
                if str(payload.get("account_alias") or "") == alias:
                    return payload
        finally:
            c.close()
    path = _reconcile_json_path(alias)
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if str(payload.get("account_alias") or "") == alias:
            return payload
    return None


def save_reconcile_receipt(report: Any, *, allow_empty_overwrite: bool = False) -> Dict[str, Any]:
    """Persist a read-only reconcile.v2 receipt.

    An empty or errored broker response never replaces a receipt that still has
    balances, holdings, options, or collateral. Accounts stay on separate keys.
    """
    init_snapshot_store()
    payload = report.to_dict() if hasattr(report, "to_dict") else dict(report)
    alias = str(payload.get("account_alias") or "").strip()
    if not alias:
        return {"saved": False, "reason": "missing_account_alias", "stale": True, "account_alias": ""}
    payload["account_alias"] = alias
    payload["auto_mutation"] = False
    payload["trade_execution"] = False
    payload["broker_writes"] = False
    payload["manual_only"] = True
    existing = load_reconcile_receipt(alias)
    if existing and not allow_empty_overwrite and _receipt_is_destructive(payload, existing):
        logger.warning("Refusing empty reconcile overwrite alias=%s", alias)
        marked = dict(existing)
        marked["stale"] = True
        errors = list(marked.get("errors") or [])
        if "zero_wipe_rejected" not in errors:
            errors.append("zero_wipe_rejected")
        marked["errors"] = errors
        marked["account_alias"] = alias
        _write_reconcile(alias, marked)
        return {
            "saved": False,
            "reason": "zero_wipe_rejected",
            "stale": True,
            "account_alias": alias,
        }
    _write_reconcile(alias, payload)
    return {"saved": True, "stale": bool(payload.get("stale")), "account_alias": alias}


def _write_reconcile(account_alias: str, payload: Dict[str, Any]) -> None:
    init_snapshot_store()
    blob = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    now = utc_now_iso()
    generated = str(payload.get("generated_at") or now)
    status = str(payload.get("status") or "MISSING")
    with _LOCK:
        c = _conn()
        try:
            c.execute(
                """
                INSERT INTO reconcile_receipts (
                    account_alias, generated_at, status, stale, payload_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_alias) DO UPDATE SET
                    generated_at=excluded.generated_at,
                    status=excluded.status,
                    stale=excluded.stale,
                    payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at
                """,
                (
                    account_alias,
                    generated,
                    status,
                    1 if payload.get("stale") else 0,
                    blob,
                    now,
                ),
            )
            c.commit()
        finally:
            c.close()
        try:
            from app.core.io.atomic import atomic_write_json

            atomic_write_json(_reconcile_json_path(account_alias), payload, indent=2)
        except OSError as exc:
            logger.warning("JSON reconcile receipt write failed: %s", type(exc).__name__)


def _receipt_has_substance(payload: Dict[str, Any]) -> bool:
    cash = payload.get("cash") if isinstance(payload.get("cash"), dict) else {}
    for key in ("book_cash", "broker_cash", "book_buying_power", "broker_buying_power"):
        value = cash.get(key)
        if isinstance(value, (int, float)) and float(value) != 0.0:
            return True
    if payload.get("holdings") or payload.get("options"):
        return True
    collateral = payload.get("collateral") if isinstance(payload.get("collateral"), dict) else {}
    required = collateral.get("cash_secured_required")
    if isinstance(required, (int, float)) and float(required) > 0.0:
        return True
    contracts = collateral.get("open_short_put_contracts")
    if isinstance(contracts, (int, float)) and float(contracts) > 0.0:
        return True
    return False


def _receipt_is_destructive(payload: Dict[str, Any], existing: Optional[Dict[str, Any]]) -> bool:
    """True when this payload must not replace a substantive stored receipt."""
    if not existing or not _receipt_has_substance(existing):
        return False
    if payload.get("empty_broker_response") is True:
        return True
    status = str(payload.get("status") or "").upper()
    if not _receipt_has_substance(payload):
        return True
    if status in {"ERROR", "MISSING", "NO_BROKER"} and payload.get("empty_broker_response") is True:
        return True
    return False


def _is_empty_failure(snapshot: BrokerSnapshot) -> bool:
    if not snapshot.errors:
        return False
    empty_bal = (
        snapshot.balances.cash is None
        and snapshot.balances.buying_power is None
        and snapshot.balances.equity is None
        and snapshot.balances.market_value is None
    )
    return empty_bal and not snapshot.equity_positions and not snapshot.option_positions
