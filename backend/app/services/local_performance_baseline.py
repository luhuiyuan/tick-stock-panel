"""Bounded local-market snapshot; not proof of historical stock eligibility."""
from __future__ import annotations

import json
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


def build_local_baseline(data_dir: Path) -> FrozenSignalBaseline | None:
    calendar_path = data_dir / 'trading_calendar.json'
    if not calendar_path.is_file():
        return None
    dates = sorted({date.fromisoformat(day).isoformat() for day in json.loads(calendar_path.read_text())})
    root = data_dir / 'kline_daily_enriched'
    paths = [(day, root / f'date={day}' / 'part.parquet') for day in dates]
    available = [day for day, path in paths if path.is_file()]
    if len(available) < 100:
        return None
    days = tuple(day for day in dates if available[0] <= day <= available[-1])[-270:]
    files = [path for day, path in paths if day in days and path.is_file()]
    before = [dependency_digest(path) for path in files]
    panel = scan_enriched_parquet(files, hive_partitioning=False, parallel='none').collect(engine='streaming')
    if before != [dependency_digest(path) for path in files]:
        raise ValueError('本机日线读取期间发生变化，请重试')
    panel = panel.filter(pl.col('date').is_in([date.fromisoformat(day) for day in days])).sort('symbol', 'date')
    if panel.is_empty() or panel.select('symbol', 'date').is_duplicated().any():
        raise ValueError('本机日线快照为空或存在重复股票日期')
    panel = panel.with_columns(
        pl.col('open').alias('entry_open'), pl.col('close').alias('closing_value'),
        pl.all_horizontal([pl.col(c).is_finite() & (pl.col(c) > 0) for c in ('open', 'close')])
        .fill_null(False).alias('eligible'),
    )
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
    n = len(days)
    rules = {'min_events': 5, 'min_days': 3, 'min_coverage': .5, 'min_excess': 0.,
             'min_hit_rate': .5, 'min_segment_days': 3, 'min_supporting_segments': 1}

    def phase(start, validation, end):
        return {'train_start': days[start], 'validation_segments': [[days[validation], days[end]]], 'rules': rules}

    rights_path = rights_path_for(data_dir)
    rights_digest = dependency_digest(rights_path) if rights_path.is_file() else None
    return FrozenSignalBaseline(artifact.relative_to(data_dir).as_posix(), digest, LOCAL_NOTICE, days,
                                phase(n // 5, n * 7 // 20, n // 2 - 1),
                                {**phase(n // 2, n * 3 // 4, n - 1),
                                 'limits': {'max_thresholds': 4, 'max_pairs': 2, 'max_review': 6}}, local=True,
                                local_limit_policy=POLICY, local_limit_rights_sha256=rights_digest)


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
