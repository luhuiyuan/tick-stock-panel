"""Bounded local-market snapshot; not proof of historical stock eligibility."""
from __future__ import annotations

from datetime import date
from pathlib import Path
from uuid import uuid4

import polars as pl

from app.parquet import scan_enriched_parquet
from app.services.local_signal_limits import POLICY
from app.services.performance_queue import dependency_digest
from app.services.performance_signals import FrozenSignalBaseline
from app.services.xdxr_ref import path_for as rights_path_for

LOCAL_NOTICE = '现有数据研究：使用本机可用日线，未核验历史股票池、ST、停牌或退市；不得作为正式初检或入库依据。'
DEFAULT_WINDOW_DAYS = 270
MAX_WINDOW_DAYS = 1500
MIN_WINDOW_DAYS = 100


def available_days(data_dir: Path) -> list[str]:
    """交易日直接取日线分区目录名，不依赖 trading_calendar.json。

    当天分区可能是盘中快照且会继续修订，回测窗口只用已完成交易日。
    """
    from app.market_time import cn_now

    root = data_dir / 'kline_daily_enriched'
    if not root.is_dir():
        return []
    today = cn_now().date()
    days: list[str] = []
    for path in root.glob('date=*'):
        if not (path / 'part.parquet').is_file():
            continue
        try:
            day = date.fromisoformat(path.name[5:])
        except ValueError:
            continue
        if day >= today:
            continue
        days.append(day.isoformat())
    return sorted(set(days))


def resolve_window(days: list[str], start: str | None = None,
                   end: str | None = None) -> tuple[list[str], str | None]:
    """起止日期都留空 = 最近 270 个交易日；只给一端时按该端向前/向后取窗口。"""
    if not days:
        return [], 'no_daily_data'
    window = days
    if end:
        try:
            end_day = date.fromisoformat(end).isoformat()
        except ValueError:
            return [], 'invalid_end'
        window = [day for day in window if day <= end_day]
        if not window:
            return [], 'end_before_data'
    if start:
        try:
            start_day = date.fromisoformat(start).isoformat()
        except ValueError:
            return [], 'invalid_start'
        window = [day for day in window if day >= start_day]
        if not window:
            return [], 'start_after_data'
    elif not end or len(window) > DEFAULT_WINDOW_DAYS:
        window = window[-DEFAULT_WINDOW_DAYS:]
    if len(window) < MIN_WINDOW_DAYS:
        return window, 'insufficient_trading_days'
    if len(window) > MAX_WINDOW_DAYS:
        return window, 'window_too_long'
    return window, None


