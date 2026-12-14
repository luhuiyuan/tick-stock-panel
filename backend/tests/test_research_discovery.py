"""Published research inputs and their machine-readable request contract."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.market_time import CN_TZ
from app.services.research_discovery import Publication, contract, snapshots


@pytest.mark.parametrize(('span', 'published', 'expected'), [(20, 90, 20), (400, 500, 365), (400, 3, 2), (400, 0, None)])
def test_discovery_distinguishes_coverage_from_preflight_bounds(tmp_path, monkeypatch, span, published, expected):
    start = date(2025, 1, 1)
    source = SimpleNamespace(scope=SimpleNamespace(start=start, first_evaluation_day=start, evaluation_start=None, end=start + timedelta(days=span), symbols={'x': '600000.SH'}),
                             as_of=datetime(2025, 1, 1, tzinfo=CN_TZ) + timedelta(days=published))
    monkeypatch.setattr('app.services.research_discovery.SnapshotDailySource.open', lambda *_: source)
    publication = Publication(subjects={'agent'}, snapshot_ref={'job_id': 'a' * 64, 'node_id': 'prices', 'snapshot_id': 'b' * 64})
    row, = snapshots(tmp_path, [publication], 'agent')
    assert row['end'] == source.scope.end.isoformat()
    assert row['end_before'] == source.as_of.date().isoformat()
    assert row['max_research_end'] == (None if expected is None else (start + timedelta(days=expected)).isoformat())
    assert not list(snapshots(tmp_path, [publication], 'other'))


def test_advertised_json_schema_matches_request_branches():
    jsonschema = pytest.importorskip('jsonschema')  # Available in the isolated MCP SDK environment.
    caps = contract()
    base = {'snapshot_ref': {'job_id': 'a' * 64, 'node_id': 'prices', 'snapshot_id': 'b' * 64},
            'start': '2025-01-01', 'end': '2025-02-01', 'symbols': ['600000.SH']}
    explicit = {**base, **caps['examples']['explicit']}
    search = {**base, **caps['examples']['search']}
    strategy_schema = jsonschema.Draft202012Validator(caps['request_schemas']['strategy'])
    for valid in (explicit, {**explicit, 'candidates': []}, search, {**search, 'evaluation_mode': 'segmented', 'blind_ratio': 0}):
        strategy_schema.validate(valid)
    for invalid in ({**explicit, 'seed': 42}, {**explicit, 'search_method': None}, {**explicit, 'candidates': [{}]},
                    {**search, 'trials': None}, {k: v for k, v in search.items() if k != 'trials'},
                    {**search, 'train_ratio': .55}, {**search, 'search_parameters': ['lookback', 'lookback']}):
        assert not strategy_schema.is_valid(invalid)
    explore = {**base, **caps['examples']['factor']}
    confirm = {**explore, 'factor_mode': 'independent_confirmation', 'research_series': 'series'}
    native = {**base, 'factor_mode': 'exploration', 'factor_ids': ['existing_factor']}
    factor_schema = jsonschema.Draft202012Validator(caps['request_schemas']['factor'])
    for valid in (explore, confirm, native):
        factor_schema.validate(valid)
    for invalid in ({k: v for k, v in confirm.items() if k != 'research_series'},
                    {**confirm, 'factor_exploration': None}, {**native, 'factor_ids': ['a', 'b']}, {**native, 'factor_ids': None}):
        assert not factor_schema.is_valid(invalid)
