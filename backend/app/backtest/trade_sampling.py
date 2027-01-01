"""全量候选独立执行报告的展示用交易明细抽样。

统计指标（收益、胜率、回撤等）由引擎按全量候选计算，本模块只裁剪用于展示的
``trades`` 列表，不参与任何指标计算。抽样完全确定（不依赖随机数或 run_id），
同一份全量结果在任何执行路径下都得到同一份样本。
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Sequence

PER_STRATUM = 25
RETURN_BINS = 20
RETURN_MIN = -0.20
RETURN_MAX = 0.20
EXTREME_EACH = 20
PER_SYMBOL_MIN = 1

STRATUM_RULE = "exit_reason_x_return_bin"


def _pnl(trade: Any) -> float | None:
    value = getattr(trade, "pnl_pct", None)
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _return_bin(value: float | None, bins: int) -> int:
    if value is None:
        return 0
    if value <= RETURN_MIN:
        return 0
    if value >= RETURN_MAX:
        return bins - 1
    index = int((value - RETURN_MIN) / (RETURN_MAX - RETURN_MIN) * bins)
    return min(max(index, 0), bins - 1)


def _evenly_spaced(indices: list[int], limit: int) -> list[int]:
    if limit <= 0 or not indices:
        return []
    if len(indices) <= limit:
        return list(indices)
    if limit == 1:
        return [indices[0]]
    span = len(indices) - 1
    return [indices[(i * span) // (limit - 1)] for i in range(limit)]


def sample_candidate_trade_indices(
    trades: Sequence[Any],
    *,
    per_stratum: int | None = None,
    return_bins: int | None = None,
    extreme_each: int | None = None,
    per_symbol_min: int | None = None,
) -> tuple[list[int], dict[str, Any] | None]:
    """返回保留下标（升序）与抽样元数据；样本会覆盖全量时返回全部且元数据为 None。"""
    total = len(trades)
    if total == 0:
        return [], None

    per_stratum = PER_STRATUM if per_stratum is None else per_stratum
    return_bins = RETURN_BINS if return_bins is None else return_bins
    extreme_each = EXTREME_EACH if extreme_each is None else extreme_each
    per_symbol_min = PER_SYMBOL_MIN if per_symbol_min is None else per_symbol_min

    pnls = [_pnl(t) for t in trades]
    order_keys = [
        (str(getattr(t, "entry_date", "")), str(getattr(t, "symbol", "")),
         str(getattr(t, "exit_date", "")))
        for t in trades
    ]

    selected: set[int] = set()

    strata: dict[tuple[str, int], list[int]] = defaultdict(list)
    for idx, trade in enumerate(trades):
        reason = str(getattr(trade, "exit_reason", "") or "")
        strata[(reason, _return_bin(pnls[idx], return_bins))].append(idx)
    for members in strata.values():
        members.sort(key=lambda i: (order_keys[i], i))
        selected.update(_evenly_spaced(members, per_stratum))

    valid = [idx for idx in range(total) if pnls[idx] is not None]
    if extreme_each > 0 and valid:
        ranked_high = sorted(valid, key=lambda i: (-pnls[i], order_keys[i], i))
        ranked_low = sorted(valid, key=lambda i: (pnls[i], order_keys[i], i))
        selected.update(ranked_high[:extreme_each])
        selected.update(ranked_low[:extreme_each])

    if per_symbol_min > 0:
        covered = {str(getattr(trades[i], "symbol", "")) for i in selected}
        by_symbol: dict[str, list[int]] = defaultdict(list)
        for idx, trade in enumerate(trades):
            by_symbol[str(getattr(trade, "symbol", ""))].append(idx)
        for symbol, members in by_symbol.items():
            if symbol in covered:
                continue
            members.sort(key=lambda i: (
                0.0 if pnls[i] is None else pnls[i], order_keys[i], i,
            ))
            selected.add(members[len(members) // 2])

    if len(selected) >= total:
        return list(range(total)), None

    metadata = {
        "method": STRATUM_RULE,
        "population": total,
        "kept": len(selected),
        "stratum_rule": "exit_reason x return_bin",
        "per_stratum": per_stratum,
        "return_bins": return_bins,
        "extreme_each": extreme_each,
        "per_symbol_min": per_symbol_min,
    }
    return sorted(selected), metadata


def sample_candidate_trades(
    trades: Sequence[Any],
    *,
    per_stratum: int | None = None,
    return_bins: int | None = None,
    extreme_each: int | None = None,
    per_symbol_min: int | None = None,
) -> tuple[list[Any], dict[str, Any] | None]:
    """按展示抽样口径裁剪候选交易；样本覆盖全量时原样返回。"""
    indices, metadata = sample_candidate_trade_indices(
        trades,
        per_stratum=per_stratum,
        return_bins=return_bins,
        extreme_each=extreme_each,
        per_symbol_min=per_symbol_min,
    )
    if metadata is None:
        return list(trades), None
    return [trades[i] for i in indices], metadata
