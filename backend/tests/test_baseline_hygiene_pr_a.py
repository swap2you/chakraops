# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""PR A baseline hygiene: canonical ORATS token, optional yfinance, theta fallback off."""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path

import pytest
import requests
import yaml

from app.core.config import orats_secrets

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SECRET = "orats-secret-token-do-not-leak"
ALIAS = "orats-alias-should-lose"


def _clear_token_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orats_secrets, "ORATS_API_TOKEN", None)
    monkeypatch.delenv("ORATS_API_TOKEN", raising=False)
    monkeypatch.delenv("ORATS_API_KEY", raising=False)
    monkeypatch.delenv("ORATS_TOKEN", raising=False)


def _load_shadowed_config_module():
    """``app.core.config`` is a package, so load the sibling config.py by path."""
    path = BACKEND_ROOT / "app" / "core" / "config.py"
    spec = importlib.util.spec_from_file_location("chakraops_shadowed_config_py", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Register before exec so @dataclass can resolve the module dict.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _isolate_settings(monkeypatch: pytest.MonkeyPatch, raw: dict | None = None, env: str | None = None):
    import app.core.settings as settings

    monkeypatch.delenv("THETA_FALLBACK_ENABLED", raising=False)
    if env is not None:
        monkeypatch.setenv("THETA_FALLBACK_ENABLED", env)
    monkeypatch.setattr(settings, "_load_yaml_config", lambda: raw or {})
    monkeypatch.setattr(settings, "_CONFIG_CACHE", None)
    return settings.load_config(reload=True)


# --- Canonical ORATS token -------------------------------------------------


def test_token_prefers_api_token_over_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_token_state(monkeypatch)
    monkeypatch.setenv("ORATS_API_KEY", ALIAS)
    monkeypatch.setenv("ORATS_API_TOKEN", f"  {SECRET}  ")
    assert orats_secrets.get_orats_token() == SECRET


def test_whitespace_only_token_falls_through_to_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_token_state(monkeypatch)
    monkeypatch.setenv("ORATS_API_TOKEN", " \t\n ")
    monkeypatch.setenv("ORATS_API_KEY", f"  {ALIAS}  ")
    assert orats_secrets.get_orats_token() == ALIAS


def test_whitespace_module_attribute_falls_through_to_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_token_state(monkeypatch)
    monkeypatch.setattr(orats_secrets, "ORATS_API_TOKEN", "   ")
    monkeypatch.setenv("ORATS_API_TOKEN", SECRET)
    assert orats_secrets.get_orats_token() == SECRET


def test_whitespace_only_everywhere_is_missing_and_does_not_leak(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    _clear_token_state(monkeypatch)
    monkeypatch.setattr(orats_secrets, "ORATS_API_TOKEN", "   ")
    monkeypatch.setenv("ORATS_API_TOKEN", " \t ")
    monkeypatch.setenv("ORATS_API_KEY", "\n")
    monkeypatch.setenv("ORATS_TOKEN", SECRET)
    caplog.set_level(logging.DEBUG)
    assert orats_secrets.get_orats_token() is None
    with pytest.raises(RuntimeError) as exc:
        orats_secrets.get_orats_token(required=True)
    assert SECRET not in str(exc.value)
    assert "ORATS_API_TOKEN is not set" in str(exc.value)
    assert SECRET not in caplog.text


def test_provider_client_uses_canonical_token_and_hides_it(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    from app.core.options.providers.orats_client import _get, _get_token

    _clear_token_state(monkeypatch)
    monkeypatch.setenv("ORATS_API_TOKEN", "   ")
    monkeypatch.setenv("ORATS_API_KEY", ALIAS)
    assert _get_token() == ALIAS

    monkeypatch.setenv("ORATS_API_TOKEN", SECRET)
    seen: dict[str, str] = {}

    class _Session:
        def get(self, url, params=None, timeout=None):
            seen["token"] = (params or {}).get("token", "")
            raise requests.RequestException(f"failed url token={seen['token']}")

    caplog.set_level(logging.DEBUG)
    with pytest.raises(Exception) as exc:
        _get("strikes", params={"ticker": "SPY"}, session=_Session())
    assert seen["token"] == SECRET
    assert SECRET not in str(exc.value)
    assert exc.value.__cause__ is None
    assert SECRET not in caplog.text


def test_data_orats_client_uses_canonical_token_and_hides_it(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    from app.data.orats_client import OratsClient

    _clear_token_state(monkeypatch)
    monkeypatch.setenv("ORATS_API_KEY", ALIAS)
    monkeypatch.setenv("ORATS_API_TOKEN", "   ")
    assert OratsClient(session=object()).api_key == ALIAS  # type: ignore[arg-type]

    monkeypatch.setenv("ORATS_API_TOKEN", SECRET)

    class _Session:
        def get(self, url, headers=None, timeout=None):
            raise requests.RequestException(f"Authorization={(headers or {}).get('Authorization')}")

    caplog.set_level(logging.DEBUG)
    with pytest.raises(ValueError) as exc:
        OratsClient(api_key="   ", session=_Session()).get_chain("SPY")  # type: ignore[arg-type]
    assert SECRET not in str(exc.value)
    assert exc.value.__cause__ is None
    assert SECRET not in caplog.text
    assert "ORATS API request failed" in str(exc.value)


def test_data_orats_client_explicit_key_wins_and_missing_key_is_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.data.orats_client import OratsClient

    _clear_token_state(monkeypatch)
    monkeypatch.setenv("ORATS_API_TOKEN", SECRET)
    assert OratsClient(api_key=" explicit-key ", session=object()).api_key == "explicit-key"  # type: ignore[arg-type]

    _clear_token_state(monkeypatch)
    with pytest.raises(ValueError) as exc:
        OratsClient(api_key="  ")
    assert SECRET not in str(exc.value)
    assert "ORATS_API_TOKEN is not set" in str(exc.value)


def test_backtest_probe_uses_canonical_token_not_legacy_name(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    from app.core.backtest.orats_backtest_probe_r59 import probe_orats_backtest_api

    _clear_token_state(monkeypatch)
    monkeypatch.setenv("ORATS_TOKEN", SECRET)
    caplog.set_level(logging.DEBUG)
    missing = probe_orats_backtest_api()
    assert missing["code"] == "ORATS_BACKTEST_TOKEN_MISSING"
    assert SECRET not in str(missing)
    assert SECRET not in caplog.text

    monkeypatch.setenv("ORATS_API_KEY", ALIAS)
    monkeypatch.setenv("ORATS_API_TOKEN", " \t ")
    seen: dict[str, str] = {}

    class _Client:
        def get(self, url, headers=None, params=None):
            seen["token"] = (params or {}).get("token", "")
            raise RuntimeError(f"probe failed token={seen['token']}")

        def close(self):
            return None

    out = probe_orats_backtest_api(client=_Client())
    assert seen["token"] == ALIAS
    assert out["code"] == "ORATS_BACKTEST_PROBE_ERROR"
    assert ALIAS not in str(out)
    assert SECRET not in str(out)


# --- Optional yfinance ------------------------------------------------------


def test_yfinance_modules_import_without_the_package() -> None:
    import app.core.market_data.factory as factory
    import app.core.market_data.yfinance_adapter as adapter
    import app.data.yfinance_provider as yfp

    assert yfp.yf is None
    assert factory.get_market_data_provider is not None
    assert adapter.YFinanceMarketDataAdapter is not None


def test_yfinance_instantiation_raises_clear_importerror() -> None:
    import app.core.market_data.factory as factory
    import app.core.market_data.yfinance_adapter as adapter
    import app.data.yfinance_provider as yfp

    assert yfp.yf is None
    with pytest.raises(ImportError, match="yfinance is not installed"):
        yfp.YFinanceProvider()
    with pytest.raises(ImportError, match="requirements.txt"):
        adapter.YFinanceMarketDataAdapter()
    with pytest.raises(ImportError, match="ORATS is the sole options-data authority"):
        factory.get_market_data_provider()


def test_yfinance_use_warns_deprecated_when_package_is_present(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.core.market_data.factory as factory
    import app.core.market_data.yfinance_adapter as adapter
    import app.data.yfinance_provider as yfp

    monkeypatch.setattr(yfp, "yf", object())
    with pytest.warns(DeprecationWarning, match="deprecated"):
        yfp.YFinanceProvider()
    with pytest.warns(DeprecationWarning, match="deprecated"):
        adapter.YFinanceMarketDataAdapter()
    with pytest.warns(DeprecationWarning, match="deprecated"):
        factory.get_market_data_provider()


def test_requirements_do_not_list_yfinance() -> None:
    text = (BACKEND_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    assert "yfinance" not in text


def test_eod_snapshot_prefers_orats_daily_over_yfinance(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.journal.eod_snapshot import get_eod_snapshot

    called = {"yfinance": 0}

    class _Orats:
        def get_daily(self, symbol: str, lookback: int = 400):
            return [
                {"ts": "2026-01-02", "open": 1.0, "high": 4.0, "low": 1.0, "close": 3.0, "volume": 10}
            ] * 60

    class _Adapter:
        def __init__(self) -> None:
            called["yfinance"] += 1

        def get_daily(self, symbol: str, lookback: int = 400):
            raise AssertionError("yfinance daily bars must not be used when ORATS returns data")

    monkeypatch.setattr(
        "app.core.eligibility.providers.orats_daily_provider.OratsDailyProvider",
        lambda *a, **k: _Orats(),
    )
    monkeypatch.setattr("app.core.market_data.yfinance_adapter.YFinanceMarketDataAdapter", _Adapter)
    snap = get_eod_snapshot("SPY")
    assert snap.close == 3.0
    assert snap.ema50 is not None
    assert called["yfinance"] == 0


def test_eod_snapshot_uses_yfinance_only_when_orats_has_no_bars(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.journal.eod_snapshot import get_eod_snapshot

    called = {"yfinance": 0}

    class _Orats:
        def get_daily(self, symbol: str, lookback: int = 400):
            return []

    class _Adapter:
        def __init__(self) -> None:
            called["yfinance"] += 1
            raise ImportError("yfinance is not installed")

    monkeypatch.setattr(
        "app.core.eligibility.providers.orats_daily_provider.OratsDailyProvider",
        lambda *a, **k: _Orats(),
    )
    monkeypatch.setattr("app.core.market_data.yfinance_adapter.YFinanceMarketDataAdapter", _Adapter)
    snap = get_eod_snapshot("SPY")
    assert snap.close is None
    assert called["yfinance"] == 1


# --- Theta fallback default off --------------------------------------------


def test_settings_fallback_default_is_false(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _isolate_settings(monkeypatch)
    assert cfg.theta.fallback_enabled is False


def test_settings_fallback_explicit_true_and_false(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _isolate_settings(monkeypatch, env="true").theta.fallback_enabled is True
    assert _isolate_settings(monkeypatch, env="false", raw={"theta": {"fallback_enabled": True}}).theta.fallback_enabled is False
    assert _isolate_settings(monkeypatch, raw={"theta": {"fallback_enabled": True}}).theta.fallback_enabled is True


def test_shadowed_config_py_fallback_default_is_false(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_shadowed_config_module()
    monkeypatch.delenv("THETA_FALLBACK_ENABLED", raising=False)
    monkeypatch.setattr(module, "_load_yaml_config", lambda: {})
    monkeypatch.setattr(module, "_CONFIG_CACHE", None)
    assert module.load_config(reload=True).theta.fallback_enabled is False
    monkeypatch.setenv("THETA_FALLBACK_ENABLED", "yes")
    assert module.load_config(reload=True).theta.fallback_enabled is True


def test_config_example_fallback_is_false() -> None:
    loaded = yaml.safe_load((BACKEND_ROOT / "config.yaml.example").read_text(encoding="utf-8"))
    assert loaded["theta"]["fallback_enabled"] is False


def _patch_live_providers(monkeypatch: pytest.MonkeyPatch, theta_ok: bool):
    import app.market.providers as providers

    constructed = {"yfinance": 0}

    class _Theta:
        def health_check(self):
            return theta_ok, "theta"

        def fetch_underlying_prices(self, symbols):
            return {s: 10.0 for s in symbols}

        def fetch_option_chain_availability(self, symbols):
            return {s: False for s in symbols}

    class _Yf:
        def __init__(self) -> None:
            constructed["yfinance"] += 1

        def health_check(self):
            return True, "yfinance ok"

        def fetch_underlying_prices(self, symbols):
            return {s: 5.0 for s in symbols}

        def fetch_option_chain_availability(self, symbols):
            return {s: False for s in symbols}

    class _Snap:
        def __init__(self, out_dir=None) -> None:
            self.out_dir = out_dir

        def health_check(self):
            return True, "snapshot"

        def fetch_underlying_prices(self, symbols):
            return {}

        def fetch_option_chain_availability(self, symbols):
            return {s: False for s in symbols}

    monkeypatch.setattr(providers, "ThetaTerminalHttpProvider", _Theta)
    monkeypatch.setattr(providers, "YFinanceProvider", _Yf)
    monkeypatch.setattr(providers, "SnapshotOnlyProvider", _Snap)
    return constructed


def test_live_adapter_skips_yfinance_when_fallback_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.market.live_market_adapter import fetch_live_market_data

    _isolate_settings(monkeypatch)
    constructed = _patch_live_providers(monkeypatch, theta_ok=False)
    data = fetch_live_market_data(["SPY"])
    assert constructed["yfinance"] == 0
    assert data.data_source.startswith("SNAPSHOT ONLY")


def test_live_adapter_uses_yfinance_only_when_fallback_explicitly_true(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.market.live_market_adapter import fetch_live_market_data

    _isolate_settings(monkeypatch, env="true")
    constructed = _patch_live_providers(monkeypatch, theta_ok=False)
    data = fetch_live_market_data(["SPY"])
    assert constructed["yfinance"] == 1
    assert data.data_source == "yfinance (stocks-only)"
    assert data.underlying_prices["SPY"] == 5.0


def test_live_adapter_does_not_use_yfinance_when_theta_is_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.market.live_market_adapter import fetch_live_market_data

    _isolate_settings(monkeypatch, env="true")
    constructed = _patch_live_providers(monkeypatch, theta_ok=True)
    data = fetch_live_market_data(["SPY"])
    assert constructed["yfinance"] == 0
    assert data.data_source == "ThetaTerminal"
