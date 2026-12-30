"""二板回调低吸 — 两连板后巨量阴线洗盘, 回踩首板中点不破, 新低序列确认后再收阳上车

战法来源: 抖音「作手凌云」二板低吸战法 (口播规则的工程化落地)。

事件序列 (逐股历史窗口, 状态机):
  1. 两连板: 回看窗口内出现二板日 b2 (连板数 >=2), 首板日 b1 为其前一交易日。
  2. 巨量阴线: b2 次日 d0 高开于二板涨停价之上、收阴, 且为阶段高量。
  3. 低吸线: 首板实体中点 L = (open_b1 + close_b1) / 2; 回调全程最低价不破 L。
  4. 新低序列: d0 之后逐日跟踪滚动最低价, 严格创新低的 K 线依次记 1/2/3 号 (同价顺延不重复计数)。
  5. 零号确认: 三号次日为零号 z。
     - 情形 A: 零号收阳 -> 零号日尾盘上车;
     - 情形 B: 零号收阴 -> 其后不破低吸线、调整不超过 max_adjust_days 天, 再度收阳上车。

口径取舍 (口播未量化处, 已固化为可调参数):
  - 「巨量/阶段高量」: 当日量 >= 前5日均量 × vol_mult。
  - 「首板二分之一处」: 首板实体中点 (open+close)/2, 复权口径内部一致。
  - 「调整不超过五天」: 零号之后再收阳的间隔上限 max_adjust_days; 另设二板后总回调天数上限。
  - 守线容忍: 最低价允许低于低吸线 break_tol 以内, 超出即剔除。

执行后端: python_history_legacy (需要历史窗口状态机)。
"""

from __future__ import annotations

import polars as pl

