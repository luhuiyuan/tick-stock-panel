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


class StrategyBacktestRequest(BaseModel):
    """V1 策略研究请求：单次请求只评估一组参数（省略 params 即默认参数）。"""
    model_config = ConfigDict(extra='forbid')
    strategy_id: str = Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9_.-]{1,128}$')
    start: date
    end: date
    params: dict[str, bool | int | float | str] | None = None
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

    @model_validator(mode='before')
    @classmethod
    def _reject_batch_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            blocked = [key for key in ('candidates', 'include_baseline', 'objective', 'validation') if key in data]
            if blocked:
                raise ValueError(
                    f"不支持批量请求字段 {'/'.join(blocked)}；每次请求只接受一组 params（省略即默认参数），"
                    "请逐个提交候选参数"
                )
        return data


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


EVOLUTION_GUIDE_VERSION = 'evolution-v1'


def evolution_guide() -> dict[str, Any]:
    """Static evolution workflow shared by every research transport."""
    return {
        'version': EVOLUTION_GUIDE_VERSION,
        'goal': '在全市场数据上为自行选出的策略寻找优于基线的单组参数，并用独立区间复核',
        'steps': [
            {'step': 1, 'action': 'read_data_and_strategies',
             'tools': ['research_data_status', 'research_list_inputs'],
             'notes': '读取最新/最早交易日与数据修订，再读取可用策略列表，确认目标策略可研究。'},
            {'step': 2, 'action': 'rank_and_choose_strategy',
             'tools': ['research_strategy_ranking'],
             'notes': '先 ensure_baseline=false 调用排名并自行选择目标策略；若 baseline_missing 非空，'
                      '改用 ensure_baseline=true 排队补齐基线，轮询 pending_jobs 到终态后重新排名。'
                      '返回的 window 即主区间。每个 item 带 research_state（idle/queued/running/studying/locked）'
                      '与 studied：locked 或被其他电脑（client）研究中的策略不要选；exclude_studied=true 可跳过'
                      '本凭据已研究过的策略。'},
            {'step': 3, 'action': 'read_parameters',
             'tools': ['research_strategy_parameters'],
             'notes': '读取 parameter_domain 与 research_default_overrides；候选只能覆盖 optimizable=true '
                      '且取值在允许域内的参数，不显式开启连亏冷却。'},
            {'step': 4, 'action': 'run_single_request',
             'tools': ['research_preflight', 'research_submit', 'research_status', 'research_result'],
             'notes': '每次请求只评估一组参数：全市场省略 symbols；start/end 取 ranking.window；'
                      '基线请求省略 params，候选请求传一个 params 字典。'
                      '一次只跑一个任务：preflight 通过后用 plan_id 与新的 idempotency_key 提交，'
                      '轮询 research_status 到终态，再读 research_result 的 summary.metrics。'
                      '请求只接受单组 params，传入 candidates/include_baseline/objective/validation 等批量字段会被拒绝。'
                      '提交时调用方会携带本机标识（client，由 MCP 连接的本机配置提供）；首次提交会自动取得该策略的'
                      '研究锁，之后同一台电脑可继续提交，其他电脑提交会被拒绝。'},
            {'step': 5, 'action': 'iterate',
             'tools': ['research_preflight', 'research_submit', 'research_status', 'research_result'],
             'notes': '每轮逐个提交 4-6 组互不相同的候选参数（每个候选独立一次请求），'
                      '自行计算每组 summary.metrics 相对基线指标（sharpe、total_return、max_drawdown 等）的差值并比较；'
                      '最多 4 轮，不重复已测参数；提升停滞或达到 4 轮即停止。'},
            {'step': 6, 'action': 'validate_holdout',
             'tools': ['research_preflight', 'research_submit', 'research_status', 'research_result'],
             'notes': '对最优参数单独提交一次复核请求：同一 params，start/end 改为主区间前一年且不重叠的区间'
                      '（start 为主区间 start 前一年同日、end 为主区间 start 前一天）；'
                      '另单独提交一次省略 params 的同区间基线请求；对比两个 job 的 summary.metrics。'},
            {'step': 7, 'action': 'report',
             'tools': ['research_release', 'research_history'],
             'notes': '结束前必须调用 research_release 释放该策略的研究锁（包括失败或提前停止时），'
                      '再汇报推荐参数、主区间与复核区间相对基线指标（自行计算差值）、过拟合风险与全部相关 job_id。'},
        ],
        'constraints': [
            '同一时间只跑一个任务，每次轮询到终态后再提交下一个',
            '每次 preflight/submit 只包含一组 params（省略即默认参数），不接受 candidates/include_baseline/objective/validation',
            '每轮候选参数互不相同且在参数域内',
            '省略 symbols 即全市场，不缩小标的池',
            '使用 research_default_overrides，不显式开启连亏冷却',
            '同一策略同一时间只允许一台电脑研究；租约 30 分钟无活动自动过期',
            '遇到 STRATEGY_BUSY（其他电脑研究中）或 STRATEGY_LOCKED（人工锁）立即停止，不重试、不换策略绕过',
            '正常结束、失败或提前停止都必须调用 research_release 释放研究锁',
            '只调用工具，不改代码、不提交代码、不删除数据',
        ],
        'failure_policy': '任何工具报错、任务 failed、返回结构不符预期或结果前后不一致时立即停止，'
                          '汇报所在步骤、请求参数、job_id/plan_id 与完整错误原文，不重试、不绕过；'
                          'STRATEGY_BUSY 或 STRATEGY_LOCKED 同样停止并原样汇报错误（含占用电脑名与锁原因）',
        'stop_conditions': [
            '任一工具报错或任务状态为 failed',
            '返回结构或数据与步骤预期不符（字段缺失、结果不一致）',
            '本轮候选均未超过基线，或复核结果未超过基线',
            '已完成 4 轮迭代',
        ],
        'report_fields': [
            'strategy_id', 'main_window', 'validation_window', 'default_params',
            'recommended_params', 'baseline_metrics', 'recommended_metrics',
            'delta_vs_baseline', 'validation_metrics', 'validation_beats_baseline',
            'rounds', 'job_ids', 'overfitting_risks',
        ],
        'limits': contract()['limits'],
    }


