# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""Optional yfinance price provider (deprecated fallback).

Importing this module does not require yfinance. The dependency is intentionally
absent from backend/requirements.txt. ORATS is the sole options-data authority.
"""

from __future__ import annotations

import datetime as dt
import warnings
from typing import Optional

import pandas as pd

try:
    import yfinance as yf
except ImportError:
    yf = None  # type: ignore

from .price_provider import PriceProvider

YFINANCE_MISSING_MSG = (
    "yfinance is not installed. It is an optional, deprecated price fallback "
    "and is intentionally excluded from backend/requirements.txt. "
    "ORATS is the sole options-data authority; do not add yfinance as a required dependency."
)
YFINANCE_DEPRECATION_MSG = (
    "YFinance price access is deprecated. ORATS is the sole options-data authority. "
    "yfinance remains an optional extra and is not part of backend/requirements.txt."
)


def guard_yfinance_optional() -> None:
    """Raise a clear ImportError when yfinance is absent; warn when it is used.

    Mirrors the lazy import in ``stock_snapshot_provider``: module import succeeds
    without the package, and failure happens only at explicit use.
    """
    if yf is None:
        raise ImportError(YFINANCE_MISSING_MSG)
    warnings.warn(YFINANCE_DEPRECATION_MSG, DeprecationWarning, stacklevel=2)


class YFinanceProvider(PriceProvider):
    """Fetch daily OHLCV bars from yfinance as a deprecated optional fallback."""

    def __init__(self) -> None:
        """Initialize yfinance provider. Requires the optional yfinance package."""
        guard_yfinance_optional()

    def get_daily(self, symbol: str, lookback: int = 400) -> pd.DataFrame:
        """Return daily OHLCV bars for ``symbol`` with newest rows last."""
        if lookback <= 0:
            raise ValueError("lookback must be positive")

        if yf is None:
            raise RuntimeError("yfinance is not available")

        try:
            ticker = yf.Ticker(symbol)
            # Calculate start date: lookback trading days + buffer for weekends/holidays
            end_date = dt.date.today()
            start_date = end_date - dt.timedelta(days=int(lookback * 1.5))
            
            # Fetch historical data
            hist = ticker.history(start=start_date.isoformat(), end=end_date.isoformat(), auto_adjust=True)
            
            if hist.empty:
                raise ValueError(f"No data returned for {symbol}")
            
        except Exception as exc:
            if isinstance(exc, ValueError):
                raise
            raise ValueError(f"Failed to fetch data for {symbol}: {exc}") from exc

        # Rename columns to match expected format
        df = hist.reset_index()
        df = df.rename(columns={
            "Date": "date",
            "Open": "open",
            "High": "high",
            "Low": "low",
            "Close": "close",
            "Volume": "volume"
        })

        # Ensure date column is datetime
        if not pd.api.types.is_datetime64_any_dtype(df["date"]):
            df["date"] = pd.to_datetime(df["date"])

        # Convert date to naive datetime (remove timezone if present)
        if df["date"].dt.tz is not None:
            df["date"] = df["date"].dt.tz_localize(None)

        # Sort by date ascending (newest last)
        df = df.sort_values("date", ascending=True).reset_index(drop=True)

        # Select only required columns and ensure correct order
        df = df[["date", "open", "high", "low", "close", "volume"]]

        # Trim to requested lookback (keep newest rows)
        if len(df) > lookback:
            df = df.tail(lookback).reset_index(drop=True)

        return df


__all__ = [
    "YFinanceProvider",
    "guard_yfinance_optional",
    "YFINANCE_MISSING_MSG",
    "YFINANCE_DEPRECATION_MSG",
]
