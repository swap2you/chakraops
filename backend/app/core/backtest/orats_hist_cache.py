# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""Local Parquet + DuckDB cache for ORATS underlying historical dailies.

Research convention (``docs/master/RESEARCH_DATA.md``): Parquet is the on-disk
format. DuckDB runs in-memory analytical queries over those files and is not a
production store. No DuckDB database file is written.

Scope is ``PATH_HIST_DAILIES`` (underlying dailies). The historical option-chain
archive is deferred. Replay and query helpers never open a socket and never
resolve an ORATS token.

``refresh_symbol`` is the only network entry point. Call it explicitly to
populate or refresh the cache. It uses ``orats_secrets.get_orats_token()`` and
does not log, return, or persist that value.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from app.core.orats.endpoints import PATH_HIST_DAILIES, url_hist_dailies

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
DATASET_NAME = "orats_hist_dailies"
MANIFEST_NAME = "manifest.json"
PARQUET_NAME = "dailies.parquet"

# Same underlying fields the production daily provider already requests.
# Keep this aligned with OratsDailyProvider.ORATS_DAILY_FIELDS.
HIST_DAILY_FIELDS: tuple[str, ...] = (
    "tradeDate",
    "openPx",
    "hiPx",
    "loPx",
    "clsPx",
    "stockVolume",
)

ORATS_HIST_DAILIES_SOURCE = url_hist_dailies()
DEFAULT_TIMEOUT_SEC = 30.0

_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.]{0,14}$")

DAILY_SCHEMA = pa.schema(
    [
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("trade_date", pa.date32(), nullable=False),
        pa.field("open", pa.float64()),
        pa.field("high", pa.float64()),
        pa.field("low", pa.float64()),
        pa.field("close", pa.float64()),
        pa.field("volume", pa.int64()),
        pa.field("iv_rank", pa.float64()),
        pa.field("regime", pa.string()),
    ]
)

_FLOAT_FIELDS = {
    "open": ("open", "openPx"),
    "high": ("high", "hiPx"),
    "low": ("low", "loPx"),
    "close": ("close", "clsPx", "price"),
    "iv_rank": ("iv_rank", "ivRank", "ivRank1y", "ivRank1m"),
}
_VOLUME_FIELDS = ("volume", "stockVolume", "stockVolu")
_DATE_COLUMNS = {"trade_date", "trade_date_min", "trade_date_max"}
_FLOAT_COLUMNS = {"open", "high", "low", "close", "avg_close", "iv_rank"}
_INT_COLUMNS = {"volume", "row_count"}


class OratsHistCacheError(Exception):
    """Local hist-cache read, write, or explicit fetch failed.

    Messages never include an ORATS token.
    """


class OratsReplayCacheMiss(OratsHistCacheError):
    """Requested symbol or date is not in the local cache.

    Replay does not fall back to the network.
    """


@dataclass(frozen=True)
class HistDailyBar:
    """One normalized underlying daily bar."""

    symbol: str
    trade_date: date
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    volume: int | None
    iv_rank: float | None
    regime: str | None


def default_cache_dir() -> Path:
    """Gitignored runtime directory ``<repo>/out/research/orats_hist_dailies``.

    This file lives at ``backend/app/core/backtest/orats_hist_cache.py``, so
    ``parents[4]`` is the repository root. The directory is created only when
    a cache under that path is written.
    """
    repo_root = Path(__file__).resolve().parents[4]
    return repo_root / "out" / "research" / "orats_hist_dailies"


def _normalize_symbol(symbol: str) -> str:
    sym = str(symbol or "").strip().upper()
    if not _SYMBOL_RE.fullmatch(sym):
        raise OratsHistCacheError(f"Invalid symbol for ORATS hist cache: {sym!r}")
    return sym


