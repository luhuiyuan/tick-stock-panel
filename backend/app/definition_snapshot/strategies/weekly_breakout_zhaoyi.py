"""周线突破（赵姨）—— 月线定趋势、周线定方向、日线找进出点。

源自「赵姨分享的周线炒股核心技巧」：
  1. 月线看大趋势：月线收盘站上 N 月均线才值得操作（过滤趋势走弱标的）。
  2. 周线看方向（定盘星）：
     - 起爆点买入：本周收盘价创最近 4 周收盘价新高（收盘确认，比盘中高点更严格）。
     - 见顶卖出：本周收盘价跌破前 2 周的最低价。
  3. 日线找进出点：信号在每周最后一个交易日的日线 bar 上触发，次日开盘成交。

实现口径说明：
  - 信号引擎本身只支持 daily/intraday，故周/月规则由本策略在日线矩阵上按 ISO
    周/月聚合实现，再映射回周最后一根日线 bar（回测按 open(T+1) 成交）。
  - 周线「收盘价」= 该周最后一个交易日的收盘价；周线「最低价」= 该周日内最低价的最小值。
  - 「创 4 周新高」用前 4 个完整周的周收盘最大值比较（不含当周），
    「跌破前 2 周最低」用前 2 个完整周的周最低价最小值比较。
  - 月线过滤用月线收盘 > N 月简单均线；月线数据不足时不过滤（放行）。
"""

from __future__ import annotations

from datetime import date

import numpy as np

from app.backtest.matrix import MarketDataMatrix, SignalMatrix, make_signal_matrix

META = {
    "id": "weekly_breakout_zhaoyi",
    "name": "周线突破（赵姨）",
    "description": "月线站上月线均线过滤趋势，周收盘创4周新高买入，跌破前2周最低卖出",
    "tags": ["周线", "唐奇安", "突破", "多周期", "趋势"],
    "asset_types": ["stock", "etf"],
    "timeframes": ["1d"],
    "basic_filter": {
        "price_min": 3,
        "price_max": 300,
        "amount_min": 5e7,
        "exclude_st": True,
        "exclude_new_days": 60,
    },
    "params": [
        {"id": "entry_weeks", "label": "买入：前N周收盘新高", "type": "int", "default": 4, "min": 2, "max": 12, "step": 1},
        {"id": "exit_weeks", "label": "卖出：跌破前N周最低", "type": "int", "default": 2, "min": 1, "max": 8, "step": 1},
        {"id": "month_ma", "label": "月线均线周期(月)", "type": "int", "default": 12, "min": 3, "max": 36, "step": 1},
        {"id": "use_month_filter", "label": "启用月线趋势过滤", "type": "bool", "default": True},
    ],
    "scoring": {"momentum_20d": 1.0},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}

EXECUTION_BACKEND = "matrix_native"
ENTRY_SIGNALS = ["weekly_breakout_buy"]
EXIT_SIGNALS = ["weekly_breakout_sell"]
MAX_HOLD_DAYS = 60


def _period_ids(labels: tuple[str, ...], kind: str) -> tuple[np.ndarray, np.ndarray]:
    """把日线时间戳标签映射为 (周/月) 分组 id 及每个分组的结束行索引。

    返回 (group_id[T], group_end_rows[G])，group_end_rows 为每组最后一行的日线行号。
    """
    rows = len(labels)
    ids = np.empty(rows, dtype=np.int64)
    for i, label in enumerate(labels):
        d = date.fromisoformat(str(label)[:10])
        if kind == "week":
            y, w, _ = d.isocalendar()
            ids[i] = y * 100 + w
        else:  # month
            ids[i] = d.year * 100 + d.month
    # 每组最后一个日线行：np.unique 返回的是首次索引，这里直接取每组最大行号
    unique_ids = np.unique(ids)
    end_rows = np.empty(len(unique_ids), dtype=np.int64)
    for j, gid in enumerate(unique_ids):
        end_rows[j] = int(np.max(np.where(ids == gid)[0]))
    return ids, end_rows


def _aggregate(close: np.ndarray, high: np.ndarray, low: np.ndarray,
               group_ids: np.ndarray, end_rows: np.ndarray):
    """按分组聚合：收盘取组内最后一日、最高取组内最大、最低取组内最小。

    返回 (gclose[G,N], ghigh[G,N], glow[G,N])。
    """
    n_syms = close.shape[1]
    g = len(end_rows)
    gclose = np.empty((g, n_syms), dtype=np.float64)
    ghigh = np.empty((g, n_syms), dtype=np.float64)
    glow = np.empty((g, n_syms), dtype=np.float64)
    for j, end in enumerate(end_rows):
        start = 0 if j == 0 else int(end_rows[j - 1]) + 1
        seg_close = close[start:end + 1]
        seg_high = high[start:end + 1]
        seg_low = low[start:end + 1]
        gclose[j] = seg_close[-1]
        ghigh[j] = np.nanmax(np.where(np.isfinite(seg_high), seg_high, -np.inf), axis=0)
        glow[j] = np.nanmin(np.where(np.isfinite(seg_low), seg_low, np.inf), axis=0)
        ghigh[j] = np.where(np.isfinite(ghigh[j]), ghigh[j], np.nan)
        glow[j] = np.where(np.isfinite(glow[j]), glow[j], np.nan)
    return gclose, ghigh, glow


