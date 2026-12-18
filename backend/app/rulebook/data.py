"""规则库行情视图与特征计算。

只读取本地 data/kline_daily 原始日线（经数据源同步落盘）与 data/adj_factor；
复权价只用于指标与收益计算，涨跌停判定使用不复权价与板块默认幅度。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import date
from pathlib import Path

import polars as pl

from app.parquet import scan_daily_parquet
from app.price_limits import polars_limit_price, polars_price_limit_pct

logger = logging.getLogger(__name__)

BASE_FIELDS = {
    "open", "high", "low", "close", "volume", "amount",
    "raw_open", "raw_high", "raw_low", "raw_close",
    "prev_close", "change_pct",
    "limit_up_5d", "limit_up_10d", "pullback_5d",
    "consecutive_limit_ups", "limit_up_price", "limit_down_price",
    "hit_limit_up", "hit_limit_down", "one_word_limit_up",
    "is_tradable", "avg_amount_5d",
}
MA_FIELDS = {f"ma{n}" for n in (5, 10, 20, 30, 60)}
EMA_FIELDS = {f"ema{n}" for n in (5, 10, 20, 30, 60)}
OTHER_FIELDS = {
    "high_60d", "low_60d",
    "momentum_5d", "momentum_10d", "momentum_20d", "momentum_30d", "momentum_60d",
    "vol_ma5", "vol_ma10", "vol_ratio_5d", "annual_vol_20d",
}
FEATURE_FIELDS = BASE_FIELDS | MA_FIELDS | EMA_FIELDS | OTHER_FIELDS

# 明确不支持（数据源无历史/无覆盖）：校验时给出可读错误
UNSUPPORTED_FIELDS = {
    "turnover_rate": "换手率依赖历史股本/流通股本，当前规则库数据视图不提供（财务数据源未接入）",
    "consecutive_limit_downs": "跌停连板字段当前规则库数据视图不提供",
    "raw_prev_close": "不支持字段 raw_prev_close",
}


def daily_partition_files(
    data_dir: Path,
    start: date | None = None,
    end: date | None = None,
) -> list[str]:
    """按日期分区直接列出日线文件（os.scandir 单层扫描），避免 pathlib 大量分区 glob 的平方级开销。"""
    root = Path(data_dir) / "kline_daily"
    try:
        with os.scandir(root) as it:
            names = sorted(e.name for e in it if e.name.startswith("date=") and e.is_dir())
    except OSError:
        return []
    out: list[str] = []
    for name in names:
        try:
            d = date.fromisoformat(name[len("date="):])
        except ValueError:
            continue
        if start is not None and d < start:
            continue
        if end is not None and d > end:
            continue
        p = root / name / "part.parquet"
        if p.is_file():
            out.append(str(p))
    return out


def load_raw_daily(
    data_dir: Path,
    start: date | None = None,
    end: date | None = None,
    symbols: list[str] | None = None,
) -> pl.DataFrame:
    """从本地 kline_daily 分区读取原始日线；无数据返回规范空表。"""
    schema = {
        "symbol": pl.Utf8, "date": pl.Date, "open": pl.Float64, "high": pl.Float64,
        "low": pl.Float64, "close": pl.Float64, "volume": pl.Float64, "amount": pl.Float64,
    }
    files = daily_partition_files(Path(data_dir), start=start, end=end)
    if not files:
        return pl.DataFrame(schema=schema)
    lf = scan_daily_parquet(files)
    if start is not None:
        lf = lf.filter(pl.col("date") >= start)
    if end is not None:
        lf = lf.filter(pl.col("date") <= end)
    if symbols:
        lf = lf.filter(pl.col("symbol").is_in(symbols))
    df = lf.select([c for c in schema if c in lf.collect_schema().names()]).collect()
    if df.is_empty():
        return pl.DataFrame(schema=schema)
    return df.with_columns(
        pl.col("symbol").cast(pl.Utf8),
        pl.col("date").cast(pl.Date),
        *[pl.col(c).cast(pl.Float64, strict=False) for c in ("open", "high", "low", "close", "volume", "amount")],
    ).unique(subset=["symbol", "date"], keep="last").sort(["symbol", "date"])


def load_adj_factors(data_dir: Path) -> pl.DataFrame:
    root = Path(data_dir) / "adj_factor"
    if not root.exists():
        return pl.DataFrame(schema={"symbol": pl.Utf8, "trade_date": pl.Date, "ex_factor": pl.Float64})
    files = sorted(root.glob("*.parquet"))
    if not files:
        return pl.DataFrame(schema={"symbol": pl.Utf8, "trade_date": pl.Date, "ex_factor": pl.Float64})
    try:
        df = pl.read_parquet([str(f) for f in files])
    except Exception as e:  # noqa: BLE001
        logger.warning("rulebook 读取复权因子失败，按不复权处理: %s", e)
        return pl.DataFrame(schema={"symbol": pl.Utf8, "trade_date": pl.Date, "ex_factor": pl.Float64})
    if df.is_empty() or not {"symbol", "trade_date", "ex_factor"} <= set(df.columns):
        return pl.DataFrame(schema={"symbol": pl.Utf8, "trade_date": pl.Date, "ex_factor": pl.Float64})
    return (
        df.with_columns(
            pl.col("symbol").cast(pl.Utf8),
            pl.col("trade_date").cast(pl.Date, strict=False),
            pl.col("ex_factor").cast(pl.Float64, strict=False),
        )
        .select("symbol", "trade_date", "ex_factor")
        .drop_nulls()
        .filter(pl.col("ex_factor").is_finite() & (pl.col("ex_factor") > 0))
        .unique(subset=["symbol", "trade_date"])
        .sort(["symbol", "trade_date"])
    )


def _add_forward_ratio(df: pl.DataFrame, adj: pl.DataFrame) -> pl.DataFrame:
    if adj.is_empty():
        return df.with_columns(pl.lit(1.0).alias("_ratio"))
    fs = adj.with_columns(pl.col("ex_factor").cum_prod().over("symbol").alias("_cum"))
    total = fs.group_by("symbol").agg(pl.col("_cum").last().alias("_total"))
    out = (
        df.sort(["symbol", "date"])
        .join_asof(fs.sort(["symbol", "trade_date"]), left_on="date", right_on="trade_date",
                   by="symbol", strategy="backward", check_sortedness=False)
        .join(total, on="symbol", how="left")
        .with_columns((pl.col("_cum").fill_null(1.0) / pl.col("_total").fill_null(1.0)).alias("_ratio"))
        .drop(["_cum", "_total", "trade_date", "ex_factor"])
    )
    return out


def build_features(
    raw: pl.DataFrame,
    needed_fields: set[str] | None = None,
    adj: pl.DataFrame | None = None,
    *,
    compact: bool = False,
) -> pl.DataFrame:
    """由原始日线构造评估/选池特征。

    needed_fields 指定规则引用字段，只计算必要派生列以控制全市场 5 年内存占用；
    None 表示基础集合（不含均线/动量等重列）。
    """
    if raw.is_empty():
        return raw
    needed = set(needed_fields or set()) | {"open", "high", "low", "close", "amount"}
    df = raw.sort(["symbol", "date"]).with_columns(
        pl.col("open").alias("raw_open"),
        pl.col("high").alias("raw_high"),
        pl.col("low").alias("raw_low"),
        pl.col("close").alias("raw_close"),
    )
    if "_ratio" not in df.columns:
        df = _add_forward_ratio(df, adj if adj is not None else pl.DataFrame())
    df = df.with_columns(
        (pl.col("raw_open") * pl.col("_ratio")).alias("open"),
        (pl.col("raw_high") * pl.col("_ratio")).alias("high"),
        (pl.col("raw_low") * pl.col("_ratio")).alias("low"),
        (pl.col("raw_close") * pl.col("_ratio")).alias("close"),
        pl.col("raw_close").shift(1).over("symbol").alias("_prev_raw_close"),
    )
    expr_map: list[pl.Expr] = []
    # 基础派生
    expr_map.append((pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("prev_close_ret"))
    # prev_close 在 custom_signals 语义里是昨日收（价格），change_pct 才是涨跌幅
    df = df.with_columns(
        pl.col("close").shift(1).over("symbol").alias("prev_close"),
        (pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0).alias("change_pct"),
    )
    # 涨跌停价格（不复权 + 板块默认幅度，不识别 ST 5%）
    pct = polars_price_limit_pct(pl.col("symbol"), pl.col("date"), pl.lit(False))
    prev_raw = pl.col("_prev_raw_close")
    df = df.with_columns(
        pl.when(prev_raw.is_not_null() & (prev_raw > 0))
        .then(polars_limit_price(prev_raw, pct, up=True))
        .otherwise(None).alias("limit_up_price"),
        pl.when(prev_raw.is_not_null() & (prev_raw > 0))
        .then(polars_limit_price(prev_raw, pct, up=False))
        .otherwise(None).alias("limit_down_price"),
    ).with_columns(
        (pl.col("raw_close") >= pl.col("limit_up_price") - 0.005).fill_null(False).alias("hit_limit_up"),
        (pl.col("raw_close") <= pl.col("limit_down_price") + 0.005).fill_null(False).alias("hit_limit_down"),
        (
            (pl.col("raw_open") >= pl.col("limit_up_price") - 0.005)
            & (pl.col("raw_low") >= pl.col("limit_up_price") - 0.005)
        ).fill_null(False).alias("one_word_limit_up"),
        pl.col("amount").rolling_mean(5, min_samples=1).over("symbol").alias("avg_amount_5d"),
    ).with_columns(
        pl.col("hit_limit_up").cast(pl.Int8).rolling_max(5, min_samples=1).over("symbol").alias("limit_up_5d"),
        pl.col("hit_limit_up").cast(pl.Int8).rolling_max(10, min_samples=1).over("symbol").alias("limit_up_10d"),
        pl.when(pl.col("hit_limit_up"))
        .then(pl.col("hit_limit_up").cast(pl.Int32).cum_sum().over("symbol"))
        .otherwise(0)
        .alias("_lu_cum"),
    )
    # 连板：连续 hit_limit_up 计数
    def _streak(colname: str) -> pl.Expr:
        c = pl.col(colname)
        idx = pl.int_range(0, pl.len()).over("symbol")
        last_false = pl.when(~c).then(idx).otherwise(None).forward_fill().over("symbol")
        return (idx - last_false.fill_null(-1)).cast(pl.Int32)

    df = df.with_columns(_streak("hit_limit_up").alias("consecutive_limit_ups"))
    # 近 5 日高点回撤
    df = df.with_columns(
        (pl.col("close") / pl.col("high").rolling_max(5, min_samples=1).over("symbol") - 1.0).alias("pullback_5d")
    )
    # 均线/EMA
    for n in (5, 10, 20, 30, 60):
        if f"ma{n}" in needed:
            df = df.with_columns(pl.col("close").rolling_mean(n, min_samples=n).over("symbol").alias(f"ma{n}"))
        if f"ema{n}" in needed:
            df = df.with_columns(pl.col("close").ewm_mean(span=n, adjust=False, min_samples=1).over("symbol").alias(f"ema{n}"))
    if "high_60d" in needed:
        df = df.with_columns(pl.col("high").rolling_max(60, min_samples=1).over("symbol").alias("high_60d"))
    if "low_60d" in needed:
        df = df.with_columns(pl.col("low").rolling_min(60, min_samples=1).over("symbol").alias("low_60d"))
    for n in (5, 10, 20, 30, 60):
        if f"momentum_{n}d" in needed:
            df = df.with_columns((pl.col("close") / pl.col("close").shift(n).over("symbol") - 1.0).alias(f"momentum_{n}d"))
    if "vol_ma5" in needed:
        df = df.with_columns(pl.col("volume").rolling_mean(5, min_samples=1).over("symbol").alias("vol_ma5"))
    if "vol_ma10" in needed:
        df = df.with_columns(pl.col("volume").rolling_mean(10, min_samples=1).over("symbol").alias("vol_ma10"))
    if "vol_ratio_5d" in needed:
        vol_ma5 = pl.col("volume").rolling_mean(5, min_samples=1).over("symbol")
        df = df.with_columns((pl.col("volume") / vol_ma5).alias("vol_ratio_5d"))
    if "annual_vol_20d" in needed:
        ret = pl.col("close") / pl.col("close").shift(1).over("symbol") - 1.0
        df = df.with_columns((ret.rolling_std(20, min_samples=2).over("symbol") * (252 ** 0.5)).alias("annual_vol_20d"))
    if "is_tradable" in needed:
        df = df.with_columns((~pl.col("one_word_limit_up")).alias("is_tradable"))
    df = df.with_columns(
        pl.col("open").shift(-1).over("symbol").alias("next_open"),
        pl.col("raw_open").shift(-1).over("symbol").alias("next_raw_open"),
        pl.col("one_word_limit_up").shift(-1).over("symbol").alias("next_one_word_limit_up"),
        pl.col("limit_up_price").shift(-1).over("symbol").alias("next_limit_up_price"),
    )
    if compact:
        # 评估/组合复核专用：只保留评估器与规则引用列，显著降低全市场 5 年面板内存
        base = ["symbol", "date", "open", "high", "low", "close", "volume", "amount",
                "raw_open", "raw_high", "raw_low", "raw_close",
                "prev_close", "change_pct", "one_word_limit_up", "next_open", "next_raw_open",
                "next_one_word_limit_up", "next_limit_up_price"]
        extra = sorted((needed & (BASE_FIELDS | MA_FIELDS | EMA_FIELDS | OTHER_FIELDS))
                       | {"avg_amount_5d", "is_tradable", "prev_close_ret"})
        keep = [*base, *extra]
    else:
        keep = ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "raw_open", "raw_high", "raw_low", "raw_close", "prev_close", "change_pct", "limit_up_price", "limit_down_price", "hit_limit_up", "hit_limit_down", "one_word_limit_up", "limit_up_5d", "limit_up_10d", "consecutive_limit_ups", "pullback_5d", "avg_amount_5d", "next_open", "next_raw_open", "next_one_word_limit_up", "next_limit_up_price", "_ratio", *sorted(needed & (MA_FIELDS | EMA_FIELDS | OTHER_FIELDS | {"is_tradable"}))]
    return df.select([c for c in dict.fromkeys(keep) if c in df.columns])


def add_forward_returns(features: pl.DataFrame, horizons: list[int]) -> pl.DataFrame:
    """增加 fwd_{h}（T+1 开盘买入，T+h 收盘卖出，复权价）与可行判定列。"""
    df = features.sort(["symbol", "date"])
    exprs: list[pl.Expr] = []
    for h in horizons:
        sell_close = pl.col("close").shift(-h).over("symbol")
        # T+1 一字涨停不可买入 / 缺行情 → 不可成交
        buy_raw = pl.col("next_raw_open")
        next_limit_up = pl.col("next_limit_up_price")
        blocked = (
            pl.col("next_one_word_limit_up").fill_null(True)
            | buy_raw.is_null()
            | next_limit_up.is_null()
            | (buy_raw >= next_limit_up - 0.005)
        )
        exprs.append(
            pl.when(~blocked & sell_close.is_not_null() & (pl.col("next_open") > 0))
            .then(sell_close / pl.col("next_open") - 1.0)
            .otherwise(None)
            .alias(f"fwd_{h}")
        )
    return df.with_columns(exprs)


def data_version_summary(data_dir: Path, panel: pl.DataFrame) -> dict:
    """规则评估数据视图的可复现摘要（数据范围、样本量、复权因子与行业快照）。"""
    summary: dict = {"data_start": None, "data_end": None, "rows": 0, "symbols": 0,
                     "adj_factor_rows": 0, "industry_snapshot_date": None}
    if not panel.is_empty():
        if "date" in panel.columns:
            summary["data_start"] = str(panel["date"].min())
            summary["data_end"] = str(panel["date"].max())
        summary["rows"] = int(panel.height)
        if "symbol" in panel.columns:
            summary["symbols"] = int(panel["symbol"].n_unique())
    import contextlib

    with contextlib.suppress(Exception):
        summary["adj_factor_rows"] = int(load_adj_factors(Path(data_dir)).height)
    root = Path(data_dir) / "qatdx"
    snapshots = [root / "industry.parquet"]
    hist = root / "industry_history"
    if hist.is_dir():
        snapshots.extend(sorted(hist.glob("date=*/industry.parquet")))
    existing = [p for p in snapshots if p.is_file()]
    if existing:
        latest = existing[-1]
        if latest.parent.name.startswith("date="):
            summary["industry_snapshot_date"] = latest.parent.name[len("date="):]
        else:
            summary["industry_snapshot_date"] = "current"
    raw = json.dumps(summary, sort_keys=True, ensure_ascii=False)
    summary["digest"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return summary
