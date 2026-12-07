import json
from datetime import date, timedelta

import polars as pl

from app.services.backtest_job_store import BacktestJobStore
from app.services.formal_performance_baseline import (
    FORMAT as SIGNAL_FORMAT,
    MANIFEST as SIGNAL_MANIFEST,
    load_formal_baseline,
)
from app.services.formal_performance_plans import FORMAT, MANIFEST, reconcile_formal_strategy_plans
from app.services.performance_queue import PerformanceQueue, dependency_digest


def _baseline(data_dir):
    manifest = data_dir / SIGNAL_MANIFEST
    manifest.parent.mkdir(parents=True, exist_ok=True)
    facts_path = manifest.with_name('facts.parquet')
    days = [date(2025, 1, 2) + timedelta(days=index) for index in range(20)]
    pl.DataFrame({
        'symbol': ['000001.SZ'] * len(days), 'date': days,
        'listed_sessions': list(range(20, 40)), 'is_st': False, 'suspended': False,
        'delisted': False, 'eligible': True, 'entry_open': 10.0,
        'closing_value': 10.0, 'value_source': 'market_close',
    }).with_columns(pl.col('listed_sessions').cast(pl.Int32)).write_parquet(facts_path)
    calendar = [day.isoformat() for day in days]
    rules = {'min_events': 1, 'min_days': 1, 'min_coverage': 0.9, 'min_excess': 0.0,
             'min_hit_rate': 0.5, 'min_segment_days': 1, 'min_supporting_segments': 1}
    manifest.write_text(json.dumps({
        'format': SIGNAL_FORMAT, 'facts': facts_path.relative_to(data_dir).as_posix(),
        'sha256': dependency_digest(facts_path), 'sources': dict.fromkeys(
            ('universe', 'listing', 'risk_warning', 'suspension', 'delisting', 'valuation',
             'prices_factors', 'calendar'), 'test fixture'),
        'calendar': calendar, 'universe_counts': dict.fromkeys(calendar, 1),
        'assessment': {'train_start': calendar[0], 'validation_segments': [[calendar[1], calendar[8]]], 'rules': rules},
        'scan': {'train_start': calendar[9], 'validation_segments': [[calendar[10], calendar[-1]]],
                 'rules': rules, 'limits': {'max_thresholds': 2, 'max_pairs': 1, 'max_review': 2}},
    }), encoding='utf-8')
    return load_formal_baseline(data_dir)


def test_missing_strategy_release_does_not_generate_or_enqueue(tmp_path):
    baseline = _baseline(tmp_path)
    store = BacktestJobStore(tmp_path)
    result = reconcile_formal_strategy_plans(store, baseline)
    assert result['status'] == 'data_insufficient'
    assert result['reason']
    assert PerformanceQueue(store).list() == []
    with store.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0] == 0


def test_invalid_strategy_release_is_reported_without_creating_jobs(tmp_path):
    baseline = _baseline(tmp_path)
    version = baseline.snapshot()[0]
    path = tmp_path / MANIFEST
    path.write_text(json.dumps({'format': FORMAT, 'signal_baseline': version}), encoding='utf-8')
    store = BacktestJobStore(tmp_path)
    result = reconcile_formal_strategy_plans(store, baseline)
    assert result['status'] == 'data_insufficient'
    assert '未通过校验' in result['reason']
    assert PerformanceQueue(store).list() == []
    with store.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0] == 0


