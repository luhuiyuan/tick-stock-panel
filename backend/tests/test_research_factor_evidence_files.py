"""Reopen pinned calendar and membership inputs through the actual research host."""
import hashlib
import json
from datetime import date, timedelta

import pytest
from fastapi import FastAPI
from test_research_factor_confirmation import execute, isolated, preflight, submit  # noqa: F401

from app.api import backtest_jobs
from app.api.research_host import ResearchHost
from app.config import settings
from app.services import research_factor_evidence as evidence
from app.services.backtest_job_store import BacktestJobError
from app.services.research_factor_evidence_files import PinnedFactorEvidence

VERSION = '2026.2.0'
DIGEST = '91f329cec3bbc1733a29322c83b2ad20d6c12d4397897fd41082effbca0b0dd1'


def write_pool(path, members):
    raw = json.dumps({'schema_version': '1', 'series': {'same-series': {
        'source': 'controlled-history', 'revision': 'v1', 'eligible': members,
    }}}).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def test_verified_calendar_and_closed_days():
    def pinned(version=VERSION, digest=DIGEST):
        return PinnedFactorEvidence(calendar_version=version, calendar_sha256=digest,
                                    membership_file=None, membership_sha256='')

    axis, ref = evidence.calendar(pinned(), date(2025, 1, 27), date(2025, 2, 5))
    assert axis == ['2025-01-27', '2025-02-05']
    assert ref['revision'] == f'{VERSION}:{DIGEST}'
    for source, start, end in [
        (pinned(digest='0' * 64), date(2025, 1, 27), date(2025, 2, 5)),
        (pinned(), date(2023, 12, 29), date(2024, 1, 3)),
        (pinned('2026.1.0', 'a621c11f613c020ba2d8062301715d63689d87c75b2d797599d239a6b2201c9e'),
         date(2025, 1, 27), date(2025, 2, 5)),
    ]:
        with pytest.raises(BacktestJobError, match='可核查的交易日历'):
            evidence.calendar(source, start, end)


def test_membership_distinguishes_empty_missing_and_incomplete_snapshot(tmp_path):
    path = tmp_path / 'pool.json'
    digest = write_pool(path, {'2025-01-06': [], '2025-01-07': ['600001.SH', '600002.SH']})
    source = PinnedFactorEvidence(calendar_version=VERSION, calendar_sha256=DIGEST,
                                  membership_file=path, membership_sha256=digest)
    assert evidence.membership(source, 'same-series', ['2025-01-06'], ['600001.SH'])[0] == {'2025-01-06': []}
    for series, day in [('absent', '2025-01-06'), ('same-series', '2025-01-08'), ('same-series', '2025-01-07')]:
        with pytest.raises(BacktestJobError, match='历史股票池资格'):
            evidence.membership(source, series, [day], ['600001.SH'])
    raw = b'{"schema_version":"1","series":{},"series":{}}'
    path.write_bytes(raw)
    source.membership_sha256 = hashlib.sha256(raw).hexdigest()
    assert source.membership('same-series', (date(2025, 1, 6),)) is None


def verified_fixture_axis(start):
    source = PinnedFactorEvidence(calendar_version=VERSION, calendar_sha256=DIGEST,
                                  membership_file=None, membership_sha256='')
    calendar = source.calendar(start, start + timedelta(days=112))
    assert calendar and len(calendar.sessions) >= 64
    return calendar.sessions[:64]


@pytest.mark.parametrize('isolated', [verified_fixture_axis], indirect=True)
@pytest.mark.parametrize('drift_at_claim', [False, True])
def test_pinned_source_reopens_at_submit_and_claim(isolated, tmp_path, monkeypatch, drift_at_claim):  # noqa: F811
    api, store, adapter, _, calls, request, days = isolated
    path = tmp_path / 'pool.json'
    members = {day.isoformat(): request['symbols'][:4] for day in days}
    digest = write_pool(path, members)
    original = path.read_bytes()
    monkeypatch.setattr(settings, 'research_calendar_version', VERSION)
    monkeypatch.setattr(settings, 'research_calendar_sha256', DIGEST)
    monkeypatch.setattr(settings, 'research_membership_file', str(path))
    monkeypatch.setattr(settings, 'research_membership_sha256', digest)
    monkeypatch.setattr(backtest_jobs, '_store', store)
    host = ResearchHost(FastAPI(), allowed_origins=())
    host.make_runner(adapter.engine, adapter.repo)
    adapter.factor_evidence = host.adapter.factor_evidence

    path.unlink()
    assert preflight(api, request, 422)['detail']['code'] == 'RESEARCH_MEMBERSHIP_UNVERIFIED'
    path.write_bytes(original)
    plan = preflight(api, request)
    assert not calls and store.pending_count() == 0
    assert plan['factor_confirmation_plan']['evidence']['historical_membership']['revision'] == f'v1:{digest}'
    path.write_bytes(original + b'\n')
    assert submit(api, plan, 'pinned', 409)['detail']['code'] == 'PLAN_INPUT_DRIFT'
    assert not calls and store.pending_count() == 0
    path.write_bytes(original)
    job = submit(api, plan, 'pinned')
    if drift_at_claim:
        path.unlink()
    execute(store, adapter, job)
    state = store.get(job['id'])
    if drift_at_claim:
        assert state['error'] == 'PLAN_INPUT_DRIFT' and not state['result_path'] and not calls
    else:
        assert state['state'] == 'succeeded', state['error']
        assert len(calls) == 1 and state['metrics']['evaluation_calls'] == 4
