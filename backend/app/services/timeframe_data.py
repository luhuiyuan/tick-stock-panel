"""周线/月线聚合：把日线基础行情合成为策略可消费的周期K。

指标必须在该周期K上重新计算，不能把日线指标直接聚合后复用。
"""
from __future__ import annotations

from typing import Iterable

import polars as pl

SUPPORTED_STRATEGY_TIMEFRAMES = frozenset({"1d", "1m", "1w", "1M"})
RESAMPLED_TIMEFRAMES = frozenset({"1w", "1M"})
_DAILY_BARS_PER_PERIOD = {"1w": 5, "1M": 23}
_BASE_COLUMNS = (
    "symbol", "date", "open", "high", "low", "close", "volume", "amount",
    "raw_close", "raw_high", "raw_low", "turnover_rate",
    "consecutive_limit_ups", "consecutive_limit_downs",
)


def normalize_timeframe(timeframe: str | None) -> str:
    """统一周期别名；未知周期保持原值交给策略校验拒绝。"""
    value = str(timeframe or "1d")
    aliases = {"1W": "1w", "weekly": "1w", "1mo": "1M", "monthly": "1M"}
    return aliases.get(value, value)


def required_daily_bars(timeframe: str, period_bars: int) -> int:
    """将策略所需周期K根数放大为需要的日线窗口。"""
    tf = normalize_timeframe(timeframe)
    bars = max(int(period_bars or 1), 1)
    factor = _DAILY_BARS_PER_PERIOD.get(tf)
    if factor is None:
        return bars
    return bars * factor + factor


