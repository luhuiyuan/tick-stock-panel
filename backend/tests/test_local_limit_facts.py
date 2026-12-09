"""本机推算限价事实集：派生严格封板事实、市场宽度与缓存复用。"""
from datetime import date, timedelta

import polars as pl

from app.services import local_limit_facts as facts_mod
from app.services.performance_queue import dependency_digest


def _write_days(root, days, prices):
    """prices: {symbol: [close 序列]}；写 enriched 分区（每日一份）。"""
    for i, day in enumerate(days):
        rows = {'symbol': [], 'date': [], 'open': [], 'high': [], 'low': [],
                'close': [], 'volume': [], 'amount': [],
                'raw_close': [], 'raw_high': [], 'raw_low': []}
        for symbol, series in prices.items():
            close = series[i]
            rows['symbol'].append(symbol)
            rows['date'].append(day)
            rows['open'].append(close)
            rows['high'].append(close)
            rows['low'].append(close)
            rows['close'].append(close)
            rows['volume'].append(100.0)
            rows['amount'].append(1000.0)
            rows['raw_close'].append(close)
            rows['raw_high'].append(close)
            rows['raw_low'].append(close)
        path = root / 'kline_daily_enriched' / f'date={day.isoformat()}' / 'part.parquet'
        path.parent.mkdir(parents=True)
        pl.DataFrame(rows).write_parquet(path)


def _fixture(tmp_path, window_closes=None):
    """30 天行情，最后 5 天是基准窗口；返回 (days, window, baseline 路径)。"""
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(30)]
    a = [10.0] * 30
    b = [10.0] * 30
    window = days[-5:]
    if window_closes:
        a[-5:] = window_closes
    _write_days(tmp_path, days, {'A': a, 'B': b})

    def block(symbol, closes):
        return pl.DataFrame({
            'symbol': [symbol] * 5, 'date': window,
            'open': closes, 'high': closes, 'low': closes, 'close': closes,
            'volume': [100.0] * 5, 'amount': [1000.0] * 5,
            'raw_close': closes, 'raw_high': closes, 'raw_low': closes,
            'eligible': [True] * 5, 'entry_open': closes, 'closing_value': closes,
        })

    panel = pl.concat([block('A', a[-5:]), block('B', b[-5:])])
    path = tmp_path / 'backtest_jobs' / 'research_baselines' / 'local-test.parquet'
    path.parent.mkdir(parents=True)
    panel.write_parquet(path)
    return days, window, path


def test_build_keeps_flat_prices_without_boards(tmp_path):
    days, window, path = _fixture(tmp_path)
    rel = path.relative_to(tmp_path).as_posix()
    key = facts_mod.build(tmp_path, rel, dependency_digest(path), window, None)
    assert key == facts_mod.cache_key(dependency_digest(path), None)
    facts = pl.read_parquet(facts_mod._paths(tmp_path, key)[0])
    a = facts.filter(pl.col('symbol') == 'A').sort('date')
    assert a['limit_up_price'].to_list()[-1] is not None
    assert a['strict_close_limit'].to_list()[-2:] == [0.0, 0.0]
    assert a['strict_limit_streak'].to_list()[-1] == 0.0


def test_build_marks_sealed_board_and_market_width(tmp_path):
    _, window, path = _fixture(tmp_path, window_closes=[10.0, 10.0, 10.0, 11.0, 12.1])
    rel = path.relative_to(tmp_path).as_posix()
    key = facts_mod.build(tmp_path, rel, dependency_digest(path), window, None)
    facts = pl.read_parquet(facts_mod._paths(tmp_path, key)[0])
    a = facts.filter(pl.col('symbol') == 'A').sort('date')
    assert a['strict_close_limit'].to_list()[-2:] == [1.0, 1.0]
    assert a['strict_limit_streak'].to_list()[-2:] == [1.0, 2.0]
    market = pl.read_parquet(facts_mod._paths(tmp_path, key)[1]).sort('date')
    assert market['strict_market_limits'].to_list()[-2:] == [1.0, 1.0]
    # 无本机 regime 记录时弱/冷相位记未知, 而不是 0。
    assert market['strict_market_weak'].null_count() == market.height
    assert market['strict_market_broken'].to_list()[-2:] == [0.0, 0.0]
    assert market['strict_market_seal'].to_list()[-1] == 1.0


def test_market_weak_and_cold_are_zero_one_not_null(tmp_path):
    """状态已知时必须输出 0/1：null 只能表示"该日无本机记录"。

    若把"不弱势"写成 null，信号列的 false 会与未知混同，评估器的边缘判定
    (signal & ~forward_fill().shift()) 会把一次弱势/冰点永久顺延，事件数归零。
    """
    _, window, path = _fixture(tmp_path)
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(30)]
    regime = pl.DataFrame({
        'date': days,
        'state': ['weak' if i % 2 else 'strong' for i in range(30)],
        'phase': ['ebb' if i % 3 == 0 else 'repair' for i in range(30)],
    })
    target = tmp_path / 'regime_history' / 'part.parquet'
    target.parent.mkdir(parents=True)
    regime.write_parquet(target)
    rel = path.relative_to(tmp_path).as_posix()
    key = facts_mod.build(tmp_path, rel, dependency_digest(path), window, None)
    market = pl.read_parquet(facts_mod._paths(tmp_path, key)[1]).sort('date')
    assert market['strict_market_weak'].null_count() == 0
    assert set(market['strict_market_weak'].unique().to_list()) == {0.0, 1.0}
    assert market['strict_market_cold'].null_count() == 0
    assert set(market['strict_market_cold'].unique().to_list()) == {0.0, 1.0}


def test_ensure_reuses_cache_and_diagnostics_cover_window(tmp_path):
    _, window, path = _fixture(tmp_path)
    rel = path.relative_to(tmp_path).as_posix()
    digest = dependency_digest(path)
    first = facts_mod.ensure(tmp_path, rel, digest, window, None)
    mtime = first.facts.stat().st_mtime_ns
    second = facts_mod.ensure(tmp_path, rel, digest, window, None)
    assert second.key == first.key
    assert second.facts.stat().st_mtime_ns == mtime
    # 初检是整段统计: start 为 None 时只报一个 assess 窗口, 不再编造训练段。
    info = first.diagnostics(window, None, [(window[0], window[4])])
    assert list(info['windows']) == ['assess']
    assert info['windows']['assess']['rows'] == 10
    # 扫参仍保留独立训练段: 传入 start 时额外报 train, 两段行数相加等于整段。
    scanned = first.diagnostics(window, window[0], [(window[2], window[4])])
    assert scanned['windows']['train']['rows'] == 4
    assert scanned['windows']['train']['coverage'] == 1.0
    assert scanned['windows']['assess']['rows'] == 6
