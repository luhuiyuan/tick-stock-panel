"""Explicit, subject-scoped discovery of existing research inputs (not an engine job listing)."""
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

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
    # Omit symbols to research every usable name in the frozen snapshot. An explicit
    # list stays capped so a typo cannot quietly turn into a 5000-symbol evaluation.
    symbols: list[str] = Field(default_factory=list, json_schema_extra={'uniqueItems': True})


OBJECTIVE_METRICS = ('sharpe', 'total_return', 'annual_return', 'max_drawdown', 'calmar', 'sortino')


class ValidationWindow(BaseModel):
    """Optional holdout window used to re-check the best candidates of a batch."""
    model_config = ConfigDict(extra='forbid')
    start: date
    end: date
    top_k: int = Field(default=1, ge=1, le=MAX_CANDIDATES, strict=True)


class StrategyBacktestRequest(BaseModel):
    """V1 策略研究请求：走工作区行情与普通策略回测链路，不依赖研究快照。"""
    model_config = ConfigDict(extra='forbid', json_schema_extra={
        'not': {'required': ['params', 'candidates']},
        'dependentRequired': {'validation': ['candidates']},
    })
    strategy_id: str = Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9_.-]{1,128}$')
    start: date
    end: date
    params: dict[str, bool | int | float | str] | None = None
    candidates: list[Annotated[dict[str, bool | int | float | str], Field(min_length=1)]] | None = Field(
        default=None, max_length=MAX_CANDIDATES)
    include_baseline: bool = True
    objective: Literal['sharpe', 'total_return', 'annual_return', 'max_drawdown', 'calmar', 'sortino'] = 'sharpe'
    validation: ValidationWindow | None = None
    symbols: list[str] | None = Field(default=None, json_schema_extra={'uniqueItems': True})
    overrides: dict[str, Any] | None = None
    matching: Literal['close_t', 'open_t', 'open_t+1'] = 'open_t+1'
    entry_fill: Literal['close_t', 'open_t', 'open_t+1'] | None = None
    exit_fill: Literal['close_t', 'open_t+1', 'signal_next_minute'] | None = None
    fees_pct: float = 0.0002
    commission_pct: float | None = None
    stamp_tax_pct: float | None = None
    slippage_bps: float = 5.0
    max_positions: int = 10
    max_exposure_pct: float = 1.0
    initial_capital: float = 1_000_000.0
    position_sizing: Literal['equal', 'score_weight', 'policy'] = 'equal'
    position_policy: str | None = None
    position_policy_params: dict[str, Any] | None = None
    mode: Literal['position', 'full'] = 'position'
    holding_days: int = 5
    asset_type: Literal['stock'] = 'stock'
    minute_fill: bool = False
    regime_filter: dict[str, Any] | None = None
    entry_filters: dict[str, Any] | None = None
    filter_data_version: str | None = None
    price_basis: Literal['qfq', 'hfq', 'dynamic'] = 'qfq'
    audit_future_leak: bool = True

    @model_validator(mode='after')
    def _batch_consistency(self):
        if self.params is not None and self.candidates is not None:
            raise ValueError('params 与 candidates 不能同时传入')
        if self.candidates is not None and len(self.candidates) == 0:
            raise ValueError('candidates 不能为空列表')
        if self.validation is not None and self.candidates is None:
            raise ValueError('validation 仅在 candidates 批量评估时可用')
        return self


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
    from app.config import settings

    return {
        'limits': {'strategy_symbols': MAX_SYMBOLS, 'strategy_candidates': MAX_CANDIDATES,
                   'strategy_validation_top_k': MAX_CANDIDATES,
                   'strategy_ranking_default_days': 365,
                   'factor_candidates': MAX_CANDIDATES,
                   'search_parameters': MAX_PARAMETERS, 'axis_points': MAX_AXIS_SIZE,
                   'strategy_max_days': 186 if settings.backtest_range_guard else None,
                   'symbols': MAX_SYMBOLS, 'max_days_from_snapshot_start_exclusive': SNAPSHOT_SPAN_EXCLUSIVE_DAYS,
                   'max_strategy_evaluation_days': SNAPSHOT_SPAN_EXCLUSIVE_DAYS,
                   'max_strategy_warmup_lookback_days': STRATEGY_WARMUP_LOOKBACK_DAYS,
                   'max_strategy_warmup_bars': STRATEGY_WARMUP_BARS},
        'request_schemas': {'strategy': TypeAdapter(StrategyBacktestRequest).json_schema(),
                            'factor': TypeAdapter(ExploreFactorRequest | ConfirmFactorRequest).json_schema(),
                            'pool_probe': FactorPoolProbe.model_json_schema()},
        'request_notes': [
            'Strategy requests run on the workspace daily data through the normal strategy backtest queue: '
            'omit snapshot_ref; omit symbols for the whole market (explicit symbols are capped). '
            'Pass either one params dict or candidates (up to 8 parameter overrides), never both.',
            'Set include_baseline=true (default) with candidates to add the default-parameter baseline run; '
            'objective selects the ranking metric only, candidates are still proposed by the caller.',
            'validation {start,end,top_k} is optional for candidate batches: the top_k candidates plus the '
            'baseline are always re-run on that non-overlapping holdout window and reported separately, '
            'even when the main-window baseline failed.',
            'A batch job succeeds when at least one run succeeds; failed rows keep status=failed and their '
            'own error, and ranking only covers succeeded runs.',
            'Use research_strategy_ranking to pick a target strategy from uniform whole-market baselines; '
            'ensure_baseline=true queues missing baseline jobs and returns their pending job ids.',
            'Factor requests keep the existing snapshot-based contract unchanged and still require snapshot_ref.',
            'search_method is not supported for strategies. A null strategy_max_days means the server range guard is disabled.',
            'Use research_data_status to read the latest/earliest trading day and current data revisions.',
            'Strategy results add section candidates (comparison table with delta_vs_baseline and rank) and '
            'section validation (holdout metrics); summary carries recommendation.',
            'Research backtests default to explicitly disabling strategy-level loss cooldown through overrides '
            '{cooldown_loss_streak: null, cooldown_days: null}; explicitly enabling cooldown is rejected.',
            'When a task fails, research_status returns a stable stop_reason plus an error summary; '
            'research_result on a failed task returns state=failed with the same stop_reason/error. '
            'A message like \"在指定区间内未产生买入信号\" means the strategy generated no entry signal: '
            'choose other symbols, window or parameters and retry.',
            'Use supported factor IDs or draft_ aliases. When supplying factor_exploration, give each submitted factor and draft a direction.',
            'Independent confirmation requires factor_exploration and a trusted research_series.'],
        'examples': {
            'strategy': {'strategy_id': 'weekly_breakout_zhaoyi', 'start': '2025-12-16',
                         'end': '2026-12-16', 'params': {'entry_weeks': 4}},
            'strategy_batch': {'strategy_id': 'weekly_breakout_zhaoyi', 'start': '2026-01-01',
                               'end': '2026-06-30', 'candidates': [{'entry_weeks': 3}, {'entry_weeks': 5}],
                               'include_baseline': True, 'objective': 'sharpe',
                               'validation': {'start': '2025-07-01', 'end': '2025-12-31', 'top_k': 1}},
            'factor': {'snapshot_ref': {'job_id': 'a' * 64, 'node_id': 'prices', 'snapshot_id': 'b' * 64},
                       'start': '2025-01-01', 'end': '2025-03-01', 'symbols': ['600000.SH'],
                       'factor_ids': ['existing_factor'], 'factor_mode': 'exploration', 'factor_exploration': {
                           'drafts': {'draft_price': {'formula': 'close'}},
                           'directions': {'existing_factor': 'negative', 'draft_price': 'positive'},
                           'combinations': [{'existing_factor': 1, 'draft_price': 2}]}},
        },
    }
