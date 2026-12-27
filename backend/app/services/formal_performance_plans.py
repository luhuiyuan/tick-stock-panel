"""Reconcile a trusted, explicitly published candidate-strategy input."""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import replace
from datetime import date
from pathlib import Path

from app.backtest.performance_plans import SignalEvidence, prepare_strategy_plans
from app.backtest.performance_selection import SelectionRules
from app.backtest.snapshot import SnapshotDailySource
from app.backtest.strategy import StrategyBacktestConfig, StrategyBacktestService, _normalize_signal_name
from app.services.engine_jobs.daily_snapshot import DailySnapshotRef
from app.services.formal_performance_baseline import MANIFEST as SIGNAL_MANIFEST
from app.services.performance_catalog import collect_signals
from app.services.performance_queue import MAX_CONFIRM, PerformanceQueue, dependency_digest, verify_dependencies
from app.services.performance_signals import signal_key
from app.strategy import custom_signals

MANIFEST = SIGNAL_MANIFEST.with_name('strategy-v1.json')
FORMAT = 'tsp.performance.strategy-candidates.v1'
_FIELDS = {'format', 'signal_baseline', 'snapshot', 'start', 'end', 'sell', 'holding_days', 'costs',
           'selection', 'max_signals', 'max_pairs', 'dependencies'}
_SELL = {'exit_signals', 'stop_loss', 'take_profit', 'trailing_stop', 'trailing_take_profit_activate',
         'trailing_take_profit_drawdown', 'max_hold_days'}
_COSTS = {'fees_pct', 'commission_pct', 'stamp_tax_pct', 'slippage_bps'}


def _status(status, reason):
    return {'status': status, 'reason': reason}


def _read_release(data_dir, version, calendar):
    path = (data_dir / MANIFEST).resolve()
    if not path.is_relative_to(data_dir.resolve()):
        raise ValueError('策略研究清单必须位于数据目录内')
    try:
        raw = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    if (not isinstance(raw, dict) or set(raw) - {'initial_checks'} != _FIELDS or raw['format'] != FORMAT
            or raw['signal_baseline'] != version):
        raise ValueError('策略研究清单不完整或未绑定活动正式信号基准')
    start, end = raw['start'], raw['end']
    if start not in calendar or end not in calendar or start >= end:
        raise ValueError('策略研究窗口必须使用活动基准的交易日')
    n, pairs, tail = raw['max_signals'], raw['max_pairs'], raw['holding_days']
    if (type(n) is not int or type(pairs) is not int or not 1 <= n <= MAX_CONFIRM
            or not 0 <= pairs <= MAX_CONFIRM - n or type(tail) is not int or tail < 1):
        raise ValueError('策略研究数量或尾部观察天数无效')
    sell, costs, dependencies = raw['sell'], raw['costs'], raw['dependencies']
    if not isinstance(sell, dict) or set(sell) != _SELL or not isinstance(costs, dict) or set(costs) != _COSTS:
        raise ValueError('策略研究必须明确完整卖出规则与费用滑点')
    for key, value in costs.items():
        if (type(value) not in (int, float) or not math.isfinite(value)
                or not 0 <= value <= (10_000 if key == 'slippage_bps' else 1)):
            raise ValueError('策略研究费用滑点无效')
    if not _valid_dependencies(dependencies):
        raise ValueError('策略研究依赖未锁定')
    selection = SelectionRules(**raw['selection'])
    if type(selection.min_trades) is not int or type(selection.min_exit_days) is not int:
        raise ValueError('最少交易数和卖出日数必须为整数')
    config = StrategyBacktestConfig(
        strategy_id='', symbols=None, start=date.fromisoformat(start), end=date.fromisoformat(end),
        mode='full', entry_fill='open_t+1', exit_fill='open_t+1', holding_days=tail,
        snapshot=DailySnapshotRef.model_validate(raw['snapshot']), research_strategy=sell, **costs,
    )
    StrategyBacktestService(None, None)._resolve_strategy_definition(
        replace(config, research_strategy={**sell, 'entry_signals': ['signal_release_validation']}),
    )
    return raw, config, selection


def _valid_dependencies(dependencies):
    return isinstance(dependencies, dict) and all(
        isinstance(digest, str) and len(digest) == 64 and all(c in '0123456789abcdef' for c in digest)
        and key and not Path(key).is_absolute() and '..' not in Path(key).parts
        for key, digest in dependencies.items()
    )


def read_formal_initial_checks(data_dir, baseline):
    if baseline is None or baseline.local:
        return {}
    version, locked = baseline.snapshot()
    try:
        release = _read_release(data_dir, version, locked['calendar'])
        if release is None:
            return {}
        raw, template, rules = release
        checks = raw.get('initial_checks', {})
        if not isinstance(checks, dict):
            return {}
        common = {**raw['dependencies'], **locked['dependencies']}
        return {
            strategy_id: (entry['fingerprint'], replace(template, strategy_id=strategy_id, research_strategy=None),
                          {'signal_baseline': version, 'dependencies': {**common, **entry['dependencies']},
                           'rules': vars(rules)})
            for strategy_id, entry in checks.items()
            if isinstance(entry, dict) and set(entry) == {'fingerprint', 'dependencies'}
            and isinstance(entry['fingerprint'], str) and _valid_dependencies(entry['dependencies'])
            and all(common.get(key, digest) == digest for key, digest in entry['dependencies'].items())
        }
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return {}


