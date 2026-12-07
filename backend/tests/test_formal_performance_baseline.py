import json
from contextlib import nullcontext
from datetime import date, timedelta
from threading import Event

import polars as pl
import pytest

from app.services.backtest_job_store import BacktestJobStore
from app.services.formal_performance_baseline import FORMAT, MANIFEST, FormalBaselineRelease, load_formal_baseline
from app.services.performance_catalog import PerformanceCatalog
from app.services.performance_queue import dependency_digest
from app.services.performance_signals import SignalJobs, run_signal_job


def _fixture(data_dir, *, edit=None, edit_manifest=None):
    manifest = data_dir / MANIFEST
    manifest.parent.mkdir(parents=True, exist_ok=True)
    path = manifest.with_name('observations.parquet')
    days = [date(2025, 1, 2) + timedelta(days=i) for i in range(20)]
    facts = pl.DataFrame({
        'symbol': ['000001.SZ'] * len(days), 'date': days, 'listed_sessions': list(range(20, 40)),
        'is_st': False, 'suspended': False, 'delisted': False, 'eligible': True,
        'entry_open': 10., 'closing_value': 10., 'value_source': 'market_close',
    }).with_columns(pl.col('listed_sessions').cast(pl.Int32))
    (edit(facts) if edit else facts).write_parquet(path)
    dates = [day.isoformat() for day in days]
    rules = {'min_events': 2, 'min_days': 2, 'min_coverage': .9, 'min_excess': .001, 'min_hit_rate': .51,
             'min_segment_days': 2, 'min_supporting_segments': 1}
    data = {'format': FORMAT, 'facts': path.relative_to(data_dir).as_posix(), 'sha256': dependency_digest(path),
            'calendar': dates, 'universe_counts': dict.fromkeys(dates, 1),
            'sources': dict.fromkeys(('universe', 'listing', 'risk_warning', 'suspension', 'delisting',
                                     'valuation', 'prices_factors', 'calendar'), 'fixture only'),
            'assessment': {'train_start': dates[0], 'validation_segments': [[dates[4], dates[9]]], 'rules': rules},
            'scan': {'train_start': dates[10], 'validation_segments': [[dates[14], dates[-1]]], 'rules': rules,
                     'limits': {'max_thresholds': 4, 'max_pairs': 2, 'max_review': 6}}}
    if edit_manifest:
        edit_manifest(data)
    manifest.write_text(json.dumps(data), encoding='utf-8')


def test_missing_manifest_does_not_create_a_release(tmp_path):
    assert load_formal_baseline(tmp_path) is None
    assert not list(tmp_path.iterdir())


def test_published_facts_bind_the_real_signal_queue_and_preserve_previous_version(tmp_path):
    _fixture(tmp_path)
    first = load_formal_baseline(tmp_path)
    assert first is not None and not first.local
    assert first.snapshot() == load_formal_baseline(tmp_path).snapshot()
    store = BacktestJobStore(tmp_path)
    jobs = SignalJobs(store)
    obj = ('signal', 'demo', 'Demo', True, {'enabled': True})
    assert jobs.reconcile([obj], first) == 1
    assert jobs.reconcile([('signal', 'demo', 'New name', *obj[3:])], first) == 0
    [current] = PerformanceCatalog(store).list_current()
    assert current['assessment_status'] == 'queued' and not current['research_only']
    assert store.get(current['assessment_job_id'])['config']['baseline_version'] == first.snapshot()[0]
    _fixture(tmp_path, edit_manifest=lambda m: m['sources'].update({'universe': 'second audited fixture'}))
    second = load_formal_baseline(tmp_path)
    assert jobs.reconcile([obj], second) == 1
    new, old = PerformanceCatalog(store).versions('signal', 'demo')
    assert new['version'] != current['version'] and old['version'] == current['version']
    assert new['baseline_version'] != old['baseline_version']


