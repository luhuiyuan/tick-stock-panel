"""策略回测指标字段表——字段名、别名与用途的唯一来源。

背景：组合回测(position)与独立执行(full)在底层执行库里给同一批逐笔统计起了
两套名字(avg_pnl / avg_return、median_pnl / median_return、avg_holding_days /
avg_duration)，而任务摘要、评估校验、基准对比、列表回退又各自维护字段白名单，
于是同名字段在跨口径引用时对不上。这里把定义收成一张表：新增/改名只改这里，
各处按角色派生(CORE 评估必需字段、SUMMARY_KEYS 任务摘要字段)，不再写字面量列表。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

Numeric = int | float


def _trade_days(stats: Mapping[str, Any], result: Mapping[str, Any]) -> int | None:
    """组合回测 stats 没有有效交易日，从交易明细的开仓日去重推导。"""
    trades = result.get("trades")
    if not isinstance(trades, list):
        return None
    days = {str(t["entry_date"]) for t in trades if isinstance(t, dict) and t.get("entry_date")}
    return len(days) or None


@dataclass(frozen=True)
class MetricField:
    """一个规范指标：对外统一用 name，读取时兼容 aliases（含底层另一套命名）。"""

    name: str
    aliases: tuple[str, ...] = ()
    group: str = "portfolio"          # trade=逐笔统计, portfolio=净值组合摘要
    evaluate: bool = False            # 独立执行评估(CORE)必需字段
    summarize: bool = True            # 进入 tasks.metrics 摘要/列表展示
    derive: Callable[[Mapping[str, Any], Mapping[str, Any]], Numeric | None] | None = None


FIELDS: tuple[MetricField, ...] = (
    MetricField("avg_return", ("avg_pnl",), "trade", evaluate=True),
    MetricField("median_return", ("median_pnl",), "trade", evaluate=True),
    MetricField("win_rate", (), "trade", evaluate=True),
    MetricField("profit_factor", (), "trade", evaluate=True),
    MetricField("n_trades", (), "trade", evaluate=True),
    MetricField("n_days", (), "trade", evaluate=True, derive=_trade_days),
    MetricField("avg_duration", ("avg_holding_days",), "trade", evaluate=True),
    MetricField("total_return"),
    MetricField("annual_return"),
    MetricField("sharpe"),
    MetricField("max_drawdown"),
    MetricField("sortino"),
    MetricField("calmar"),
)

# 独立执行评估(CORE)必需字段，performance_selection._metrics 用它做完整性校验。
CORE: tuple[str, ...] = tuple(field.name for field in FIELDS if field.evaluate)
# 任务摘要(tasks.metrics)允许落库与展示的字段；列表/基准/回退都按它筛选。
SUMMARY_KEYS: tuple[str, ...] = tuple(field.name for field in FIELDS if field.summarize)


def _numeric(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def normalize_metrics(result: Mapping[str, Any]) -> dict[str, Numeric]:
    """把两种回测报告(组合/独立执行)的 stats 归一成同一套规范字段名。"""
    stats = result.get("stats") if isinstance(result, Mapping) else None
    stats = stats if isinstance(stats, Mapping) else {}
    out: dict[str, Numeric] = {}
    for field in FIELDS:
        if not field.summarize:
            continue
        value: Any = None
        for key in (field.name, *field.aliases):
            candidate = stats.get(key)
            if _numeric(candidate):
                value = candidate
                break
        if value is None and field.derive is not None:
            value = field.derive(stats, result)
        if _numeric(value):
            out[field.name] = value
    return out