def verify_initial_check_dependencies(data_dir, locked):
    dependencies = locked['dependencies']
    auxiliary = set((data_dir / 'instruments').rglob('*.parquet'))
    shares = data_dir / 'financials' / 'shares' / 'part.parquet'
    if shares.is_file():
        auxiliary.add(shares)
    if any(path.relative_to(data_dir).as_posix() not in dependencies for path in auxiliary):
        raise ValueError('正式初检的标的或股本资料未锁定')
    verify_dependencies(data_dir, dependencies)


def _qualified(store, version, limit):
    with store.connection() as db:
        pending = db.execute('''SELECT 1 FROM performance_versions v
            JOIN jobs j ON j.request_key=? || v.sequence
            WHERE v.kind='signal' AND v.is_current=1 AND j.kind='signal_assessment'
            AND json_extract(j.config,'$.baseline_version')=?
            AND j.state IN ('queued','running','cancelling') LIMIT 1''',
            (signal_key('signal_assessment', ''), version)).fetchone()
        if pending:
            return None
        return db.execute('''SELECT v.object_id,v.sequence,j.config FROM performance_versions v
            JOIN jobs j ON j.request_key=? || v.sequence AND j.kind='signal_assessment' AND j.state='succeeded'
            WHERE v.kind='signal' AND v.is_current=1 AND json_extract(j.config,'$.baseline_version')=?
            AND COALESCE(json_extract(j.config,'$.baseline.local'),0)=0
            AND json_extract(j.metrics,'$.outcome')='ok'
            AND json_extract(j.metrics,'$.primary.mean')>0
            ORDER BY v.object_id LIMIT ?''', (signal_key('signal_assessment', ''), version, limit)).fetchall()


def reconcile_formal_strategy_plans(store, baseline):
    if baseline.local:
        raise ValueError('本机初检不能作为正式候选输入')
    version, locked = baseline.snapshot()
    data_dir = store.root.parent
    try:
        release = _read_release(data_dir, version, locked['calendar'])
        if release is None:
            return _status('data_insufficient', '尚未发布正式策略研究快照和统一卖出规则。')
        raw, config, rules = release
        rows = _qualified(store, version, raw['max_signals'])
        if rows is None:
            return _status('waiting_for_signals', '正在等待本批标准信号初检结束。')
        if not rows:
            return _status('no_qualified_signals', '当前基准没有样本充足且触发后平均为正的原信号。')
        batch_input = json.dumps([raw, [(key, seq) for key, seq, _ in rows]], sort_keys=True, allow_nan=False)
        batch = 'formal:' + hashlib.sha256(batch_input.encode()).hexdigest()
        def existing_batch(db):
            return db.execute('SELECT 1 FROM performance_plans WHERE json_extract(payload,\'$.batch\')=? LIMIT 1',
                              (batch,)).fetchone()

        queue = PerformanceQueue(store)
        with store.connection() as db:
            if existing_batch(db):
                return _status('ready', '正式候选研究计划已登记；人工确认后才入队。')
        SnapshotDailySource.open(data_dir, config.snapshot).validate_config(config)
        dependencies = {**raw['dependencies'], **locked['dependencies'],
                        MANIFEST.as_posix(): dependency_digest(data_dir / MANIFEST)}
        # The existing snapshot engine may still read these repository tables.
        auxiliary = set((data_dir / 'instruments').rglob('*.parquet'))
        shares = data_dir / 'financials' / 'shares' / 'part.parquet'
        if shares.is_file():
            auxiliary.add(shares)
        if any(path.relative_to(data_dir).as_posix() not in dependencies for path in auxiliary):
            raise ValueError('快照执行所需的标的或股本资料未锁定')
        current = {row[1]: row for row in collect_signals(data_dir) if row[3] and row[4].get('enabled') is not False}
        columns = {_normalize_signal_name(custom_signals.resolve_column({**row[4], 'id': key})): key
                   for key, row in current.items()}

        def lock_signal(key):
            if key not in current:
                raise ValueError('冻结信号已不可用')
            payload = current[key][4]
            paths = [f'user_data/custom_signals/{item}.json' for item in (key, *payload.get('atoms', {}))]
            paths.extend(f'user_data/custom_factors/{item}.json' for item in payload.get('factors', {}))
            for path in paths:
                dependencies.setdefault(path, dependency_digest(data_dir / path))

        inputs = []
        for key, sequence, config_json in rows:
            signal = json.loads(config_json)['signal']
            if key not in current or current[key][4] != {k: v for k, v in signal.items() if k not in {'id', 'name'}}:
                raise ValueError('正式信号已改版，等待重检')
            lock_signal(key)
            column = _normalize_signal_name(custom_signals.resolve_column(signal))
            inputs.append(SignalEvidence(column, str(sequence), version, True, True, 'ok'))
        for column in config.research_strategy['exit_signals']:
            key = columns.get(_normalize_signal_name(column))
            if key is None:
                raise ValueError('卖出模板引用了不可锁定的日线信号')
            lock_signal(key)
        verify_dependencies(data_dir, dependencies)
        latest = {row[1]: row for row in collect_signals(data_dir)}
        if any(latest.get(key, (None,) * 5)[4] != current[key][4] for key in current if key in latest):
            raise ValueError('研究期间信号发生变化')
        template = hashlib.sha256(json.dumps([raw['sell'], raw['holding_days']], sort_keys=True).encode()).hexdigest()
        with store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            verify_dependencies(data_dir, dependencies)
            if not existing_batch(db):
                prepare_strategy_plans(queue, inputs, config=config, baseline=version, template=template, batch=batch,
                                       dependencies=dependencies, rules=rules, max_signals=raw['max_signals'],
                                       max_pairs=raw['max_pairs'], db=db)
            db.commit()
        return _status('ready', '正式候选研究计划已登记；人工确认后才入队。')
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        return _status('data_insufficient', f'正式策略研究输入未通过校验：{exc}')