@pytest.mark.parametrize('edit', [
    lambda facts: facts.slice(1),
    lambda facts: pl.concat([facts, facts.head(1)]),
    lambda facts: facts.with_columns(pl.lit(None, dtype=pl.Boolean).alias('is_st')),
    lambda facts: facts.with_columns(pl.lit(True).alias('suspended'), pl.lit(False).alias('eligible')),
    lambda facts: facts.with_columns(pl.lit(False).alias('eligible')),
])
def test_rejects_incomplete_or_inconsistent_historical_facts(tmp_path, edit):
    _fixture(tmp_path, edit=edit)
    with pytest.raises(ValueError, match='正式历史基准校验失败'):
        load_formal_baseline(tmp_path)


@pytest.mark.parametrize('edit_manifest', [
    lambda data: data.update({'sha256': '0' * 64}),
    lambda data: data.update({'facts': '../other.parquet'}),
    lambda data: data['sources'].pop('risk_warning'),
    lambda data: data['scan'].update({'train_start': data['calendar'][0]}),
])
def test_rejects_invalid_release_identity_and_window(tmp_path, edit_manifest):
    _fixture(tmp_path, edit_manifest=edit_manifest)
    with pytest.raises(ValueError, match='正式历史基准校验失败'):
        load_formal_baseline(tmp_path)


def test_suspended_and_delisted_valuations_can_be_explicitly_supplied(tmp_path):
    def edit(facts):
        halted, delisted = pl.col('listed_sessions') == 22, pl.col('listed_sessions') >= 32
        exit_source = pl.when(halted).then(pl.lit('last_observed_close'))
        exit_source = exit_source.when(delisted).then(pl.lit('verified_exit_value'))
        return facts.with_columns(
            halted.alias('suspended'), delisted.alias('delisted'), (~halted & ~delisted).alias('eligible'),
            pl.when(~halted & ~delisted).then(pl.col('entry_open')).otherwise(None).alias('entry_open'),
            pl.when(delisted).then(0.).otherwise(pl.col('closing_value')).alias('closing_value'),
            exit_source.otherwise(pl.col('value_source')).alias('value_source'),
        )
    _fixture(tmp_path, edit=edit)
    assert load_formal_baseline(tmp_path) is not None


def test_formal_runner_keeps_missing_indicator_data_unavailable(tmp_path):
    _fixture(tmp_path)
    baseline = load_formal_baseline(tmp_path)
    _, locked = baseline.snapshot()
    signal = {'id': 'demo', 'name': 'Demo', 'kind': 'both',
              'conditions': [{'left': 'rsi_14', 'op': '>', 'right': 30}]}
    result = run_signal_job('signal_assessment', {'baseline': locked, 'signal': signal}, tmp_path,
                            lambda _: None, Event())
    assert result['status'] == 'insufficient_data'
    assert '缺少可复现' in result['reason']


def test_queue_owner_detects_formal_publications_without_revalidating_unchanged_facts(tmp_path, monkeypatch):
    from app.services import formal_performance_baseline as module
    from app.services.heavy_job_limiter import shared_heavy_job_limiter

    manifest = tmp_path / MANIFEST
    calls = []

    def load(path):
        calls.append(path)
        return load_formal_baseline(path)

    monkeypatch.setattr(module, 'load_formal_baseline', load)
    monkeypatch.setattr(shared_heavy_job_limiter, 'slot', lambda *a, **kw: nullcontext())
    release = FormalBaselineRelease(tmp_path)
    assert release.refresh() is None and not release.rejected
    assert calls == []
    _fixture(tmp_path)
    first = release.refresh()
    assert first is not None and release.refresh() is first
    assert calls == [tmp_path]
    changed = json.loads(manifest.read_text())
    replacement = manifest.with_suffix('.tmp')
    replacement.write_text('invalid')
    replacement.replace(manifest)
    assert release.refresh() is None and release.rejected
    assert release.refresh() is None and len(calls) == 2
    changed['sources']['universe'] = 'new audited fixture'
    replacement.write_text(json.dumps(changed))
    replacement.replace(manifest)
    second = release.refresh()
    assert second is not None and not release.rejected
    assert second.snapshot()[0] != first.snapshot()[0]
    manifest.unlink()
    assert release.refresh() is None and not release.rejected
    assert len(calls) == 3
