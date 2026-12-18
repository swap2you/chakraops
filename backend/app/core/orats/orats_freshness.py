# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR F: Live ORATS data freshness & latency guard (fail-closed).

- Reads ``ORATS_API_TOKEN`` from ``os.environ`` only. The token is never logged,
  printed, returned, or included in any result/exception message.
- ``check_orats_freshness`` fails closed on: missing token, timeout, network
  error, non-200 HTTP, malformed payload, missing/invalid timestamp, stale
  timestamp, future timestamp, or latency above ``max_latency_ms``.
- The HTTP transport is injectable so unit tests stay 100% offline.
"""

from __future__ import annotations

import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

ORATS_LIVE_SUMMARIES_URL = "https://api.orats.io/datav2/live/summaries"

CODE_TOKEN_MISSING = "ORATS_TOKEN_MISSING"
CODE_TIMEOUT = "ORATS_TIMEOUT"
CODE_NETWORK_ERROR = "ORATS_NETWORK_ERROR"
CODE_HTTP_STATUS = "ORATS_HTTP_STATUS"
CODE_LATENCY = "ORATS_LATENCY_EXCEEDED"
CODE_MALFORMED = "ORATS_MALFORMED_PAYLOAD"
CODE_TIMESTAMP_MISSING = "ORATS_TIMESTAMP_MISSING"
CODE_STALE = "ORATS_STALE"
CODE_FUTURE = "ORATS_TIMESTAMP_FUTURE"

# transport(url, params, timeout_sec) -> (status_code, body_bytes_or_str)
Transport = Callable[[str, Dict[str, str], float], Tuple[int, Any]]


@dataclass
class OratsFreshnessResult:
    fresh: bool
    ticker: str
    http_status: Optional[int] = None
    latency_ms: Optional[float] = None
    data_timestamp_utc: Optional[str] = None
    age_seconds: Optional[float] = None
    max_age_sec: float = 0.0
    max_latency_ms: float = 0.0
    token_present: bool = False
    reason_codes: List[str] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fresh": bool(self.fresh),
            "ticker": self.ticker,
            "http_status": self.http_status,
            "latency_ms": self.latency_ms,
            "data_timestamp_utc": self.data_timestamp_utc,
            "age_seconds": self.age_seconds,
            "max_age_sec": self.max_age_sec,
            "max_latency_ms": self.max_latency_ms,
            "token_present": bool(self.token_present),
            "reason_codes": list(self.reason_codes),
            "reasons": list(self.reasons),
        }


def token_present() -> bool:
    """True if ORATS_API_TOKEN is set and non-blank. Never returns the value."""
    return bool((os.environ.get("ORATS_API_TOKEN") or "").strip())


def _default_transport(url: str, params: Dict[str, str], timeout_sec: float) -> Tuple[int, Any]:
    query = urllib.parse.urlencode(params)
    req = urllib.request.Request(f"{url}?{query}", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), b""


def _parse_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        v = float(value)
        if not math.isfinite(v) or v <= 0:
            return None
        if v > 1e12:
            v /= 1000.0
        try:
            return datetime.fromtimestamp(v, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        # Date-only or naive timestamps are ambiguous -> fail closed.
        return None
    return dt.astimezone(timezone.utc)


def extract_payload_timestamp(payload: Any) -> Optional[datetime]:
    """Newest ``updatedAt`` (fallback ``quoteDate``) across ORATS ``data`` rows."""
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not rows:
        return None
    stamps: List[datetime] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ts = _parse_ts(row.get("updatedAt"))
        if ts is None:
            ts = _parse_ts(row.get("quoteDate"))
        if ts is not None:
            stamps.append(ts)
    return max(stamps) if stamps else None


def check_orats_freshness(
    ticker: str = "SPY",
    *,
    max_age_sec: float = 900.0,
    max_latency_ms: float = 5_000.0,
    timeout_sec: float = 10.0,
    now_utc: Optional[datetime] = None,
    transport: Optional[Transport] = None,
    url: str = ORATS_LIVE_SUMMARIES_URL,
    max_future_skew_sec: float = 60.0,
) -> OratsFreshnessResult:
    """One-shot ORATS freshness/latency check. Fail-closed on any problem."""
    sym = str(ticker or "").strip().upper() or "SPY"
    res = OratsFreshnessResult(fresh=False, ticker=sym, max_age_sec=max_age_sec, max_latency_ms=max_latency_ms)

    def fail(code: str, msg: str) -> OratsFreshnessResult:
        res.reason_codes.append(code)
        res.reasons.append(msg)
        res.fresh = False
        return res

    token = (os.environ.get("ORATS_API_TOKEN") or "").strip()
    res.token_present = bool(token)
    if not token:
        return fail(CODE_TOKEN_MISSING, "ORATS_API_TOKEN not set in environment; fail-closed.")

    send = transport or _default_transport
    start = time.perf_counter()
    try:
        status, body = send(url, {"token": token, "ticker": sym}, timeout_sec)
    except (TimeoutError, urllib.error.URLError) as exc:
        res.latency_ms = round((time.perf_counter() - start) * 1000.0, 1)
        reason = getattr(exc, "reason", None)
        if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError) or "timed out" in str(reason or ""):
            return fail(CODE_TIMEOUT, "ORATS request timed out; fail-closed.")
        return fail(CODE_NETWORK_ERROR, "ORATS network error; fail-closed.")
    except Exception:  # defensive: never surface exception text (could echo URL/token)
        res.latency_ms = round((time.perf_counter() - start) * 1000.0, 1)
        return fail(CODE_NETWORK_ERROR, "ORATS request failed; fail-closed.")
    res.latency_ms = round((time.perf_counter() - start) * 1000.0, 1)

    try:
        res.http_status = int(status)
    except (TypeError, ValueError):
        res.http_status = None
    if res.http_status != 200:
        fail(CODE_HTTP_STATUS, f"ORATS HTTP status {res.http_status}; fail-closed.")
    if res.latency_ms > max_latency_ms:
        fail(CODE_LATENCY, f"ORATS latency {res.latency_ms:.0f} ms > {max_latency_ms:.0f} ms.")
    if res.http_status != 200:
        return res

    try:
        payload = json.loads(body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else body)
    except (ValueError, TypeError, AttributeError, UnicodeDecodeError):
        return fail(CODE_MALFORMED, "ORATS payload is not valid JSON; fail-closed.")
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        return fail(CODE_MALFORMED, "ORATS payload has no data rows; fail-closed.")

    ts = extract_payload_timestamp(payload)
    if ts is None:
        return fail(CODE_TIMESTAMP_MISSING, "ORATS timestamp missing/invalid; fail-closed.")
    res.data_timestamp_utc = ts.isoformat()
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    age = (now - ts).total_seconds()
    res.age_seconds = round(age, 1)
    if age < -max_future_skew_sec:
        fail(CODE_FUTURE, "ORATS timestamp is in the future; fail-closed.")
    elif age > max_age_sec:
        fail(CODE_STALE, f"ORATS data age {age:.0f}s > {max_age_sec:.0f}s; fail-closed.")

    res.fresh = not res.reason_codes
    return res