def test_reconciled_formal_plan_waits_for_human_confirmation(tmp_path, monkeypatch):
    from app.backtest.performance_selection import SelectionRules
    from app.backtest.strategy import StrategyBacktestConfig
    from app.services.engine_jobs.daily_snapshot import DailySnapshotRef
    from app.services import formal_performance_plans as plans

    baseline = _baseline(tmp_path)
    version, locked = baseline.snapshot()
    signal_path = tmp_path / 'user_data' / 'custom_signals' / 'alpha.json'
    signal_path.parent.mkdir(parents=True)
    signal_path.write_text('{"id":"alpha"}', encoding='utf-8')
    manifest = tmp_path / MANIFEST
    manifest.write_text('{}', encoding='utf-8')
    sell = {'exit_signals': [], 'stop_loss': None, 'take_profit': None, 'trailing_stop': None,
            'trailing_take_profit_activate': None, 'trailing_take_profit_drawdown': None, 'max_hold_days': 5}
    config = StrategyBacktestConfig(
        strategy_id='', symbols=None, start=date.fromisoformat(locked['calendar'][1]),
        end=date.fromisoformat(locked['calendar'][-1]), mode='full', entry_fill='open_t+1',
        exit_fill='open_t+1', snapshot=DailySnapshotRef(job_id='a' * 64, node_id='daily', snapshot_id='b' * 64),
        research_strategy=sell,
    )
    release = {
        'signal_baseline': version, 'start': locked['calendar'][1], 'end': locked['calendar'][-1],
        'max_signals': 1, 'max_pairs': 0, 'sell': sell, 'holding_days': 5, 'dependencies': {},
    }
    monkeypatch.setattr(plans, '_read_release', lambda *_: (release, config, SelectionRules(5, 2, 0, 0, .01, .05)))
    monkeypatch.setattr(plans, '_qualified', lambda *_: [('alpha', 7, json.dumps({
        'signal': {'id': 'alpha', 'name': 'Alpha', 'conditions': []},
    }))])
    monkeypatch.setattr(plans, 'collect_signals', lambda *_: [('signal', 'alpha', 'Alpha', True, {'conditions': []})])

    class Snapshot:
        def validate_config(self, _config):
            return None

    monkeypatch.setattr(plans.SnapshotDailySource, 'open', lambda *_: Snapshot())
    store = BacktestJobStore(tmp_path)
    result = plans.reconcile_formal_strategy_plans(store, baseline)
    assert result['status'] == 'ready'
    queue = plans.PerformanceQueue(store)
    pending = queue.list()
    assert len(pending) == 1 and pending[0]['status'] == 'awaiting_confirmation'
    with store.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0] == 0
    jobs = queue.confirm([pending[0]['id']])
    assert len(jobs) == 1 and jobs[0]['status'] == 'queued'


def test_initial_check_release_is_opt_in_and_does_not_apply_candidate_sell_rules(tmp_path):
    from app.services.formal_performance_plans import read_formal_initial_checks

    baseline = _baseline(tmp_path)
    version, facts = baseline.snapshot()
    manifest = tmp_path / MANIFEST
    raw = {
        'format': FORMAT, 'signal_baseline': version, 'start': baseline.calendar[1], 'end': baseline.calendar[8],
        'snapshot': {'job_id': 'a' * 64, 'node_id': 'daily', 'snapshot_id': 'b' * 64},
        'sell': {'exit_signals': [], 'stop_loss': None, 'take_profit': None, 'trailing_stop': None,
                 'trailing_take_profit_activate': None, 'trailing_take_profit_drawdown': None, 'max_hold_days': 5},
        'max_signals': 2, 'max_pairs': 1, 'holding_days': 5,
        'costs': {'fees_pct': .001, 'commission_pct': .001, 'stamp_tax_pct': .001, 'slippage_bps': 5},
        'dependencies': {},
        'selection': {'min_trades': 10, 'min_exit_days': 3, 'min_mean': 0, 'min_median': 0,
                      'max_mean_drop': .01, 'max_win_rate_drop': .05},
    }
    manifest.write_text(json.dumps(raw))
    assert read_formal_initial_checks(tmp_path, baseline) == {}
    raw['initial_checks'] = {'demo': {'fingerprint': 'c' * 64, 'dependencies': {}},
                             'conflict': {'fingerprint': 'd' * 64, 'dependencies': {facts['facts']: '0' * 64}}}
    manifest.write_text(json.dumps(raw))
    checks = read_formal_initial_checks(tmp_path, baseline)
    assert set(checks) == {'demo'}
    fingerprint, config, locked = checks['demo']
    assert fingerprint == 'c' * 64
    assert config.strategy_id == 'demo' and config.research_strategy is None
    assert config.fees_pct == .001
    assert locked['dependencies'] == facts['dependencies']
