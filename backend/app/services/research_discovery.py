"""Explicit, subject-scoped discovery of existing research inputs (not an engine job listing)."""
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from app.backtest.snapshot import SnapshotDailySource
from app.market_time import CN_TZ
from app.services.engine_jobs.daily_snapshot import DailySnapshotRef
from app.services.engine_jobs.preparation_models import (
    STRATEGY_EVALUATION_DAYS,
    STRATEGY_WARMUP_BARS,
)
from app.services.research_factor_exploration import Exploration
from app.services.research_input_resolver import FactorPoolProbe
from app.services.research_strategy_search import MAX_AXIS_SIZE, MAX_CANDIDATES, MAX_PARAMETERS

MAX_SYMBOLS = 10
SNAPSHOT_SPAN_EXCLUSIVE_DAYS = STRATEGY_EVALUATION_DAYS
STRATEGY_WARMUP_LOOKBACK_DAYS = 730


class Publication(BaseModel):
    model_config = ConfigDict(extra='forbid')
    subjects: set[str] = Field(min_length=1)
    snapshot_ref: DailySnapshotRef


def latest_research_end(source: SnapshotDailySource, *, strategy_start: date | None = None) -> date:
    limit = min(source.scope.end, source.as_of.astimezone(CN_TZ).date() - timedelta(days=1))
    return min(limit, (strategy_start or source.scope.first_evaluation_day) + timedelta(days=SNAPSHOT_SPAN_EXCLUSIVE_DAYS - 1))


def snapshots(data_dir: Path, publications: list[Publication], subject: str):
    seen = set()
    for publication in publications:
        ref = publication.snapshot_ref
        key = (ref.job_id, ref.node_id, ref.snapshot_id)
        if subject not in publication.subjects or key in seen:
            continue
        seen.add(key)
        try:
            source = SnapshotDailySource.open(data_dir, ref)
        except ValueError:
            continue  # Only advertise intact, compatible publications.
        latest = latest_research_end(source)
        strategy_end = min(source.scope.end, source.as_of.astimezone(CN_TZ).date() - timedelta(days=1))
        start = source.scope.first_evaluation_day
        warmup = {'warmup_start': source.scope.start.isoformat(), 'max_warmup_bars': STRATEGY_WARMUP_BARS} if source.scope.evaluation_start is not None else {}
        yield {'snapshot_ref': ref.model_dump(mode='json'), 'start': start.isoformat(), **warmup,
               'end': source.scope.end.isoformat(), 'symbols': sorted(set(source.scope.symbols.values())),
               'end_before': source.as_of.astimezone(CN_TZ).date().isoformat(),
               'max_research_end': latest.isoformat() if latest >= start else None,
               'max_strategy_end': strategy_end.isoformat() if strategy_end >= start else None}


class SnapshotRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    snapshot_ref: DailySnapshotRef
    start: date
    end: date
    symbols: list[str] = Field(min_length=1, max_length=MAX_SYMBOLS, json_schema_extra={'uniqueItems': True})


class StrategyRequest(SnapshotRequest):
    model_config = ConfigDict(json_schema_extra={
        'if': {'required': ['evaluation_mode'], 'properties': {'evaluation_mode': {'const': 'segmented'}}},
        'else': {'not': {'anyOf': [{'required': [key]} for key in (
            'train_ratio', 'blind_ratio', 'embargo_bars', 'top_candidates')]}}})
    strategy_id: str
    expected_strategy_version: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    objective: Literal['balanced', 'return', 'drawdown'] = 'balanced'
    evaluation_mode: Literal['full', 'segmented'] = 'full'
    train_ratio: float = Field(default=.55, ge=.4, le=.65)
    blind_ratio: float = Field(default=.2, ge=0, le=.3)
    embargo_bars: int = Field(default=0, ge=0, le=30)
    top_candidates: int = Field(default=5, ge=1, le=10)