def contract():
    from app.config import settings

    return {
        'limits': {'strategy_symbols': MAX_SYMBOLS,
                   'strategy_ranking_default_days': 365,
                   'research_lease_minutes': 30,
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
            'Pass one params dict to evaluate one parameter set; omit params to evaluate the default parameters.',
            'Each preflight/submit request evaluates exactly one parameter set. Batch fields '
            'candidates/include_baseline/objective/validation are rejected; submit one request per candidate '
            'and compare the summary metrics yourself.',
            'Use research_strategy_ranking to pick a target strategy from uniform whole-market baselines; '
            'ensure_baseline=true queues missing baseline jobs and returns their pending job ids. Items carry '
            'research_state (idle/queued/running/studying/locked) and studied; exclude_studied=true hides '
            'strategies this credential has already researched.',
            'Strategy research is locked per strategy for one client (machine name, sent via the X-Research-Client '
            'header or the client tool argument). The first submit acquires the lock; submitting a strategy held '
            'by another client returns STRATEGY_BUSY, a manually locked strategy returns STRATEGY_LOCKED, and a '
            'missing client returns CLIENT_REQUIRED. Call research_release(strategy_id) when the research run ends.',
            'research_history accepts an optional strategy_id filter and returns strategy_id/start/end/params/'
            'is_baseline fields for each strategy task.',
            'Factor requests keep the existing snapshot-based contract unchanged and still require snapshot_ref. '
            'search_method is not supported for workspace strategy requests. A null strategy_max_days means '
            'the server range guard is disabled.',
            'Use research_data_status to read the latest/earliest trading day and current data revisions.',
            'Strategy results are read by section summary/equity/trades/per_symbol.',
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
            'strategy_baseline': {'strategy_id': 'weekly_breakout_zhaoyi', 'start': '2025-12-16',
                                  'end': '2026-12-16'},
            'factor': {'snapshot_ref': {'job_id': 'a' * 64, 'node_id': 'prices', 'snapshot_id': 'b' * 64},
                       'start': '2025-01-01', 'end': '2025-03-01', 'symbols': ['600000.SH'],
                       'factor_ids': ['existing_factor'], 'factor_mode': 'exploration', 'factor_exploration': {
                           'drafts': {'draft_price': {'formula': 'close'}},
                           'directions': {'existing_factor': 'negative', 'draft_price': 'positive'},
                           'combinations': [{'existing_factor': 1, 'draft_price': 2}]}},
        },
    }
