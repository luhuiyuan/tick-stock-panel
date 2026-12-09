from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import performance_research
from app.services.local_performance_baseline import (
    build_local_baseline_with_report,
    resolve_window,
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


def test_local_baseline_derives_calendar_without_trading_calendar_file(tmp_path):
    days = _write_days(tmp_path, 300)

    baseline, report = build_local_baseline_with_report(tmp_path)

    assert baseline is not None
    assert report['reason'] is None
    assert len(baseline.calendar) == 270
    assert baseline.calendar[0] == days[30].isoformat()
    assert baseline.calendar[-1] == days[-1].isoformat()
    assert report['coverage'] == 1.0


def test_local_baseline_honours_explicit_range(tmp_path):
    days = _write_days(tmp_path, 200)

    baseline, report = build_local_baseline_with_report(
        tmp_path, start=days[10].isoformat(), end=days[130].isoformat())

    assert baseline is not None
    assert baseline.calendar[0] == days[10].isoformat()
    assert baseline.calendar[-1] == days[130].isoformat()
    assert report['days'] == 121


def test_assessment_scores_every_day_in_window(tmp_path):
    """初检是描述统计：指标预热用窗口外行情，窗口内每一天都进统计。"""
    _write_days(tmp_path, 300)

    baseline, report = build_local_baseline_with_report(tmp_path)

    calendar = baseline.calendar
    assert baseline.assessment['train_start'] is None
    assert baseline.assessment['validation_segments'] == [[calendar[0], calendar[-1]]]
    assert report['assess_days'] == len(calendar) == 270
    assert report['assess_start'] == calendar[0] and report['assess_end'] == calendar[-1]
    # 扫参要拟合阈值，仍保留「训练段找阈值 + 末段独立复核」。
    assert baseline.scan['train_start'] == calendar[len(calendar) // 2]
    assert baseline.scan['validation_segments'][-1][1] == calendar[-1]


def test_local_baseline_reports_short_window(tmp_path):
    days = _write_days(tmp_path, 120)

    baseline, report = build_local_baseline_with_report(
        tmp_path, start=days[0].isoformat(), end=days[50].isoformat())

    assert baseline is None
    assert report['reason'] == 'insufficient_trading_days'
    assert report['days'] == 51


def test_resolve_window_rejects_over_limit():
    days = [date(2020, 1, 1) + timedelta(days=index) for index in range(1601)]
    values = [day.isoformat() for day in days]

    window, reason = resolve_window(values, start=values[0], end=values[-1])

    assert reason == 'window_too_long'
    assert len(window) == 1601


def test_resolve_window_defaults_to_last_270_days():
    days = [date(2020, 1, 1) + timedelta(days=index) for index in range(400)]
    values = [day.isoformat() for day in days]

    window, reason = resolve_window(values)

    assert reason is None
    assert len(window) == 270
    assert window[-1] == values[-1]


def _client(tmp_path):
    app = FastAPI()
    app.state.performance_baseline = None
    app.state.performance_baseline_report = {'reason': 'not_built'}
    app.state.verified_signal_baseline = None
    app.state.repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        latest_daily_date=lambda: date(2024, 12, 31),
    )
    app.include_router(performance_research.router)
    app.dependency_overrides[performance_research.require_management] = lambda: None
    return TestClient(app)


def test_settings_save_rebuilds_baseline_with_range(tmp_path, monkeypatch):
    from app import config

    monkeypatch.setattr(config.settings, 'data_dir', tmp_path)
    days = _write_days(tmp_path, 200)
    client = _client(tmp_path)

    response = client.put('/api/performance-research/settings', json={
        'start': days[20].isoformat(), 'end': days[140].isoformat()})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload['baseline']['start'] == days[20].isoformat()
    assert payload['baseline']['end'] == days[140].isoformat()
    assert payload['baseline']['days'] == 121
    assert payload['baseline']['local'] is True
    # 统计区间就是基准窗口，不再因指标预热而少几天。
    assert payload['baseline']['assessed']['days'] == 121
    assert payload['baseline']['assessed']['start'] == days[20].isoformat()

    settings = client.get('/api/performance-research/settings').json()
    assert settings['start'] == days[20].isoformat()
    assert settings['end'] == days[140].isoformat()


def test_settings_reject_inverted_range(tmp_path, monkeypatch):
    from app import config

    monkeypatch.setattr(config.settings, 'data_dir', tmp_path)
    days = _write_days(tmp_path, 200)
    client = _client(tmp_path)

    response = client.put('/api/performance-research/settings', json={
        'start': days[100].isoformat(), 'end': days[10].isoformat()})

    assert response.status_code == 400