def daily_bars_to_periods(timeframe: str, daily_bars: int) -> int:
    """日线根数对应的周期K大致根数（仅用于暖机提示）。"""
    factor = _DAILY_BARS_PER_PERIOD.get(normalize_timeframe(timeframe))
    if factor is None:
        return int(daily_bars)
    return max(int(daily_bars) // factor, 0)


def _period_expr(timeframe: str) -> pl.Expr:
    if timeframe == "1w":
        return pl.col("date").dt.truncate("1w")
    if timeframe == "1M":
        return pl.col("date").dt.truncate("1mo")
    raise ValueError(f"unsupported resample timeframe: {timeframe!r}")


def resample_daily_bars(df: pl.DataFrame, timeframe: str, carry_columns: Iterable[str] = ()) -> pl.DataFrame:
    """把日线基础行情聚合为周线/月线，日期标签使用周期内最后一个交易日。

    carry_columns 用于标的静态/半静态字段（名称、股本等），取周期内最后一条。
    """
    tf = normalize_timeframe(timeframe)
    if tf not in RESAMPLED_TIMEFRAMES or df.is_empty():
        return df
    if "symbol" not in df.columns or "date" not in df.columns:
        raise ValueError("周期聚合需要 symbol 和 date 列")
    required = {"open", "high", "low", "close", "volume", "amount"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"周期聚合缺少行情列: {sorted(missing)}")

    available = [c for c in _BASE_COLUMNS if c in df.columns]
    for col in carry_columns:
        if col in df.columns and col not in available:
            available.append(col)
    source = df.select(available).sort(["symbol", "date"])
    aggs: list[pl.Expr] = [
        pl.col("date").last().alias("date"),
        pl.col("open").first().alias("open"),
        pl.col("high").max().alias("high"),
        pl.col("low").min().alias("low"),
        pl.col("close").last().alias("close"),
        pl.col("volume").sum().alias("volume"),
        pl.col("amount").sum().alias("amount"),
    ]
    if "raw_close" in source.columns:
        aggs.append(pl.col("raw_close").last().alias("raw_close"))
    if "raw_high" in source.columns:
        aggs.append(pl.col("raw_high").max().alias("raw_high"))
    if "raw_low" in source.columns:
        aggs.append(pl.col("raw_low").min().alias("raw_low"))
    if "turnover_rate" in source.columns:
        aggs.append(pl.col("turnover_rate").sum().alias("turnover_rate"))
    # 连板状态只作为日线字段存在；周期帧保留最后一值以免旧信号物化时缺列，
    # 但周/月策略不应把连板数当作周期规则。
    for col in ("consecutive_limit_ups", "consecutive_limit_downs"):
        if col in source.columns:
            aggs.append(pl.col(col).last().alias(col))
    seen = set(source.columns)
    for col in carry_columns:
        if col in seen or col not in df.columns:
            continue
        aggs.append(pl.col(col).last().alias(col))
        seen.add(col)

    return (
        source.group_by(["symbol", _period_expr(tf).alias("_period")], maintain_order=True)
        .agg(aggs)
        .sort(["symbol", "date"])
        .drop("_period")
    )


def collect_custom_signal_columns(engine, strategy_ids: Iterable[str], overrides_map: dict[str, dict] | None = None) -> set[str]:
    """收集待执行策略实际引用的 csg_ 列，供周期帧按需注入。"""
    needed: set[str] = set()
    if engine is None:
        return needed
    overrides_map = overrides_map or {}
    for sid in strategy_ids:
        if not engine.has(sid):
            continue
        strategy = engine.get(sid)
        override = overrides_map.get(sid) or {}
        for key, default in (
            ("entry_signals", strategy.entry_signals),
            ("exit_signals", strategy.exit_signals),
        ):
            values = override.get(key, default) if isinstance(override, dict) else default
            for name in values or []:
                if str(name).startswith(("csg_", "signal_")):
                    needed.add(str(name))
        for name in strategy.required_features or ():
            if str(name).startswith(("csg_", "signal_")):
                needed.add(str(name))
    return needed


def strategy_primary_timeframe(meta: dict | None, execution_backend: str | None = None) -> str:
    """按与前端一致的优先级选择策略的主周期。"""
    if execution_backend == "minute_filter":
        return "1m"
    tfs = (meta or {}).get("timeframes") or ["1d"]
    for tf in ("1m", "1w", "1M", "1d"):
        if tf in tfs:
            return tf
    return str(tfs[0])


def resample_strategy_panel(
    panel: pl.DataFrame,
    timeframe: str,
    *,
    carry_columns: Iterable[str] = (),
    signal_columns: Iterable[str] = (),
) -> pl.DataFrame:
    """把回测日线特征面板转为周期面板：聚合基础量价后重算指标与信号。"""
    tf = normalize_timeframe(timeframe)
    if tf not in RESAMPLED_TIMEFRAMES:
        return panel
    weekly = resample_daily_bars(panel, tf, carry_columns=carry_columns)
    from app.indicators.pipeline import compute_indicators, compute_signals

    weekly = compute_indicators(weekly)
    needed = {str(c) for c in signal_columns if str(c).startswith(("csg_", "signal_"))}
    if needed:
        weekly = compute_signals(weekly, needed=needed)
    return weekly


MTF_DAILY_HISTORY_BARS = 330
MTF_ALIGNED_COLUMNS = frozenset({
    "w_open", "w_high", "w_low", "w_close", "w_volume", "w_volume_ma20",
    "w_high_60", "w_ma5", "w_ma10", "w_ma20", "w_volume_ma5", "w_ma5_up", "w_ma20_up",
    "m_open", "m_high", "m_low", "m_close", "m_volume", "m_high_12", "m_ma5", "m_ma5_up",
})
MTF_FACTOR_PREFIX = "uf_mtf_"


def needs_higher_timeframe_features(feature_names: Iterable[str]) -> bool:
    return any(str(name).startswith(MTF_FACTOR_PREFIX) for name in feature_names)


def _attach_one_timeframe(daily: pl.DataFrame, timeframe: str, prefix: str, feature_builder) -> pl.DataFrame:
    bars = resample_daily_bars(daily, timeframe)
    if bars.is_empty():
        return daily
    bars = bars.sort(["symbol", "date"])
    bars = feature_builder(bars).sort(["symbol", "date"])
    if timeframe == "1w":
        period_start = pl.col("date").dt.truncate("1w")
        effective_from = (period_start + pl.duration(days=7)).cast(pl.Date)
    else:
        period_start = pl.col("date").dt.truncate("1mo")
        effective_from = period_start.dt.offset_by("1mo")
    right = bars.select(
        [pl.col("symbol"), effective_from.alias("_mtf_effective_from")]
        + [c for c in bars.columns if c.startswith(prefix)]
    ).sort("_mtf_effective_from")
    left = daily.sort("date")
    return left.join_asof(
        right,
        left_on="date",
        right_on="_mtf_effective_from",
        by="symbol",
        strategy="backward",
    ).drop("_mtf_effective_from")


def attach_higher_timeframe_features(daily: pl.DataFrame) -> pl.DataFrame:
    """给日线帧附加上一完整自然周的周线特征与上一完整自然月的月线特征。

    只用已结束周期，避免用本周/本月尚未走完的K线造成未来函数。
    """
    if daily.is_empty() or "symbol" not in daily.columns or "date" not in daily.columns:
        return daily
    required = {"open", "high", "low", "close", "volume", "amount"}
    if not required.issubset(set(daily.columns)):
        return daily

    def weekly_features(bars: pl.DataFrame) -> pl.DataFrame:
        out = bars.with_columns([
            pl.col("open").alias("w_open"),
            pl.col("high").alias("w_high"),
            pl.col("low").alias("w_low"),
            pl.col("close").alias("w_close"),
            pl.col("volume").alias("w_volume"),
            pl.col("volume").rolling_mean(window_size=20).over("symbol").alias("w_volume_ma20"),
            pl.col("high").rolling_max(window_size=60).over("symbol").alias("w_high_60"),
            pl.col("close").rolling_mean(window_size=5).over("symbol").alias("w_ma5"),
            pl.col("close").rolling_mean(window_size=10).over("symbol").alias("w_ma10"),
            pl.col("close").rolling_mean(window_size=20).over("symbol").alias("w_ma20"),
            pl.col("volume").rolling_mean(window_size=5).over("symbol").alias("w_volume_ma5"),
        ])
        return out.with_columns([
            (pl.col("w_ma5") > pl.col("w_ma5").shift(1).over("symbol")).alias("w_ma5_up"),
            (pl.col("w_ma20") > pl.col("w_ma20").shift(1).over("symbol")).alias("w_ma20_up"),
        ])

    def monthly_features(bars: pl.DataFrame) -> pl.DataFrame:
        out = bars.with_columns([
            pl.col("open").alias("m_open"),
            pl.col("high").alias("m_high"),
            pl.col("low").alias("m_low"),
            pl.col("close").alias("m_close"),
            pl.col("volume").alias("m_volume"),
            pl.col("high").rolling_max(window_size=12).over("symbol").alias("m_high_12"),
            pl.col("close").rolling_mean(window_size=5).over("symbol").alias("m_ma5"),
        ])
        return out.with_columns([
            (pl.col("m_ma5") > pl.col("m_ma5").shift(1).over("symbol")).alias("m_ma5_up"),
        ])

    out = _attach_one_timeframe(daily, "1w", "w_", weekly_features)
    out = _attach_one_timeframe(out, "1M", "m_", monthly_features)
    return out


def strategies_need_higher_timeframe(engine, strategy_ids: Iterable[str]) -> bool:
    if engine is None:
        return False
    for sid in strategy_ids or ():
        try:
            strategy = engine.get(sid)
        except Exception:
            continue
        names = set(getattr(strategy, "required_features", frozenset()) or ())
        if needs_higher_timeframe_features(names):
            return True
    return False
