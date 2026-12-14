from datetime import date

import polars as pl
import pytest
from tivelo_contracts.errors import TiveloError

from app.services.engine_jobs import strategy_warmup
from app.services.engine_jobs.preparation_models import RepositoryDailyInput


def test_selection_counts_distinct_traded_dates_across_partitions(tmp_path, monkeypatch):
    monkeypatch.setattr(strategy_warmup, 'STRATEGY_WARMUP_BARS', 2)
    source = RepositoryDailyInput.model_validate({
        'kind': 'tsp_repository_daily', 'layout': 'daily_raw_v1', 'expected_provider': 'archive',
        'symbols': [{'instrument_id': key, 'symbol': symbol, 'venue_id': 'XSHG'}
                    for key, symbol in [('a', '600000.SH'), ('b', '600001.SH')]],
        'request': {'dataset_id': 'raw', 'record_type': 'bar', 'market_id': 'cn.equity',
                    'asset_class': 'equity', 'instrument_ids': ['a', 'b'], 'price_basis': 'raw',
                    'timeframe': '1d', 'start': '2025-07-08T00:00:00+08:00',
                    'end': '2025-07-09T00:00:00+08:00'},
    })
    for day, b_halted in [(1, False), (2, False), (3, True), (7, False), (8, False)]:
        stamp = date(2025, 7, day)
        directory = tmp_path / 'kline_daily' / f'date={stamp}'
        directory.mkdir(parents=True)
        pl.DataFrame({'symbol': ['600000.SH', '600001.SH'], 'date': [stamp, stamp],
                      **{c: [10., 10.] for c in ('open', 'high', 'low', 'close')},
                      'volume': [100, 0 if b_halted else 100],
                      'amount': [1000, 0 if b_halted else 1000]}).write_parquet(directory / 'part.parquet')
    starts, observed = strategy_warmup.select_warmup(tmp_path, source)
    assert starts == {'a': date(2025, 7, 3), 'b': date(2025, 7, 2)}
    evaluation = date(2025, 7, 8)
    strategy_warmup.verify_warmup_scan(tmp_path, source, observed, evaluation)
    next(iter(observed)).touch()
    with pytest.raises(TiveloError, match='changed after selection'):
        strategy_warmup.verify_warmup_scan(tmp_path, source, observed, evaluation)
