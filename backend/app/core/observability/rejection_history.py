# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""Rolling rejection-summary history for heatmaps. Local JSON only; no broker writes."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

HISTORY_LIMIT = 120
_LOCK = threading.Lock()
_OVERRIDE_DIR: Optional[Path] = None


def set_rejection_history_dir(path: Path) -> None:
    global _OVERRIDE_DIR
    _OVERRIDE_DIR = Path(path).resolve()
    _OVERRIDE_DIR.mkdir(parents=True, exist_ok=True)


def reset_rejection_history_dir() -> None:
    global _OVERRIDE_DIR
    _OVERRIDE_DIR = None


def _history_path() -> Path:
    if _OVERRIDE_DIR is not None:
        base = _OVERRIDE_DIR
    else:
        data_dir_env = os.environ.get("DATA_DIR")
        if data_dir_env:
            base = Path(data_dir_env).resolve() / "observability"
        else:
            base = Path(__file__).resolve().parents[3] / "data" / "observability"
    base.mkdir(parents=True, exist_ok=True)
    return base / "rejection_history.json"


def _read() -> List[Dict[str, Any]]:
    path = _history_path()
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(payload, list):
        return []
    return [row for row in payload if isinstance(row, dict)]


def _write(rows: List[Dict[str, Any]]) -> None:
    path = _history_path()
    try:
        from app.core.io.atomic import atomic_write_json

        atomic_write_json(path, rows, indent=2)
    except OSError as exc:
        logger.warning("rejection history write failed: %s", type(exc).__name__)


def _is_empty_error(summary: Dict[str, Any]) -> bool:
    if summary.get("error"):
        return True
    return "by_reason" not in summary or "by_stage" not in summary


def append_rejection_summary(summary: Dict[str, Any]) -> Dict[str, Any]:
    """Append one summary. Malformed or error payloads never replace existing history."""
    if not isinstance(summary, dict) or _is_empty_error(summary):
        with _LOCK:
            current = _read()
        return {"saved": False, "reason": "empty_summary_rejected", "history_count": len(current)}
    with _LOCK:
        current = _read()
        current.append(dict(summary))
        if len(current) > HISTORY_LIMIT:
            current = current[-HISTORY_LIMIT:]
        _write(current)
        return {"saved": True, "history_count": len(current)}


def load_rejection_history() -> List[Dict[str, Any]]:
    with _LOCK:
        return _read()


def latest_rejection_summary() -> Optional[Dict[str, Any]]:
    rows = load_rejection_history()
    if not rows:
        return None
    return rows[-1]
