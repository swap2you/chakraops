# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""Market data provider factory.

The only built-in provider is the deprecated optional YFinance adapter.
Importing this module does not import or require yfinance, and yfinance is
intentionally excluded from backend/requirements.txt. ORATS is the sole
options-data authority. ``get_market_data_provider()`` raises ImportError
only when that optional adapter is explicitly requested and yfinance is absent.
"""

from __future__ import annotations

import logging

from app.core.market_data.provider import MarketDataProvider

logger = logging.getLogger(__name__)


def get_market_data_provider() -> MarketDataProvider:
    """Return the deprecated optional YFinance adapter.

    Does not import yfinance until called. A missing optional dependency raises
    ImportError instead of substituting another market-data provider.
    """
    from app.data.yfinance_provider import YFINANCE_MISSING_MSG, guard_yfinance_optional

    try:
        guard_yfinance_optional()
        from app.core.market_data.yfinance_adapter import YFinanceMarketDataAdapter

        provider = YFinanceMarketDataAdapter()
    except ImportError as e:
        logger.warning("MarketDataProvider: YFinance adapter not available: %s", e)
        raise ImportError(YFINANCE_MISSING_MSG) from e
    except Exception as e:
        logger.warning("MarketDataProvider: Failed to initialize YFinance adapter: %s", e)
        raise

    logger.info("MarketDataProvider: Using YFinanceMarketDataAdapter")
    return provider


__all__ = ["get_market_data_provider"]
