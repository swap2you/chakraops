# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""Fixture-only tests for the local ORATS hist cache and replay adapter.

No test in this module contacts ORATS. Refresh is exercised with an injected
HTTP callable, or with ``requests.get`` patched. Replay and walk-forward reads
use temporary Parquet files only.
"""

from __future__ import annotations

import logging
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from app.core.backtest.orats_hist_cache import (
    HIST_DAILY_FIELDS,
    ORATS_HIST_DAILIES_SOURCE,
    OratsHistCache,
    OratsHistCacheError,
    OratsReplayCacheMiss,
    default_cache_dir,
)
from app.core.backtest.orats_replay_datasource import OratsReplayDataSource
from app.core.backtest.r40.walk_forward import run_walk_forward
from app.core.config import orats_secrets
from app.core.orats.endpoints import PATH_HIST_DAILIES

REPO_ROOT = Path(__file__).resolve().parents[2]
R40_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "r40"
FIXTURE_TOKEN = "unit-test-orats-token"
FETCHED_AT = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
WINDOWS = {
    "train_start": "2024-01-01",
    "train_end": "2024-06-30",
    "oos_start": "2024-07-01",
    "oos_end": "2024-12-31",
}


def _forbid_live_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    import requests

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("live ORATS network call")

    monkeypatch.setattr(requests, "get", _boom)
    monkeypatch.setattr(requests.sessions.Session, "request", _boom)


def _forbid_token_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("token lookup during replay")

    monkeypatch.setattr(orats_secrets, "get_orats_token", _boom)


def _eligible(trade_date: str, *, close: float = 150.0, regime: str = "RISK_ON") -> dict:
    return {
        "trade_date": trade_date,
        "open": close - 1,
        "high": close + 1,
        "low": close - 2,
        "close": close,
        "volume": 2_000_000,
        "iv_rank": 40,
        "regime": regime,
    }


def _response(rows: list[dict]) -> object:
    class _Resp:
        status_code = 200

        def json(self) -> dict:
            return {"data": rows}

    return _Resp()


def test_hist_fields_match_production_daily_provider() -> None:
    from app.core.eligibility.providers.orats_daily_provider import ORATS_DAILY_FIELDS

    assert ",".join(HIST_DAILY_FIELDS) == ORATS_DAILY_FIELDS
    assert PATH_HIST_DAILIES == "/hist/dailies"
    assert ORATS_HIST_DAILIES_SOURCE.endswith(PATH_HIST_DAILIES)
    assert "token" not in ORATS_HIST_DAILIES_SOURCE


def test_default_cache_dir_is_gitignored() -> None:
    cache_dir = default_cache_dir()
    assert cache_dir == REPO_ROOT / "out" / "research" / "orats_hist_dailies"
    assert OratsHistCache().cache_dir == cache_dir
    for probe in (cache_dir / "AAPL" / "dailies.parquet", cache_dir / "manifest.json"):
        completed = subprocess.run(
            ["git", "check-ignore", "-q", "--", str(probe)],
            cwd=REPO_ROOT,
            check=False,
        )
        assert completed.returncode == 0


def test_parquet_roundtrip_duckdb_query_and_provenance(tmp_path: Path) -> None:
    cache = OratsHistCache(tmp_path / "cache")
    entry = cache.write_dailies(
        "aapl",
        [
            _eligible("2024-01-03", close=152.0),
            _eligible("2024-01-02", close=150.0),
        ],
        fetched_at=FETCHED_AT,
    )
    cache.write_dailies(
        "MSFT",
        [_eligible("2024-01-02", close=300.0)],
        fetched_at=FETCHED_AT,
    )

    assert (cache.cache_dir / "AAPL" / "dailies.parquet").is_file()
    assert list(cache.cache_dir.rglob("*.db")) == []
    assert list(cache.cache_dir.rglob("*.duckdb")) == []

    assert entry["symbol"] == "AAPL"
    assert entry["source"] == ORATS_HIST_DAILIES_SOURCE
    assert entry["fetched_at"] == FETCHED_AT.isoformat()
    assert entry["row_count"] == 2
    stored = cache.symbol_provenance("AAPL")
    assert stored["symbol"] == "AAPL"
    assert stored["source"] == ORATS_HIST_DAILIES_SOURCE
    assert stored["fetched_at"] == FETCHED_AT.isoformat()
    assert stored["row_count"] == 2
    manifest_text = cache.manifest_path().read_text(encoding="utf-8")
    for key in ("fetched_at", "source", "symbol", "row_count"):
        assert key in manifest_text
    assert "MSFT" in manifest_text

    rows = cache.query_dailies(symbol="AAPL")
    assert [row["trade_date"] for row in rows] == [date(2024, 1, 2), date(2024, 1, 3)]
    assert rows[0]["close"] == 150.0
    assert rows[0]["open"] == 149.0
    assert rows[0]["high"] == 151.0
    assert rows[0]["low"] == 148.0
    assert rows[0]["volume"] == 2_000_000
    assert rows[0]["iv_rank"] == 40.0
    assert rows[0]["regime"] == "RISK_ON"

    window = cache.query_dailies(symbol="AAPL", start=date(2024, 1, 3), end=date(2024, 1, 3))
    assert len(window) == 1
    assert window[0]["close"] == 152.0

    summary = cache.summarize_symbol("AAPL")
    assert summary["row_count"] == 2
    assert summary["avg_close"] == 151.0
    assert summary["trade_date_min"] == date(2024, 1, 2)
    assert summary["trade_date_max"] == date(2024, 1, 3)
    assert summary["symbol"] == "AAPL"


def test_raw_orats_aliases_and_duplicate_dates(tmp_path: Path) -> None:
    cache = OratsHistCache(tmp_path / "cache")
    cache.write_dailies(
        "SPY",
        [
            {
                "ticker": "spy",
                "tradeDate": "2024-06-03",
                "openPx": 500,
                "hiPx": 505,
                "loPx": 495,
                "clsPx": 502,
                "stockVolu": "2500000",
                "ivRank1y": 33,
                "regime": "risk_on",
            }
        ],
        fetched_at=FETCHED_AT,
    )
    row = cache.query_dailies(symbol="SPY")[0]
    assert row["trade_date"] == date(2024, 6, 3)
    assert row["open"] == 500.0
    assert row["high"] == 505.0
    assert row["low"] == 495.0
    assert row["close"] == 502.0
    assert row["volume"] == 2_500_000
    assert row["iv_rank"] == 33.0
    assert row["regime"] == "RISK_ON"

    cache.write_dailies(
        "QQQ",
        [
            {"trade_date": "2024-01-02", "close": 1, "volume": 1},
            {"trade_date": "2024-01-02", "close": 2, "volume": 2},
        ],
    )
    deduped = cache.query_dailies(symbol="QQQ")
    assert len(deduped) == 1
    assert deduped[0]["close"] == 2.0
    assert cache.symbol_provenance("QQQ")["row_count"] == 1

    with pytest.raises(OratsHistCacheError, match="does not match"):
        cache.write_dailies("IBM", [{"ticker": "AAPL", "tradeDate": "2024-01-02", "clsPx": 10}])


def test_symbol_rewrite_keeps_other_symbols(tmp_path: Path) -> None:
    cache = OratsHistCache(tmp_path / "cache")
    cache.write_dailies("MSFT", [_eligible("2024-01-02", close=300.0)], fetched_at=FETCHED_AT)
    cache.write_dailies("AAPL", [_eligible("2024-01-02")], fetched_at=FETCHED_AT)
    cache.write_dailies(
        "AAPL",
        [_eligible("2024-01-02"), _eligible("2024-01-03")],
        fetched_at=FETCHED_AT,
    )
    assert cache.symbol_provenance("AAPL")["row_count"] == 2
    assert cache.symbol_provenance("MSFT")["row_count"] == 1
    assert len(cache.query_dailies(symbol="MSFT")) == 1


def test_replay_snapshot_dates_and_regime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_live_transport(monkeypatch)
    _forbid_token_lookup(monkeypatch)
    cache = OratsHistCache(tmp_path / "cache")
    cache.write_dailies(
        "AAPL",
        [_eligible("2024-01-02", close=150.0), _eligible("2024-01-03", close=152.0)],
        fetched_at=FETCHED_AT,
    )
    cache.write_dailies("MSFT", [_eligible("2024-01-02", close=300.0)], fetched_at=FETCHED_AT)

    replay = OratsReplayDataSource(cache)
    assert replay.manual_only is True
    assert replay.performs_network_io is False
    assert replay.list_dates() == [date(2024, 1, 2), date(2024, 1, 3)]

    snapshot = replay.get_snapshot(date(2024, 1, 2))
    assert set(snapshot) == {"AAPL", "MSFT"}
    assert snapshot["AAPL"]["price"] == 150.0
    assert snapshot["AAPL"]["close"] == 150.0
    assert snapshot["AAPL"]["volume"] == 2_000_000
    assert snapshot["AAPL"]["iv_rank"] == 40.0
    assert snapshot["MSFT"]["price"] == 300.0
    assert replay.get_regime(date(2024, 1, 2)) == "RISK_ON"

    both = OratsReplayDataSource(cache, symbols=["aapl", "MSFT"])
    assert both.list_dates() == [date(2024, 1, 2)]
    limited = both.get_snapshot(date(2024, 1, 2))
    assert set(limited) == {"AAPL", "MSFT"}


def test_replay_fails_closed_without_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_live_transport(monkeypatch)
    _forbid_token_lookup(monkeypatch)
    cache = OratsHistCache(tmp_path / "cache")
    assert cache.query_dailies() == []
    assert cache.list_trade_dates() == []

    empty = OratsReplayDataSource(cache)
    assert empty.list_dates() == []
    with pytest.raises(OratsReplayCacheMiss, match="does not call the network"):
        empty.get_snapshot(date(2024, 1, 2))
    with pytest.raises(OratsReplayCacheMiss, match="does not call the network"):
        empty.get_regime(date(2024, 1, 2))
    with pytest.raises(OratsReplayCacheMiss, match="does not call the network"):
        cache.symbol_provenance("AAPL")
    with pytest.raises(OratsReplayCacheMiss, match="does not call the network"):
        cache.summarize_symbol("AAPL")

    cache.write_dailies("AAPL", [_eligible("2024-01-02")], fetched_at=FETCHED_AT)
    partial = OratsReplayDataSource(cache, symbols=["AAPL", "MSFT"])
    with pytest.raises(OratsReplayCacheMiss, match="MSFT") as missing:
        partial.get_snapshot(date(2024, 1, 2))
    assert "does not call the network" in str(missing.value)
    assert partial.list_dates() == []

    with pytest.raises(OratsHistCacheError, match="non-empty"):
        OratsReplayDataSource(cache, symbols=[])
    with pytest.raises(OratsHistCacheError, match="unique"):
        OratsReplayDataSource(cache, symbols=["AAPL", "aapl"])
    with pytest.raises(OratsHistCacheError, match="Invalid symbol"):
        cache.write_dailies("../AAPL", [_eligible("2024-01-02")])


def test_regime_missing_or_conflicting_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_live_transport(monkeypatch)
    _forbid_token_lookup(monkeypatch)
    cache = OratsHistCache(tmp_path / "cache")
    cache.write_dailies(
        "AAPL",
        [_eligible("2024-01-02", regime="")],
        fetched_at=FETCHED_AT,
    )
    replay = OratsReplayDataSource(cache, symbols=["AAPL"])
    assert replay.get_snapshot(date(2024, 1, 2))["AAPL"]["price"] == 150.0
    assert replay.get_regime(date(2024, 1, 2)) == "UNKNOWN"

    cache.write_dailies("AAPL", [_eligible("2024-01-02", regime="RISK_ON")], fetched_at=FETCHED_AT)
    cache.write_dailies("MSFT", [_eligible("2024-01-02", regime="RISK_OFF")], fetched_at=FETCHED_AT)
    mixed = OratsReplayDataSource(cache)
    assert mixed.get_regime(date(2024, 1, 2)) == "UNKNOWN"
    assert mixed.get_regime(date(2024, 1, 2)) != "RISK_ON"


def test_refresh_uses_token_without_persisting_or_logging_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _forbid_live_transport(monkeypatch)
    monkeypatch.setattr(orats_secrets, "ORATS_API_TOKEN", FIXTURE_TOKEN)
    seen: dict[str, object] = {}

    def http_get(url: str, params: dict, timeout: float) -> object:
        seen["url"] = url
        seen["params"] = dict(params)
        seen["timeout"] = timeout
        return _response(
            [
                {
                    "ticker": "AAPL",
                    "tradeDate": "2024-01-02",
                    "openPx": 149,
                    "hiPx": 151,
                    "loPx": 148,
                    "clsPx": 150,
                    "stockVolume": 2_000_000,
                    "ivRank": 40,
                },
                {
                    "tradeDate": "2024-01-03",
                    "clsPx": 152,
                    "stockVolume": 2_100_000,
                },
            ]
        )

    cache = OratsHistCache(tmp_path / "cache")
    with caplog.at_level(logging.INFO, logger="app.core.backtest.orats_hist_cache"):
        entry = cache.refresh_symbol("AAPL", http_get=http_get, fetched_at=FETCHED_AT, timeout_sec=7)

    assert seen["url"] == ORATS_HIST_DAILIES_SOURCE
    assert PATH_HIST_DAILIES in str(seen["url"])
    assert "backtest" not in str(seen["url"]).lower()
    params = seen["params"]
    assert isinstance(params, dict)
    assert params["ticker"] == "AAPL"
    assert params["fields"] == ",".join(HIST_DAILY_FIELDS)
    assert params["token"] == orats_secrets.get_orats_token()
    assert seen["timeout"] == 7
    assert entry["ingest"] == "orats_fetch"
    assert entry["source"] == ORATS_HIST_DAILIES_SOURCE
    assert entry["fetched_at"] == FETCHED_AT.isoformat()
    assert entry["symbol"] == "AAPL"
    assert entry["row_count"] == 2

    manifest = cache.manifest_path().read_text(encoding="utf-8")
    parquet = (cache.cache_dir / "AAPL" / "dailies.parquet").read_bytes()
    assert FIXTURE_TOKEN not in manifest
    assert FIXTURE_TOKEN.encode() not in parquet
    assert FIXTURE_TOKEN not in caplog.text
    rows = cache.query_dailies(symbol="AAPL")
    assert rows[0]["close"] == 150.0
    assert rows[0]["iv_rank"] == 40.0
    assert rows[1]["iv_rank"] is None
    assert rows[1]["volume"] == 2_100_000


def test_refresh_failure_does_not_leak_token_or_write_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(orats_secrets, "ORATS_API_TOKEN", FIXTURE_TOKEN)
    cache = OratsHistCache(tmp_path / "cache")

    class _Denied:
        status_code = 503

        def json(self) -> dict:
            raise AssertionError("error body must not be read")

    with pytest.raises(OratsHistCacheError, match="HTTP 503") as denied:
        cache.refresh_symbol("AAPL", http_get=lambda *_a, **_k: _Denied(), fetched_at=FETCHED_AT)
    assert FIXTURE_TOKEN not in str(denied.value)
    assert not cache.manifest_path().exists()

    def explode(url: str, params: dict, timeout: float) -> object:
        raise RuntimeError(f"boom token={params['token']} url={url}?token={params['token']}")

    with caplog.at_level(logging.ERROR, logger="app.core.backtest.orats_hist_cache"):
        with pytest.raises(OratsHistCacheError, match="fetch failed") as failed:
            cache.refresh_symbol("AAPL", http_get=explode)
    assert FIXTURE_TOKEN not in str(failed.value)
    assert FIXTURE_TOKEN not in caplog.text
    assert not (cache.cache_dir / "AAPL" / "dailies.parquet").exists()


def test_default_refresh_transport_is_patched_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import requests

    monkeypatch.setattr(orats_secrets, "ORATS_API_TOKEN", FIXTURE_TOKEN)
    called = {"n": 0}

    def fake_get(url: str, params: dict | None = None, timeout: float | None = None, **_kwargs: object) -> object:
        called["n"] += 1
        assert url == ORATS_HIST_DAILIES_SOURCE
        assert params is not None
        assert params["token"] == FIXTURE_TOKEN
        assert "backtest" not in url
        return _response(
            [{"tradeDate": "2024-01-02", "clsPx": 150, "stockVolume": 2_000_000, "ticker": "AAPL"}]
        )

    monkeypatch.setattr(requests, "get", fake_get)
    cache = OratsHistCache(tmp_path / "cache")
    entry = cache.refresh_symbol("AAPL", fetched_at=FETCHED_AT)
    assert called["n"] == 1
    assert entry["row_count"] == 1
    assert FIXTURE_TOKEN not in cache.manifest_path().read_text(encoding="utf-8")


def test_replay_after_refresh_makes_no_further_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(orats_secrets, "ORATS_API_TOKEN", FIXTURE_TOKEN)
    calls = {"n": 0}

    def http_get(url: str, params: dict, timeout: float) -> object:
        calls["n"] += 1
        assert params["token"] == FIXTURE_TOKEN
        assert "backtest" not in url
        return _response(
            [
                {
                    "ticker": "AAPL",
                    "tradeDate": "2024-01-02",
                    "clsPx": 150,
                    "stockVolume": 2_000_000,
                    "ivRank": 40,
                    "regime": "RISK_ON",
                }
            ]
        )

    cache = OratsHistCache(tmp_path / "cache")
    cache.refresh_symbol("AAPL", http_get=http_get, fetched_at=FETCHED_AT)
    assert calls["n"] == 1

    _forbid_live_transport(monkeypatch)
    _forbid_token_lookup(monkeypatch)
    replay = OratsReplayDataSource(cache, symbols=["AAPL"])
    assert replay.list_dates() == [date(2024, 1, 2)]
    assert replay.get_snapshot(date(2024, 1, 2))["AAPL"]["price"] == 150.0
    assert replay.get_regime(date(2024, 1, 2)) == "RISK_ON"
    assert calls["n"] == 1


def test_walk_forward_injected_replay_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_live_transport(monkeypatch)
    _forbid_token_lookup(monkeypatch)
    cache = OratsHistCache(tmp_path / "cache")
    cache.write_dailies(
        "AAPL",
        [_eligible("2024-01-02", close=150.0), _eligible("2024-08-01", close=155.0)],
        fetched_at=FETCHED_AT,
    )
    replay = OratsReplayDataSource(cache, symbols=["AAPL"])
    result = run_walk_forward(profile="balanced", data_source=replay, **WINDOWS)
    assert result.source == "injected_data_source"
    assert result.simulation is True
    assert result.manual_only is True
    assert result.label == "SIMULATION"
    assert result.train_metrics["trade_count"] == 1
    assert result.oos_metrics["trade_count"] == 1
    assert result.train_trades[0]["entry_date"] <= "2024-06-30"
    assert result.oos_trades[0]["entry_date"] >= "2024-07-01"
    assert result.oos_trades[0]["symbol"] == "AAPL"


def test_walk_forward_defaults_stay_on_fixture_and_csv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_live_transport(monkeypatch)
    _forbid_token_lookup(monkeypatch)
    fixture_result = run_walk_forward(profile="balanced", fixture_dir=R40_FIXTURE, **WINDOWS)
    assert fixture_result.source == "trades_fixture"
    assert fixture_result.train_metrics["trade_count"] == 5
    assert fixture_result.oos_metrics["trade_count"] == 5

    cache = OratsHistCache(tmp_path / "cache")
    cache.write_dailies("AAPL", [_eligible("2024-08-01")], fetched_at=FETCHED_AT)
    replay = OratsReplayDataSource(cache, symbols=["AAPL"])
    precedence = run_walk_forward(
        profile="balanced",
        fixture_dir=R40_FIXTURE,
        data_source=replay,
        **WINDOWS,
    )
    assert precedence.source == "trades_fixture"
    assert precedence.train_metrics["trade_count"] == 5

    monkeypatch.setattr("app.core.config.paths.BASE_DIR", tmp_path / "isolated")
    snap_dir = tmp_path / "snaps"
    snap_dir.mkdir()
    (snap_dir / "2024-01-02.csv").write_text(
        "symbol,price,volume,iv_rank\nAAPL,150,2000000,40\n",
        encoding="utf-8",
    )
    csv_result = run_walk_forward(profile="balanced", fixture_dir=snap_dir, **WINDOWS)
    assert csv_result.source == "phase5_snapshots"
    assert csv_result.train_metrics["trade_count"] == 1
    assert csv_result.oos_metrics["trade_count"] == 0
