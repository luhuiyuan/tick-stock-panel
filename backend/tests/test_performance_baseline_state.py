from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
from fastapi import FastAPI

from app.services import preferences
from app.services.local_performance_baseline import build_local_baseline_with_report
from app.services.performance_baseline_state import (
    ensure_performance_baseline,
    load_local_baseline_index,
    save_local_baseline_index,
)


def _write_days(root, count: int, symbols=('A', 'B')):
    days = [date(2024, 1, 1) + timedelta(days=index) for index in range(count)]
    for day in days:
        partition = root / 'kline_daily_enriched' / f'date={day.isoformat()}'
        partition.mkdir(parents=True)
        frame = pl.DataFrame({
            'symbol': list(symbols),
            'date': [day] * len(symbols),
            'open': [10.0] * len(symbols),
            'high': [10.5] * len(symbols),
            'low': [9.5] * len(symbols),
            'close': [10.2] * len(symbols),
            'volume': [1_000.0] * len(symbols),
            'amount': [10_000.0] * len(symbols),
            'raw_close': [10.2] * len(symbols),
            'raw_high': [10.5] * len(symbols),
            'raw_low': [9.5] * len(symbols),
            'turnover_rate': [1.0] * len(symbols),
            'consecutive_limit_ups': [0] * len(symbols),
            'consecutive_limit_downs': [0] * len(symbols),
            'quote_ts': [0] * len(symbols),
        }, schema_overrides={'consecutive_limit_ups': pl.UInt32, 'consecutive_limit_downs': pl.UInt32,
                             'quote_ts': pl.Int64})
        frame.write_parquet(partition / 'part.parquet')
    return days


def test_local_baseline_index_roundtrip_and_reuse(tmp_path, monkeypatch):
    _write_days(tmp_path, 200)
    baseline, report = build_local_baseline_with_report(
        tmp_path, start='2024-01-11', end='2024-05-30')
    assert baseline is not None
    version = baseline.snapshot()[0]
    save_local_baseline_index(
        tmp_path, baseline, report, start='2024-01-11', end='2024-05-30',
        latest_daily_date=date(2024, 5, 30))

    loaded = load_local_baseline_index(
        tmp_path, start='2024-01-11', end='2024-05-30',
        latest_daily_date=date(2024, 5, 30))
    assert loaded is not None
    restored, restored_report = loaded
    assert restored.snapshot()[0] == version
    assert restored_report['days'] == report['days']

    # 日线日期变了 → 索引失效，必须重建。
    assert load_local_baseline_index(
        tmp_path, start='2024-01-11', end='2024-05-30',
        latest_daily_date=date(2024, 6, 3)) is None

    app = FastAPI()
    app.state.performance_baseline = None
    app.state.performance_baseline_key = None
    app.state.performance_baseline_report = {}
    app.state.verified_signal_baseline = None
    app.state.repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        latest_daily_date=lambda: date(2024, 5, 30),
    )
    monkeypatch.setattr(preferences, 'get_performance_baseline_range',
                        lambda: ('2024-01-11', '2024-05-30'))

    # 命中磁盘索引时不再调用构建函数。
    import app.services.local_performance_baseline as builder

    monkeypatch.setattr(builder, 'build_local_baseline_with_report',
                        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('不应重建')))
    baseline2 = ensure_performance_baseline(app, build_timeout=0.1)
    assert baseline2 is not None
    assert app.state.verified_signal_baseline is baseline2
    assert app.state.performance_baseline_key == (
        '2024-01-11', '2024-05-30', str(date(2024, 5, 30)))


def test_ensure_baseline_syncs_signal_version_preference(tmp_path, monkeypatch):
    _write_days(tmp_path, 200)
    baseline, report = build_local_baseline_with_report(
        tmp_path, start='2024-01-11', end='2024-05-30')
    save_local_baseline_index(
        tmp_path, baseline, report, start='2024-01-11', end='2024-05-30',
        latest_daily_date=date(2024, 5, 30))
    app = FastAPI()
    app.state.performance_baseline = None
    app.state.performance_baseline_key = None
    app.state.performance_baseline_report = {}
    app.state.verified_signal_baseline = None
    app.state.repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        latest_daily_date=lambda: date(2024, 5, 30),
    )
    monkeypatch.setattr(preferences, 'get_performance_baseline_range',
                        lambda: ('2024-01-11', '2024-05-30'))
    stored = {'value': 'stale-baseline'}
    monkeypatch.setattr(preferences, 'get_performance_signal_baseline', lambda: stored['value'])
    monkeypatch.setattr(preferences, 'set_performance_signal_baseline', lambda v: stored.__setitem__('value', v))

    assert ensure_performance_baseline(app, build_timeout=0.1) is not None
    assert stored['value'] == baseline.snapshot()[0]