class ExplicitStrategyRequest(StrategyRequest):
    candidates: list[Annotated[dict[str, bool | int | float | str], Field(min_length=1)]] = Field(
        max_length=MAX_CANDIDATES)


class SearchStrategyRequest(StrategyRequest):
    search_method: Literal['grid', 'random', 'tpe']
    search_parameters: list[str] = Field(min_length=1, max_length=MAX_PARAMETERS,
                                         json_schema_extra={'uniqueItems': True})
    trials: int = Field(ge=1, le=MAX_CANDIDATES)
    seed: int = Field(default=42, ge=0, le=2**32 - 1)


class FactorRequest(SnapshotRequest):
    factor_ids: list[str] | None = Field(default=None, min_length=1, max_length=MAX_CANDIDATES,
                                        json_schema_extra={'uniqueItems': True})
    research_series: str | None = Field(default=None, pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')


class ExploreFactorRequest(FactorRequest):
    model_config = ConfigDict(json_schema_extra={'anyOf': [
        {'required': ['factor_ids'], 'properties': {'factor_ids': {'type': 'array', 'maxItems': 1}}},
        {'required': ['factor_exploration'], 'properties': {'factor_exploration': {'type': 'object'}}},
    ], 'if': {'required': ['factor_exploration'], 'properties': {'factor_exploration': {'type': 'object'}}},
        'then': {'properties': {'factor_ids': {'maxItems': MAX_CANDIDATES}}},
        'else': {'properties': {'factor_ids': {'maxItems': 1}}}})
    factor_mode: Literal['exploration']
    factor_exploration: Exploration | None = None


class ConfirmFactorRequest(FactorRequest):
    factor_mode: Literal['independent_confirmation']
    research_series: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')
    factor_exploration: Exploration


def contract():
    return {
        'limits': {'strategy_candidates': MAX_CANDIDATES, 'factor_candidates': MAX_CANDIDATES,
                   'search_parameters': MAX_PARAMETERS, 'axis_points': MAX_AXIS_SIZE,
                   'symbols': MAX_SYMBOLS, 'max_days_from_snapshot_start_exclusive': SNAPSHOT_SPAN_EXCLUSIVE_DAYS,
                   'max_strategy_evaluation_days': SNAPSHOT_SPAN_EXCLUSIVE_DAYS,
                   'max_strategy_warmup_lookback_days': STRATEGY_WARMUP_LOOKBACK_DAYS,
                   'max_strategy_warmup_bars': STRATEGY_WARMUP_BARS},
        'request_schemas': {'strategy': TypeAdapter(ExplicitStrategyRequest | SearchStrategyRequest).json_schema(),
                            'factor': TypeAdapter(ExploreFactorRequest | ConfirmFactorRequest).json_schema(),
                            'pool_probe': FactorPoolProbe.model_json_schema()},
        'request_notes': ['Use an explicit unique subset of listed symbols. Factors use max_research_end; strategies use max_strategy_end and a bounded evaluation span.',
                          'Omit unused keys. Use either candidates or search_method/search_parameters/trials, never both.',
                          'Use candidates: [] only for a strategy with no optimizable parameters.',
                          'A null max_research_end means there is no eligible date range. Preflight still checks observations and dependencies.',
                          'Use supported factor IDs or draft_ aliases. When supplying factor_exploration, give each submitted factor and draft a direction.',
                          'Independent confirmation requires factor_exploration and a trusted research_series.'],
        'examples': {
            'search': {'strategy_id': 'example_strategy', 'search_method': 'tpe', 'search_parameters': ['lookback'], 'trials': 4},
            'explicit': {'strategy_id': 'example_strategy', 'candidates': [{'lookback': 20}]},
            'factor': {'factor_ids': ['existing_factor'], 'factor_mode': 'exploration', 'factor_exploration': {
                'drafts': {'draft_price': {'formula': 'close'}},
                'directions': {'existing_factor': 'negative', 'draft_price': 'positive'},
                'combinations': [{'existing_factor': 1, 'draft_price': 2}]}},
        },
    }