def build_local_baseline_with_report(data_dir: Path, *, start: str | None = None,
                                     end: str | None = None) -> tuple[FrozenSignalBaseline | None, dict]:
    """用本机日线构建研究基准；返回 baseline 与可展示的窗口/覆盖率报告。"""
    days = available_days(data_dir)
    window, reason = resolve_window(days, start, end)
    report = {
        'start': window[0] if window else None, 'end': window[-1] if window else None,
        'days': len(window), 'coverage': None, 'rows': 0, 'eligible_rows': 0,
        'reason': reason, 'source': 'kline_daily_enriched',
    }
    if reason:
        return None, report
    root = data_dir / 'kline_daily_enriched'
    files = [root / f'date={day}' / 'part.parquet' for day in window]
    before = [dependency_digest(path) for path in files]
    panel = scan_enriched_parquet(files, hive_partitioning=False, parallel='none').collect(engine='streaming')
    if before != [dependency_digest(path) for path in files]:
        raise ValueError('本机日线读取期间发生变化，请重试')
    panel = panel.filter(pl.col('date').is_in([date.fromisoformat(day) for day in window])).sort('symbol', 'date')
    if panel.is_empty() or panel.select('symbol', 'date').is_duplicated().any():
        raise ValueError('本机日线快照为空或存在重复股票日期')
    panel = panel.with_columns(
        pl.col('open').alias('entry_open'), pl.col('close').alias('closing_value'),
        pl.all_horizontal([pl.col(c).is_finite() & (pl.col(c) > 0) for c in ('open', 'close')])
        .fill_null(False).alias('eligible'),
    )
    eligible = int(panel['eligible'].sum())
    report.update(rows=panel.height, eligible_rows=eligible,
                  coverage=round(eligible / panel.height, 4) if panel.height else 0.0)
    directory = data_dir / 'backtest_jobs' / 'research_baselines'
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / f'.{uuid4().hex}.tmp'
    try:
        panel.write_parquet(temporary, compression='zstd')
        digest = dependency_digest(temporary)
        artifact = directory / f'local-{digest}.parquet'
        temporary.replace(artifact)
    finally:
        temporary.unlink(missing_ok=True)
    n = len(window)
    rules = {'min_events': 5, 'min_days': 3, 'min_coverage': .5, 'min_segment_days': 3}

    def phase(start_index, validation, end_index):
        return {'train_start': window[start_index], 'validation_segments': [[window[validation], window[end_index]]],
                'rules': rules}

    # 信号初检是描述统计，没有拟合参数：整个窗口的每一天都进统计，不再从窗口里扣预热天数。
    # 指标（ma60 / 60 日均额一类）需要窗口之前的历史，由 performance_signals 在冻结窗口
    # 之外按信号实际回看长度补读行情，只参与滚动计算、不进统计——窗口与统计区间因此重合。
    # 扫参仍要拟合阈值，保留「训练段找阈值 + 末段独立复核」。
    report.update(assess_start=window[0], assess_end=window[-1], assess_days=n)
    rights_path = rights_path_for(data_dir)
    rights_digest = dependency_digest(rights_path) if rights_path.is_file() else None
    baseline = FrozenSignalBaseline(
        artifact.relative_to(data_dir).as_posix(), digest, LOCAL_NOTICE, tuple(window),
        {'train_start': None, 'validation_segments': [[window[0], window[-1]]], 'rules': rules},
        {**phase(n // 2, n * 3 // 4, n - 1),
         'limits': {'max_thresholds': 4, 'max_pairs': 2, 'max_review': 6}}, local=True,
        local_limit_policy=POLICY, local_limit_rights_sha256=rights_digest)
    return baseline, report


def build_local_baseline(data_dir: Path, *, start: str | None = None,
                         end: str | None = None) -> FrozenSignalBaseline | None:
    baseline, _ = build_local_baseline_with_report(data_dir, start=start, end=end)
    return baseline


def run_local_strategy(service, config, locked, data_dir, progress, cancel):
    from dataclasses import asdict

    from app.backtest.strategy import BacktestResultPolicy, PreparedPanelBacktest
    from app.services.performance_queue import verify_dependencies
    from app.services.performance_signals import local_signal_features
    from app.strategy.custom_signals import build_expressions, resolve_column

    verify_dependencies(data_dir, locked['dependencies'])
    inputs = locked['local_inputs']
    progress({'stage': 'read_frozen_facts'})
    panel = pl.read_parquet(data_dir / inputs['facts']).sort('symbol', 'date')
    definitions = inputs['signals']
    panel = local_signal_features(panel, definitions.values())
    expressions = []
    for column, signal in definitions.items():
        expr = build_expressions([signal], catalog=signal.get('atoms', {})).get(resolve_column(signal))
        if expr is None or not set(expr.meta.root_names()) <= set(panel.columns):
            raise ValueError(f'冻结日线缺少信号字段: {column}')
        expressions.append((expr & pl.col('eligible')).alias(column))
    # Reuse published limit-close counts as a proxy, not a historical ST check.
    panel = panel.with_columns(*expressions, pl.col('symbol').alias('name'),
                               (pl.col('consecutive_limit_ups') > 0).alias('signal_limit_up'),
                               (pl.col('consecutive_limit_downs') > 0).alias('signal_limit_down'))
    first, last = panel.select(pl.col('date').min().alias('first'), pl.col('date').max().alias('last')).row(0)
    prepared = PreparedPanelBacktest(service._matrix_prepare_signature(config), panel, frozenset(panel.columns),
                                     first, last, last, frozen_signals=frozenset(definitions) | {'signal_limit_up', 'signal_limit_down'})
    result = asdict(service.run(config, progress, cancel, prepared_panel=prepared,
                                result_policy=BacktestResultPolicy(include_benchmark=False, include_monte_carlo=False)))
    result['stats']['research_scope'] = {'warning': LOCAL_NOTICE, 'baseline': locked['baseline'], 'price_limits': 'published_limit_close_counts_proxy'}
    verify_dependencies(data_dir, locked['dependencies'])
    return result
