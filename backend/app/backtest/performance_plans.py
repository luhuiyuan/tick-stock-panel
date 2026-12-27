"""Produce a small deterministic batch from standard, passing original signal versions."""
import json
from dataclasses import dataclass, replace
from datetime import date
from itertools import combinations, islice

from app.backtest.performance_selection import SelectionRules
from app.backtest.strategy import (
    StrategyBacktestConfig,
    StrategyBacktestService,
    _normalize_signal_name,
)
from app.backtest.worker import encode_backtest_config
from app.services.backtest_job_store import SIGNAL_KEY_PREFIX, BacktestJobStore
from app.services.performance_queue import MAX_CONFIRM, PerformanceQueue
from app.services.performance_signals import FrozenSignalBaseline
from app.strategy import custom_signals


@dataclass(frozen=True)
class SignalEvidence:
    column: str
    version: str
    baseline: str
    standard: bool
    original: bool
    status: str


def prepare_strategy_plans(
    queue: PerformanceQueue, inputs: list[SignalEvidence], *, config: StrategyBacktestConfig,
    baseline: str, template: str, batch: str, dependencies: dict[str, str], rules: SelectionRules,
    max_signals: int, max_pairs: int, local_inputs: dict | None = None, db=None,
) -> list[str]:
    """Internal only: the caller must provide frozen standard evidence and a complete sell template."""
    if not (1 <= max_signals <= MAX_CONFIRM and 0 <= max_pairs <= MAX_CONFIRM - max_signals):
        raise ValueError("计划数量必须在确认批次上限内")
    if not config.research_strategy or set(config.research_strategy) != {
        "exit_signals", "stop_loss", "take_profit", "trailing_stop", "trailing_take_profit_activate",
        "trailing_take_profit_drawdown", "max_hold_days",
    }:
        raise ValueError("需要包含所有启停字段的冻结卖出模板")
    versions = {}
    for row in inputs:
        eligible = (
            row.standard == (local_inputs is None) and row.original
            and row.status == "ok" and row.baseline == baseline
        )
        if not eligible:
            continue
        column = _normalize_signal_name(row.column)
        if column in versions and versions[column] != row.version:
            raise ValueError("同一信号在批次中存在不同计算版本")
        versions[column] = row.version

    def register(columns: tuple[str, ...], refs: tuple[str, ...] = ()) -> str:
        candidate = replace(config, entry_signal_logic="and", research_strategy={
            **config.research_strategy, "entry_signals": list(columns),
        })
        StrategyBacktestService(None, None)._resolve_strategy_definition(candidate)
        frozen_inputs = None
        if local_inputs is not None:
            frozen_inputs = {
                "facts": local_inputs["facts"],
                "signals": {column: local_inputs["signals"][column] for column in columns},
            }
        return queue.register(
            encode_backtest_config(candidate), baseline=baseline, template=template, batch=batch,
            dependencies=dependencies, rules=rules, baselines=refs, db=db,
            versions={column: versions[column] for column in columns}, local_inputs=frozen_inputs,
        )

    singles = {col: register((col,)) for col in sorted(versions)[:max_signals]}
    pairs = islice(combinations(singles, 2), max_pairs)
    return [*singles.values(), *(register((a, b), (singles[a], singles[b])) for a, b in pairs)]


def prepare_local_strategy_plans(store: BacktestJobStore, baseline: FrozenSignalBaseline) -> list[str]:
    if not baseline.local:
        return []
    queue = PerformanceQueue(store)
    version, locked = baseline.snapshot()
    with store.connection() as db:
        rows = db.execute('''SELECT v.sequence,j.config FROM performance_versions v
            JOIN jobs j ON j.request_key=? || v.sequence AND j.state='succeeded'
            WHERE v.kind='signal' AND v.is_current=1 AND json_extract(j.config,'$.baseline_version')=?
            AND json_extract(j.metrics,'$.outcome')='ok'
            AND json_extract(j.metrics,'$.primary.mean')>0
            ORDER BY v.object_id LIMIT 8''', (SIGNAL_KEY_PREFIX + 'signal_assessment:', version)).fetchall()
    inputs, signals = [], {}
    for sequence, config_raw in rows:
        signal = json.loads(config_raw)['signal']
        column = _normalize_signal_name(custom_signals.resolve_column(signal))
        signals[column] = signal
        inputs.append(SignalEvidence(column, str(sequence), version, False, True, 'ok'))
    if not inputs:
        return []
    calendar = locked['calendar']
    config = StrategyBacktestConfig(
        strategy_id='', symbols=None, start=date.fromisoformat(locked['scan']['train_start']),
        end=date.fromisoformat(calendar[-11]), mode='full', entry_fill='open_t+1', exit_fill='open_t+1',
        research_strategy={
            'exit_signals': [], 'stop_loss': None, 'take_profit': None, 'trailing_stop': None,
            'trailing_take_profit_activate': None, 'trailing_take_profit_drawdown': None, 'max_hold_days': 5,
        },
    )
    return prepare_strategy_plans(
        queue, inputs, config=config, baseline=version, template='local-max-hold-5-v1', batch=version,
        dependencies=locked['dependencies'], rules=SelectionRules(5, 3, 0, 0, .01, .05),
        max_signals=8, max_pairs=8, local_inputs={'facts': locked['facts'], 'signals': signals},
    )
