from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.backtest.engine import history_load_dates, history_load_start
from app.backtest import matrix as matrix_module
from app.backtest.matrix import load_market_data_matrix_from_parquet
from app.repository.storage import enriched_partition_dates


def _write_partition(root, day: date, *, include_close: bool = True) -> None:
    partition = root / f"date={day.isoformat()}"
    partition.mkdir(parents=True, exist_ok=True)
    data = {
        "symbol": ["000001.SZ"],
        "date": [day],
        "open": [10.0],
        "high": [10.0],
        "low": [10.0],
        "volume": [1000.0],
    }
    if include_close:
        data["close"] = [10.0]
    pl.DataFrame(data).write_parquet(partition / "part.parquet")


def test_enriched_partition_dates_matches_part_file_presence_and_filters(tmp_path):
    root = tmp_path / "kline_daily_enriched"
    days = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
    _write_partition(root, days[0])
    (root / f"date={days[1].isoformat()}").mkdir(parents=True)
    _write_partition(root, days[2])
    (root / "date=not-a-date").mkdir()
    (root / "date=not-a-date" / "part.parquet").write_bytes(b"")

    assert enriched_partition_dates(tmp_path, "stock") == [days[0], days[2]]
    assert enriched_partition_dates(tmp_path, "stock", start=days[1], end=days[2]) == [days[2]]
    assert enriched_partition_dates(tmp_path, "etf") == []


def test_history_load_start_reuses_supplied_partition_dates(tmp_path, monkeypatch):
    root = tmp_path / "kline_daily_enriched"
    for offset in range(8):
        _write_partition(root, date(2024, 1, 2) + timedelta(days=offset))
    engine = SimpleNamespace(repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)))
    dates = history_load_dates(engine, date(2024, 1, 20), "stock")
    assert dates == [date(2024, 1, 2) + timedelta(days=offset) for offset in range(8)]

    expected = history_load_start(
        engine, date(2024, 1, 20), "stock", 3, minimum_days=1,
    )

    import app.services.mining_preflight as preflight

    def fail_scan(*args, **kwargs):
        raise AssertionError("partition dates should be reused")

    monkeypatch.setattr(preflight, "enriched_partition_dates", fail_scan)
    actual = history_load_start(
        engine, date(2024, 1, 20), "stock", 3, minimum_days=1, partition_dates=dates,
    )
    assert actual == expected == date(2024, 1, 7)


def test_cache_hit_still_rejects_missing_source_columns_even_with_generation(tmp_path, monkeypatch):
    root = tmp_path / "kline_daily_enriched"
    day = date(2024, 2, 1)
    _write_partition(root, day)
    cache_root = tmp_path / "matrix_cache"
    first = load_market_data_matrix_from_parquet(
        root, day, day, field_columns=set(), cache_root=cache_root,
        source_generation="generation-a",
    )
    assert first.cache_status == "built"

    _write_partition(root, day, include_close=False)
    with pytest.raises(ValueError, match="missing columns"):
        load_market_data_matrix_from_parquet(
            root, day, day, field_columns=set(), cache_root=cache_root,
            source_generation="generation-a",
        )


def _write_week_before_weekend(root) -> list[date]:
    days = [
        date(2026, 12, 21),
        date(2026, 12, 22),
        date(2026, 12, 23),
        date(2026, 12, 24),
        date(2026, 12, 25),
        date(2026, 12, 28),
    ]
    for day in days:
        _write_partition(root, day)
    return days


def _spy_dataset_calls(monkeypatch) -> list[int]:
    calls: list[int] = []
    original = matrix_module.pads.dataset

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(matrix_module.pads, "dataset", counted)
    return calls


def test_exact_cache_hit_with_weekend_end_skips_dataset_scan(tmp_path, monkeypatch):
    root = tmp_path / "kline_daily_enriched"
    _write_week_before_weekend(root)
    cache_root = tmp_path / "matrix_cache"
    sunday = date(2026, 12, 27)
    first = load_market_data_matrix_from_parquet(
        root, date(2026, 12, 21), sunday, field_columns=set(), cache_root=cache_root,
    )
    assert first.cache_status == "built"
    calls = _spy_dataset_calls(monkeypatch)
    second = load_market_data_matrix_from_parquet(
        root, date(2026, 12, 21), sunday, field_columns=set(), cache_root=cache_root,
    )
    assert second.cache_status == "exact"
    assert second.timestamp_labels == first.timestamp_labels
    assert calls == []


def test_covering_cache_hit_with_weekend_end_skips_dataset_scan(tmp_path, monkeypatch):
    root = tmp_path / "kline_daily_enriched"
    _write_week_before_weekend(root)
    cache_root = tmp_path / "matrix_cache"
    broad = load_market_data_matrix_from_parquet(
        root, date(2026, 12, 21), date(2026, 12, 28),
        field_columns=set(), cache_root=cache_root,
    )
    assert broad.cache_status == "built"
    calls = _spy_dataset_calls(monkeypatch)
    narrow = load_market_data_matrix_from_parquet(
        root, date(2026, 12, 21), date(2026, 12, 27),
        field_columns=set(), cache_root=cache_root,
    )
    assert narrow.cache_status == "covering"
    assert narrow.timestamp_labels == broad.timestamp_labels[:-1]
    assert calls == []


def test_weekend_end_cache_hit_validates_last_published_partition_schema(tmp_path, monkeypatch):
    root = tmp_path / "kline_daily_enriched"
    _write_week_before_weekend(root)
    cache_root = tmp_path / "matrix_cache"
    sunday = date(2026, 12, 27)
    first = load_market_data_matrix_from_parquet(
        root, date(2026, 12, 21), sunday,
        field_columns=set(), cache_root=cache_root, source_generation="generation-a",
    )
    assert first.cache_status == "built"

    _write_partition(root, date(2026, 12, 25), include_close=False)
    calls = _spy_dataset_calls(monkeypatch)
    with pytest.raises(ValueError, match="missing columns"):
        load_market_data_matrix_from_parquet(
            root, date(2026, 12, 21), sunday,
            field_columns=set(), cache_root=cache_root, source_generation="generation-a",
        )
    assert calls == []
