# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""BacktestDataSource that replays local ORATS underlying dailies.

Reads ``OratsHistCache`` only. ``list_dates``, ``get_snapshot``, and
``get_regime`` do not resolve an ORATS token and do not open a socket. A
symbol or date missing from the cache raises ``OratsReplayCacheMiss``.

Underlying dailies are the first archive. Historical option chains are not
read here. Regime is a local annotation stored on the cached bars. When the
date is present but no single regime is stored, the result is ``UNKNOWN``,
which the backtest engine treats as not eligible. Missing data is never
turned into ``RISK_ON``.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Sequence

from app.core.backtest.orats_hist_cache import (
    OratsHistCache,
    OratsHistCacheError,
    OratsReplayCacheMiss,
)

_UNKNOWN_REGIME = "UNKNOWN"


class OratsReplayDataSource:
    """Phase-5 ``BacktestDataSource`` over the local hist-dailies cache.

    ``symbols`` limits snapshots to that set. A requested symbol missing on
    the asked date is a cache miss. With no symbol filter, a date that has no
    cached bars is a cache miss.
    """

    manual_only = True
    performs_network_io = False

    def __init__(
        self,
        cache: OratsHistCache | str | Path,
        *,
        symbols: Sequence[str] | None = None,
    ) -> None:
        if isinstance(cache, OratsHistCache):
            self._cache = cache
        else:
            self._cache = OratsHistCache(cache)
        if symbols is None:
            self._symbols: tuple[str, ...] | None = None
        else:
            if len(symbols) == 0:
                raise OratsHistCacheError("symbols must be non-empty when provided")
            # parquet_path validates and canonicalizes the ticker. It does not create files.
            normalized = tuple(self._cache.parquet_path(item).parent.name for item in symbols)
            if len(set(normalized)) != len(normalized):
                raise OratsHistCacheError("symbols must be unique")
            self._symbols = normalized

    @property
    def cache(self) -> OratsHistCache:
        return self._cache

    def list_dates(self) -> list[date]:
        """Sorted dates present in the local cache. No network."""
        return self._cache.list_trade_dates(self._symbols)

    def get_snapshot(self, as_of: date) -> dict[str, dict[str, Any]]:
        """``{symbol: {price, volume, iv_rank, ...}}`` for one cached date.

        ``price`` is the underlying close. Raises when the date, or a
        requested symbol on that date, is absent.
        """
        rows = self._rows_or_miss(as_of)
        snapshot: dict[str, dict[str, Any]] = {}
        for row in rows:
            snapshot[row["symbol"]] = {
                "price": row["close"],
                "volume": row["volume"],
                "iv_rank": row["iv_rank"],
                "open": row["open"],
                "high": row["high"],
                "low": row["low"],
                "close": row["close"],
            }
        return snapshot

    def get_regime(self, as_of: date) -> str:
        """Local regime annotation for ``as_of``.

        One distinct stored regime is returned. Missing or conflicting
        annotations return ``UNKNOWN``. A missing date raises.
        """
        rows = self._rows_or_miss(as_of)
        regimes = sorted({str(row["regime"]) for row in rows if row.get("regime")})
        if len(regimes) == 1:
            return regimes[0]
        return _UNKNOWN_REGIME

    def _rows_or_miss(self, as_of: date) -> list[dict[str, Any]]:
        rows = self._cache.query_dailies(symbols=self._symbols, trade_date=as_of)
        found = {row["symbol"] for row in rows}
        if self._symbols is not None:
            missing = [symbol for symbol in self._symbols if symbol not in found]
            if missing:
                joined = ", ".join(missing)
                raise OratsReplayCacheMiss(
                    f"Local ORATS hist cache has no {joined} row for {as_of.isoformat()}. "
                    "Replay does not call the network."
                )
            return rows
        if not rows:
            raise OratsReplayCacheMiss(
                f"Local ORATS hist cache has no dailies for {as_of.isoformat()}. "
                "Replay does not call the network."
            )
        return rows


__all__ = [
    "OratsReplayDataSource",
    "OratsReplayCacheMiss",
]