META = {
    "id": "custom_two_board_pullback",
    "name": "二板回调低吸",
    "description": "两连板后巨量阴线洗盘, 回踩首板中点不破, 新低序列走完、零号确认后再收阳低吸",
    "tags": ["涨停", "连板", "回调", "低吸", "短线"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "basic_filter": {
        "price_min": 3,
        "price_max": 100,
        "amount_min": 5e7,
        "exclude_st": True,
        "exclude_new_days": 30,
    },
    "params": [
        {
            "id": "vol_mult",
            "label": "阴线高量倍数(相对前5日均量)",
            "type": "float",
            "default": 1.8,
            "min": 1.0,
            "max": 5.0,
            "step": 0.1,
        },
        {
            "id": "break_tol",
            "label": "低吸线破线容忍(%)",
            "type": "float",
            "default": 2.0,
            "min": 0.0,
            "max": 5.0,
            "step": 0.5,
        },
        {
            "id": "min_new_lows",
            "label": "创新低个数(三号)",
            "type": "int",
            "default": 3,
            "min": 2,
            "max": 6,
            "step": 1,
        },
        {
            "id": "max_adjust_days",
            "label": "零号后再收阳间隔上限(天)",
            "type": "int",
            "default": 5,
            "min": 1,
            "max": 10,
            "step": 1,
        },
        {
            "id": "max_pullback_days",
            "label": "二板后总回调天数上限",
            "type": "int",
            "default": 12,
            "min": 5,
            "max": 25,
            "step": 1,
        },
    ],
    "scoring": {
        "change_pct": 0.4,
        "vol_ratio_5d": 0.3,
        "momentum_5d": 0.3,
    },
    "order_by": "score",
    "descending": True,
    "limit": 100,
}

EXECUTION_BACKEND = "python_history_legacy"
LOOKBACK_DAYS = 30

REQUIRED_FEATURES = {
    "consecutive_limit_ups",
    "limit_up_price",
    "raw_close",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "change_pct",
}

# 入场关联自定义信号「转阳走强」(csg_tb_yang_strong); 严格状态机判定在 filter_history 内完成。
ENTRY_SIGNALS = ["csg_tb_yang_strong"]
EXIT_SIGNALS = ["signal_ma20_breakdown"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 10

RULES = """
1. 近 30 个交易日内出现两连板, 二板次日高开于涨停价之上并收出阶段高量阴线。
2. 以首板实体中点为低吸线, 回调全程最低价不跌破低吸线(容忍 2%)。
3. 阴线之后创新低 K 线依次计数到三号, 三号次日为零号; 零号收阳尾盘上车, 零号收阴则其后不破线、5 日内再度收阳上车。
4. 二板后总回调不超过 12 个交易日, 入场当日须为阳线。
"""


def _is_limit_up(row: dict) -> bool:
    """当日涨停判定: 优先 raw_close >= 涨停判定价, 缺列时回退连板数 >=1。"""
    price = row.get("limit_up_price")
    raw = row.get("raw_close")
    if price is not None and raw is not None:
        return raw >= price
    consec = row.get("consecutive_limit_ups")
    return (consec or 0) >= 1


def _prev_vol_ma5(rows: list[dict], idx: int) -> float | None:
    """前 5 日成交量均值(不含当日); 数据不足返回 None。"""
    start = max(0, idx - 5)
    vols = [r["volume"] for r in rows[start:idx] if r.get("volume") is not None]
    if len(vols) < 3:
        return None
    return sum(vols) / len(vols)


def filter_history(df: pl.DataFrame, params: dict) -> pl.DataFrame:
    """历史窗口状态机: 返回满足二板回调低吸确认条件的行。

    返回所有命中行(含历史区间), 引擎按 as_of 裁剪到目标日。
    """
    if df.is_empty() or "date" not in df.columns:
        return df

    vol_mult = float(params.get("vol_mult", 1.8))
    break_tol = float(params.get("break_tol", 2.0)) / 100.0
    min_lows = int(params.get("min_new_lows", 3))
    max_adjust = int(params.get("max_adjust_days", 5))
    max_pullback = int(params.get("max_pullback_days", 12))

    schema = df.schema
    hits: list[dict] = []

    for _sym, grp in df.partition_by("symbol", as_dict=True).items():
        rows = grp.sort("date").to_dicts()
        n = len(rows)
        if n < 6:
            continue

        # 1. 定位二板日 b2: 当日涨停且前一交易日也涨停; 取窗口内最后一个二板。
        b2_idx = None
        for i in range(1, n):
            if _is_limit_up(rows[i]) and _is_limit_up(rows[i - 1]):
                b2_idx = i
        if b2_idx is None:
            continue

        b1_idx = b2_idx - 1
        d0_idx = b2_idx + 1
        if d0_idx >= n:
            continue

        b1, b2, d0 = rows[b1_idx], rows[b2_idx], rows[d0_idx]

        # 2. 巨量阴线: 高开于二板涨停价之上 + 收阴 + 阶段高量。
        b2_lu_price = b2.get("limit_up_price")
        if b2_lu_price is not None and not (d0["open"] > b2_lu_price):
            continue
        if not (d0.get("close") is not None and d0.get("open") is not None
                and d0["close"] < d0["open"]):
            continue
        prev_vma5 = _prev_vol_ma5(rows, d0_idx)
        if prev_vma5 is not None and d0.get("volume") is not None:
            if not (d0["volume"] >= prev_vma5 * vol_mult):
                continue

        # 3. 低吸线 = 首板实体中点。
        if not b1.get("open") or not b1.get("close"):
            continue
        low_line = (b1["open"] + b1["close"]) / 2
        if low_line <= 0:
            continue

        # 4. 守线检查: d0 之后所有最低价不破低吸线(容忍 break_tol)。
        floor = low_line * (1 - break_tol)
        broken = False
        for j in range(d0_idx, n):
            low_j = rows[j].get("low")
            if low_j is not None and low_j < floor:
                broken = True
                break
        if broken:
            continue

        # 5. 新低序列: 严格创新低计数(同价顺延不重复)。
        new_low_seq: dict[int, int] = {}
        running_min = None
        low_count = 0
        for j in range(d0_idx, n):
            low_j = rows[j].get("low")
            if low_j is None:
                continue
            if running_min is None or low_j < running_min:
                running_min = low_j
                low_count += 1
            new_low_seq[j] = low_count

        third_idx = next((j for j, seq in new_low_seq.items() if seq == min_lows), None)
        if third_idx is None:
            continue

        zero_idx = third_idx + 1
        if zero_idx >= n:
            continue
        zero_row = rows[zero_idx]
        zero_yang = zero_row.get("close") is not None and zero_row.get("open") is not None \
            and zero_row["close"] > zero_row["open"]

        # 6. 信号日确认: 阳线 + 零号后间隔上限内 + 总回调天数内。
        for t in range(zero_idx, n):
            row = rows[t]
            if not (row.get("close") is not None and row.get("open") is not None
                    and row["close"] > row["open"]):
                continue
            gap = t - zero_idx
            if gap > max_adjust:
                continue
            # 情形 B: 零号收阴时, 零号当日不入场, 需其后再度收阳。
            if not zero_yang and gap == 0:
                continue
            if t - b2_idx > max_pullback:
                continue
            hits.append(row)

    return pl.DataFrame(hits, schema=schema)
