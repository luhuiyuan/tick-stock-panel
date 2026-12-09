from datetime import date, timedelta
from threading import Event

import polars as pl
import pytest

from app.services.local_signal_limits import POLICY, infer_limits
from app.services.performance_queue import dependency_digest
from app.services.performance_signals import run_signal_job, signal_job_summary
from app.services.xdxr_ref import REL_PATH


def bars():
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(30)]
    rows = pl.DataFrame({'symbol': ['600001.SH'] * 30, 'date': days, 'raw_close': [10.] * 22 + [11.] * 8,
                         'raw_high': [10.] * 22 + [11.] * 8, 'raw_low': [10.] * 22 + [11.] * 8,
                         'open': [10.] * 22 + [11.] * 8, 'close': [10.] * 22 + [11.] * 8,
                         'volume': [100.] * 30, 'eligible': [True] * 30,
                         'entry_open': [10.] * 22 + [11.] * 8, 'closing_value': [10.] * 22 + [11.] * 8})
    return days, rows


def test_infer_price_limits_handles_unknown_and_rights():
    days, rows = bars()
    rows = rows.with_columns(pl.when(pl.col('date') >= days[22]).then(pl.col('close') * 1.01)
                             .otherwise(pl.col('close')).alias('close'))
    result = infer_limits(rows, None)
    assert result['_limit_reason'][19] == 'not_20_prior_bars'
    assert result['limit_up_price'][20] == pytest.approx(10.995)
    assert result['_default_non_st'][20]
    assert result['_limit_reason'][22] == 'missing_rights_reference'
    assert result['limit_up_price'][22] is None
    rights = pl.DataFrame({'symbol': ['600001.SH'], 'trade_date': [days[22]], 'dividend': [0.1],
                           'bonus': [0.], 'allot': [0.], 'allot_price': [0.], 'prev_close': [10.1]})
    result = infer_limits(rows, rights)
    assert result['_limit_reason'][22] == 'ex_rights'
    assert result['limit_up_price'][22] == pytest.approx(10.995)
    assert infer_limits(rows, pl.concat([rights, rights]))['_limit_reason'][22] == 'missing_rights_reference'


def test_local_limit_job_is_versioned_and_does_not_feed_formal_job(tmp_path):
    days, rows = bars()
    p = tmp_path / 'facts.parquet'
    rows.write_parquet(p)
    rights = tmp_path / REL_PATH
    rights.parent.mkdir()
    pl.DataFrame({'symbol': ['600001.SH'], 'trade_date': [days[22]], 'dividend': [0.1],
                  'bonus': [0.], 'allot': [0.], 'allot_price': [0.], 'prev_close': [10.1]}).write_parquet(rights)
    signal = {'id': 'limit_up', 'column': 'signal_limit_up', 'conditions': [
        {'left': 'raw_close', 'op': '>=', 'right': 'field:limit_up_price'},
    ]}
    phase = {'train_start': str(days[21]), 'validation_segments': [[str(days[26]), str(days[29])]],
             'rules': {'min_events': 1, 'min_days': 1, 'min_coverage': .5, 'min_segment_days': 1}}
    baseline = {'facts': p.name, 'dependencies': {p.name: dependency_digest(p)},
                'calendar': [str(d) for d in days], 'assessment': phase,
                'local_limit_policy': POLICY, 'local_limit_rights_sha256': dependency_digest(rights)}
    config = {'baseline': baseline, 'signal': signal}

    def run():
        return run_signal_job('signal_assessment', config, tmp_path, lambda _: None, Event())

    assert run()['status'] == 'insufficient_data'
    baseline['local'] = True
    result = run()
    window = result['limit_inference']['windows']['train']
    assert window['rows'] == window['covered'] == window['default_non_st'] == 5
    assert result['train']['valid_events'] == 1
    assert '默认非ST 100.00%' in signal_job_summary('signal_assessment', config, result)['reason']
    rights.write_bytes(b'changed rights')
    with pytest.raises(ValueError, match='依赖已变化'):
        run()


def test_local_strict_facts_are_derived_from_inferred_limits(tmp_path):
    """引用严格封板事实/uf_* 因子的信号, 在本机基准上由推算限价派生后可评估。"""
    days, rows = bars()
    p = tmp_path / 'facts.parquet'
    rows.write_parquet(p)
    phase = {'train_start': str(days[21]), 'validation_segments': [[str(days[26]), str(days[29])]],
             'rules': {'min_events': 1, 'min_days': 1, 'min_coverage': .5, 'min_segment_days': 1}}
    baseline = {'facts': p.name, 'dependencies': {p.name: dependency_digest(p)},
                'calendar': [str(d) for d in days], 'assessment': phase, 'local': True,
                'local_limit_policy': POLICY, 'local_limit_rights_sha256': None}
    for signal in (
        {'id': 's_strict', 'conditions': [{'left': 'strict_close_limit', 'op': '==', 'right': 1}]},
        # 内置虚拟因子: 依赖闭包含 limit_up_price, 验证"因子 → 事实"链路。
        {'id': 's_factor', 'conditions': [{'left': 'broken_limit_count_20d', 'op': '>=', 'right': 1}]},
    ):
        result = run_signal_job('signal_assessment', {'baseline': baseline, 'signal': signal},
                                tmp_path, lambda _: None, Event())
        assert result['status'] != 'insufficient_data', result
        if signal['id'] == 's_strict':
            assert result['limit_inference']['strict_derived'] is True
        assert result['limit_inference'] is not None
    # 市场宽度事实同样可用：即便没有冷热相位, 涨停家数也应是已知数值。
    from app.services import local_limit_facts as facts_mod
    from app.services.performance_queue import dependency_digest as digest

    key = facts_mod.cache_key(digest(p), None)
    market = pl.read_parquet(facts_mod._paths(tmp_path, key)[1])
    assert market['strict_market_limits'].max() == 1.0


def test_formal_baseline_without_strict_fields_stays_insufficient(tmp_path):
    days, rows = bars()
    p = tmp_path / 'facts.parquet'
    rows.write_parquet(p)
    phase = {'train_start': str(days[21]), 'validation_segments': [[str(days[26]), str(days[29])]],
             'rules': {'min_events': 1, 'min_days': 1, 'min_coverage': .5, 'min_segment_days': 1}}
    baseline = {'facts': p.name, 'dependencies': {p.name: dependency_digest(p)},
                'calendar': [str(d) for d in days], 'assessment': phase}
    signal = {'id': 's_strict', 'conditions': [{'left': 'strict_close_limit', 'op': '==', 'right': 1}]}
    result = run_signal_job('signal_assessment', {'baseline': baseline, 'signal': signal},
                            tmp_path, lambda _: None, Event())
    assert result['status'] == 'insufficient_data'
    assert '未声明推算限价口径' in result['reason']