def _rolling_prev_max(values: np.ndarray, window: int) -> np.ndarray:
    """每个位置取「之前 window 个分组」的最大值（不含当前组）。"""
    g, n = values.shape
    out = np.full((g, n), np.nan, dtype=np.float64)
    for i in range(window, g):
        seg = values[i - window:i]
        finite = np.isfinite(seg)
        out[i] = np.where(
            finite.any(axis=0),
            np.where(finite, seg, -np.inf).max(axis=0),
            np.nan,
        )
    return out


def _rolling_prev_min(values: np.ndarray, window: int) -> np.ndarray:
    g, n = values.shape
    out = np.full((g, n), np.nan, dtype=np.float64)
    for i in range(window, g):
        seg = values[i - window:i]
        finite = np.isfinite(seg)
        out[i] = np.where(
            finite.any(axis=0),
            np.where(finite, seg, np.inf).min(axis=0),
            np.nan,
        )
    return out


class WeeklyBreakoutZhaoyiMatrixStrategy:
    def required_fields(self) -> frozenset[str]:
        return frozenset({"close", "high", "low"})

    def required_warmup_bars(self, params: dict) -> int:
        entry_weeks = int(params.get("entry_weeks", 4))
        exit_weeks = int(params.get("exit_weeks", 2))
        month_ma = int(params.get("month_ma", 12))
        # 月线过滤需要 month_ma 个月的日线；周突破需要 entry_weeks 周（每周约5交易日）
        return max(month_ma * 21 + 5, max(entry_weeks, exit_weeks) * 5 + 5) + 5

    def compute_signals(self, market: MarketDataMatrix, params: dict) -> SignalMatrix:
        entry_weeks = int(params.get("entry_weeks", 4))
        exit_weeks = int(params.get("exit_weeks", 2))
        month_ma = int(params.get("month_ma", 12))
        use_month_filter = bool(params.get("use_month_filter", True))

        labels = market.timestamp_labels
        close = np.asarray(market.close, dtype=np.float64)
        high = np.asarray(market.high, dtype=np.float64)
        low = np.asarray(market.low, dtype=np.float64)

        # ---- 周线聚合 ----
        week_ids, week_end_rows = _period_ids(labels, "week")
        wclose, _, wlow = _aggregate(close, high, low, week_ids, week_end_rows)

        # 买入：本周收盘 > 前 entry_weeks 周的周收盘最大值
        prev_high = _rolling_prev_max(wclose, entry_weeks)
        entry_week = np.isfinite(prev_high) & (wclose > prev_high)

        # 卖出：本周收盘 < 前 exit_weeks 周的周最低价最小值
        prev_low = _rolling_prev_min(wlow, exit_weeks)
        exit_week = np.isfinite(prev_low) & (wclose < prev_low)

        # ---- 月线趋势过滤 ----
        if use_month_filter and len(labels) >= month_ma * 15:
            month_ids, month_end_rows = _period_ids(labels, "month")
            mclose, _, _ = _aggregate(close, high, low, month_ids, month_end_rows)
            g = mclose.shape[0]
            mma = np.full_like(mclose, np.nan)
            if g >= month_ma:
                for i in range(month_ma - 1, g):
                    seg = mclose[i - month_ma + 1:i + 1]
                    finite = np.isfinite(seg)
                    mma[i] = np.where(
                        finite.all(axis=0), seg.mean(axis=0), np.nan
                    )
            month_up = np.isfinite(mma) & (mclose > mma)
            # 把月线判定映射到每个周：用该周最后一个交易日所在的月
            # 注意 month_up 是逐股票的布尔矩阵，必须保留股票维度
            week_month_ok = np.ones((len(week_end_rows), mclose.shape[1]), dtype=bool)
            for wi, end in enumerate(week_end_rows):
                mid = int(np.searchsorted(month_end_rows, end, side="left"))
                mid = min(mid, g - 1)
                week_month_ok[wi] = month_up[mid]
            entry_week = entry_week & week_month_ok

        # ---- 映射回日线矩阵（只在每周最后一根 bar 触发）----
        entry = np.zeros(market.shape, dtype=np.uint8)
        exit_ = np.zeros(market.shape, dtype=np.uint8)
        for wi, row in enumerate(week_end_rows):
            entry[row] = entry_week[wi].astype(np.uint8)
            exit_[row] = exit_week[wi].astype(np.uint8)

        return make_signal_matrix(
            market.shape,
            entry=entry,
            exit=exit_,
            entry_signal_code=np.where(entry > 0, 0, -1).astype(np.int16),
            exit_signal_code=np.where(exit_ > 0, 0, -1).astype(np.int16),
            entry_signal_ids=("weekly_breakout_buy",),
            exit_signal_ids=("weekly_breakout_sell",),
        )


MATRIX_STRATEGY = WeeklyBreakoutZhaoyiMatrixStrategy()