def _as_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _first(row: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in row and row[key] is not None and row[key] != "":
            return row[key]
    return None


def _coerce_fetched_at(value: datetime | None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def normalize_hist_daily_row(symbol: str, row: Mapping[str, Any]) -> HistDailyBar:
    """Map an ORATS hist/dailies object or a fixture row onto the cache schema."""
    sym = _normalize_symbol(symbol)
    ticker = _first(row, ("ticker", "symbol"))
    if ticker is not None:
        reported = _normalize_symbol(str(ticker))
        if reported != sym:
            raise OratsHistCacheError(
                f"ORATS hist/dailies row ticker {reported} does not match requested {sym}"
            )
    trade_date = _as_date(_first(row, ("tradeDate", "trade_date", "ts")))
    if trade_date is None:
        raise OratsHistCacheError(f"ORATS hist daily row for {sym} is missing tradeDate")
    regime_raw = row.get("regime")
    regime = str(regime_raw).strip().upper() if regime_raw is not None and str(regime_raw).strip() else None
    return HistDailyBar(
        symbol=sym,
        trade_date=trade_date,
        open=_as_float(_first(row, _FLOAT_FIELDS["open"])),
        high=_as_float(_first(row, _FLOAT_FIELDS["high"])),
        low=_as_float(_first(row, _FLOAT_FIELDS["low"])),
        close=_as_float(_first(row, _FLOAT_FIELDS["close"])),
        volume=_as_int(_first(row, _VOLUME_FIELDS)),
        iv_rank=_as_float(_first(row, _FLOAT_FIELDS["iv_rank"])),
        regime=regime,
    )


def _dedupe_bars(bars: Sequence[HistDailyBar]) -> list[HistDailyBar]:
    by_date: dict[date, HistDailyBar] = {}
    for bar in bars:
        by_date[bar.trade_date] = bar
    return [by_date[key] for key in sorted(by_date)]


def _empty_manifest() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "dataset": DATASET_NAME,
        "endpoint": PATH_HIST_DAILIES,
        "format": "parquet",
        "analytics": "duckdb-local",
        "symbols": {},
    }


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp"
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _python_cell(column: str, value: Any) -> Any:
    if value is None:
        return None
    if column in _DATE_COLUMNS:
        coerced = _as_date(value)
        if coerced is None:
            raise OratsHistCacheError(f"Unreadable {column} value in local ORATS Parquet")
        return coerced
    if column in _FLOAT_COLUMNS:
        return float(value)
    if column in _INT_COLUMNS:
        return int(value)
    return value


def _default_http_get(url: str, params: dict[str, Any], timeout: float) -> Any:
    import requests

    return requests.get(url, params=params, timeout=timeout)


def _extract_payload_rows(payload: Any, symbol: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict) and isinstance(payload.get("data"), list):
        rows = payload["data"]
    else:
        raise OratsHistCacheError(f"ORATS hist/dailies payload for {symbol} has no data list")
    if not rows:
        raise OratsHistCacheError(f"ORATS hist/dailies returned no rows for {symbol}")
    parsed: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise OratsHistCacheError(f"ORATS hist/dailies row for {symbol} is not an object")
        parsed.append(row)
    return parsed


class OratsHistCache:
    """On-disk Parquet cache with in-memory DuckDB reads.

    One symbol occupies ``<cache>/<SYMBOL>/dailies.parquet``. Provenance for
    every symbol lives in ``manifest.json``.
    """

    def __init__(self, cache_dir: str | Path | None = None) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else default_cache_dir()

    def parquet_path(self, symbol: str) -> Path:
        sym = _normalize_symbol(symbol)
        return self.cache_dir / sym / PARQUET_NAME

    def manifest_path(self) -> Path:
        return self.cache_dir / MANIFEST_NAME

    def read_manifest(self) -> dict[str, Any]:
        path = self.manifest_path()
        if not path.is_file():
            return _empty_manifest()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise OratsHistCacheError(f"ORATS hist cache manifest is unreadable: {path.name}") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("symbols"), dict):
            raise OratsHistCacheError("ORATS hist cache manifest is missing symbols")
        if payload.get("schema_version") != SCHEMA_VERSION:
            raise OratsHistCacheError(
                f"ORATS hist cache manifest schema_version {payload.get('schema_version')!r} is not supported"
            )
        return payload

    def symbol_provenance(self, symbol: str) -> dict[str, Any]:
        sym = _normalize_symbol(symbol)
        entry = self.read_manifest().get("symbols", {}).get(sym)
        if not isinstance(entry, dict):
            raise OratsReplayCacheMiss(
                f"Local ORATS hist cache has no provenance for {sym}. Replay does not call the network."
            )
        return dict(entry)

    def write_dailies(
        self,
        symbol: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        fetched_at: datetime | None = None,
        source: str | None = None,
        ingest: str = "local_rows",
    ) -> dict[str, Any]:
        """Persist normalized dailies to Parquet and update provenance. No network."""
        sym = _normalize_symbol(symbol)
        if not rows:
            raise OratsHistCacheError(f"Refusing to cache zero dailies for {sym}")
        bars = _dedupe_bars([normalize_hist_daily_row(sym, row) for row in rows])
        if not bars:
            raise OratsHistCacheError(f"Refusing to cache zero dailies for {sym}")
        self._write_parquet(sym, bars)
        entry = self._provenance_entry(
            sym,
            bars,
            fetched_at=_coerce_fetched_at(fetched_at),
            source=source or ORATS_HIST_DAILIES_SOURCE,
            ingest=ingest,
        )
        self._upsert_provenance(entry)
        logger.info(
            "[ORATS_HIST_CACHE] wrote symbol=%s row_count=%s ingest=%s",
            sym,
            entry["row_count"],
            ingest,
        )
        return entry

    def refresh_symbol(
        self,
        symbol: str,
        *,
        http_get: Callable[[str, dict[str, Any], float], Any] | None = None,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        fetched_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Fetch ``/hist/dailies`` for one symbol and replace its local Parquet.

        Explicit only. Replay never calls this. The token is sent as the ORATS
        query parameter and is not logged or stored.
        """
        sym = _normalize_symbol(symbol)
        from app.core.config.orats_secrets import get_orats_token

        token = get_orats_token(required=True)
        transport = http_get or _default_http_get
        url = ORATS_HIST_DAILIES_SOURCE
        params = {
            "token": token,
            "ticker": sym,
            "fields": ",".join(HIST_DAILY_FIELDS),
        }
        logger.info("[ORATS_HIST_CACHE] fetching symbol=%s endpoint=%s", sym, PATH_HIST_DAILIES)
        try:
            response = transport(url, params, timeout_sec)
        except OratsHistCacheError:
            raise
        except Exception as exc:
            self._raise_redacted(sym, exc)
        status = getattr(response, "status_code", None)
        if status != 200:
            raise OratsHistCacheError(f"ORATS hist/dailies request failed for {sym} (HTTP {status})")
        try:
            payload = response.json()
        except Exception:
            raise OratsHistCacheError(f"ORATS hist/dailies returned invalid JSON for {sym}") from None
        rows = _extract_payload_rows(payload, sym)
        return self.write_dailies(
            sym,
            rows,
            fetched_at=fetched_at,
            source=url,
            ingest="orats_fetch",
        )

    def query_dailies(
        self,
        *,
        symbol: str | None = None,
        symbols: Sequence[str] | None = None,
        trade_date: date | None = None,
        start: date | None = None,
        end: date | None = None,
    ) -> list[dict[str, Any]]:
        """Return normalized bars from local Parquet via DuckDB. No network."""
        if symbol is not None and symbols is not None:
            raise OratsHistCacheError("Pass symbol or symbols, not both")
        selected = None if symbols is None else [_normalize_symbol(item) for item in symbols]
        if symbol is not None:
            selected = [_normalize_symbol(symbol)]
        paths = self._parquet_paths(selected)
        if not paths:
            return []
        where = ["1 = 1"]
        params: list[Any] = [[str(path) for path in paths]]
        if selected is not None:
            placeholders = ", ".join("?" for _ in selected)
            where.append(f"symbol IN ({placeholders})")
            params.extend(selected)
        if trade_date is not None:
            where.append("trade_date = ?")
            params.append(trade_date)
        if start is not None:
            where.append("trade_date >= ?")
            params.append(start)
        if end is not None:
            where.append("trade_date <= ?")
            params.append(end)
        sql = f"""
            SELECT symbol, trade_date, open, high, low, close, volume, iv_rank, regime
            FROM read_parquet(?)
            WHERE {' AND '.join(where)}
            ORDER BY trade_date, symbol
        """
        return self._query(sql, params)

    def list_trade_dates(self, symbols: Sequence[str] | None = None) -> list[date]:
        """Sorted trade dates present for every requested symbol (or any symbol)."""
        selected = None if symbols is None else [_normalize_symbol(item) for item in symbols]
        paths = self._parquet_paths(selected)
        if not paths:
            return []
        if selected is not None and len({path.parent.name for path in paths}) < len(set(selected)):
            return []
        params: list[Any] = [[str(path) for path in paths]]
        if selected is None:
            sql = """
                SELECT DISTINCT trade_date
                FROM read_parquet(?)
                ORDER BY trade_date
            """
        else:
            placeholders = ", ".join("?" for _ in selected)
            params.extend(selected)
            params.append(len(set(selected)))
            sql = f"""
                SELECT trade_date
                FROM read_parquet(?)
                WHERE symbol IN ({placeholders})
                GROUP BY trade_date
                HAVING COUNT(DISTINCT symbol) = ?
                ORDER BY trade_date
            """
        rows = self._query(sql, params)
        return [row["trade_date"] for row in rows]

    def summarize_symbol(self, symbol: str) -> dict[str, Any]:
        """Local DuckDB aggregate for one symbol. No network."""
        sym = _normalize_symbol(symbol)
        path = self.parquet_path(sym)
        if not path.is_file():
            raise OratsReplayCacheMiss(
                f"Local ORATS hist cache has no Parquet for {sym}. Replay does not call the network."
            )
        rows = self._query(
            """
            SELECT
                COUNT(*) AS row_count,
                AVG(close) AS avg_close,
                MIN(trade_date) AS trade_date_min,
                MAX(trade_date) AS trade_date_max
            FROM read_parquet(?)
            WHERE symbol = ?
            """,
            [[str(path)], sym],
        )
        if not rows:
            raise OratsReplayCacheMiss(
                f"Local ORATS hist cache has no dailies for {sym}. Replay does not call the network."
            )
        summary = rows[0]
        summary["symbol"] = sym
        return summary

    def _parquet_paths(self, symbols: Sequence[str] | None) -> list[Path]:
        if symbols is not None:
            paths = []
            for sym in symbols:
                path = self.parquet_path(sym)
                if path.is_file():
                    paths.append(path)
            return paths
        if not self.cache_dir.is_dir():
            return []
        found: list[Path] = []
        for child in sorted(self.cache_dir.iterdir()):
            if not child.is_dir() or not _SYMBOL_RE.fullmatch(child.name):
                continue
            path = child / PARQUET_NAME
            if path.is_file():
                found.append(path)
        return found

    def _write_parquet(self, symbol: str, bars: Sequence[HistDailyBar]) -> None:
        path = self.parquet_path(symbol)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.tmp"
        table = pa.Table.from_pylist([asdict(bar) for bar in bars], schema=DAILY_SCHEMA)
        try:
            pq.write_table(table, tmp)
            tmp.replace(path)
        finally:
            if tmp.exists():
                tmp.unlink()

    def _provenance_entry(
        self,
        symbol: str,
        bars: Sequence[HistDailyBar],
        *,
        fetched_at: datetime,
        source: str,
        ingest: str,
    ) -> dict[str, Any]:
        dates = [bar.trade_date for bar in bars]
        return {
            "symbol": symbol,
            "source": source,
            "fetched_at": fetched_at.isoformat(),
            "row_count": len(bars),
            "trade_date_min": min(dates).isoformat(),
            "trade_date_max": max(dates).isoformat(),
            "parquet": f"{symbol}/{PARQUET_NAME}",
            "ingest": ingest,
        }

    def _upsert_provenance(self, entry: Mapping[str, Any]) -> None:
        manifest = self.read_manifest()
        symbols = dict(manifest.get("symbols") or {})
        symbols[str(entry["symbol"])] = dict(entry)
        manifest["symbols"] = symbols
        text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        _atomic_write_text(self.manifest_path(), text)

    def _query(self, sql: str, params: list[Any]) -> list[dict[str, Any]]:
        connection = duckdb.connect(database=":memory:")
        try:
            try:
                result = connection.execute(sql, params)
            except duckdb.Error as exc:
                raise OratsHistCacheError("DuckDB query over local ORATS Parquet failed") from exc
            columns = [item[0] for item in result.description]
            fetched = result.fetchall()
        finally:
            connection.close()
        rows: list[dict[str, Any]] = []
        for item in fetched:
            rows.append({column: _python_cell(column, value) for column, value in zip(columns, item)})
        return rows

    @staticmethod
    def _raise_redacted(symbol: str, exc: Exception) -> None:
        from app.core.security.redact import redact_secrets

        safe = redact_secrets(str(exc))
        logger.error("[ORATS_HIST_CACHE] symbol=%s fetch failed: %s", symbol, safe)
        raise OratsHistCacheError(f"ORATS hist/dailies fetch failed for {symbol}") from None


__all__ = [
    "DATASET_NAME",
    "HIST_DAILY_FIELDS",
    "ORATS_HIST_DAILIES_SOURCE",
    "PATH_HIST_DAILIES",
    "HistDailyBar",
    "OratsHistCache",
    "OratsHistCacheError",
    "OratsReplayCacheMiss",
    "default_cache_dir",
    "normalize_hist_daily_row",
]
