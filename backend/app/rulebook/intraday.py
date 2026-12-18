"""规则库盘中监控：评估最新每日清单池内股票的买入信号。

复用规则库现有 DSL 与日线特征口径：盘中用池内股票的历史日线 + 当前实时快照
拼出当日一根 K 线，再按生效的买入信号加权，达到买入阈值即返回命中。
历史日线按自然日缓存，盘中每轮只替换当日实时行并重算特征。
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.market_time import cn_today
from app.rulebook.data import build_features, load_adj_factors, load_raw_daily
from app.rulebook.dsl import rule_fields, rule_hit_expr
from app.rulebook.service import RulebookService
from app.rulebook.store import RulebookStore

logger = logging.getLogger(__name__)

# 实时快照里已有的日线特征列：当本地历史日线不足时用作补全
_LIVE_FALLBACK_COLS = (
    "change_pct", "ma5", "ma10", "ma20", "ma30", "ma60",
    "vol_ratio_5d", "high_60d", "annual_vol_20d", "consecutive_limit_ups",
)


def load_latest_pool(data_dir: Path) -> tuple[str | None, list[str], dict[str, str]]:
    """读取最新一期每日清单的入池股票代码与名称。"""
    store = RulebookStore(Path(data_dir))
    days = sorted(store.list_daily_days())
    if not days:
        return None, [], {}
    day = days[-1]
    payload = store.load_daily(day) or {}
    symbols: list[str] = []
    names: dict[str, str] = {}
    for item in payload.get("pool") or []:
        sym = str(item.get("symbol") or "").strip()
        if not sym:
            continue
        symbols.append(sym)
        if item.get("name"):
            names[sym] = str(item["name"])
    return day, symbols, names


def _load_history(
    data_dir: Path,
    symbols: list[str],
    today: date,
    cache: dict | None,
) -> pl.DataFrame:
    key = (str(data_dir), today.isoformat(), tuple(symbols))
    if cache is not None and key in cache:
        return cache[key]
    raw = load_raw_daily(data_dir, start=today - timedelta(days=400), symbols=symbols)
    if not raw.is_empty():
        raw = raw.filter(pl.col("date") < today)
    if cache is not None:
        cache.clear()
        cache[key] = raw
    return raw


def _build_live_frame(live_df: pl.DataFrame, symbols: list[str], today: date) -> pl.DataFrame:
    if live_df.is_empty() or "symbol" not in live_df.columns:
        return pl.DataFrame()
    df = live_df.filter(pl.col("symbol").cast(pl.Utf8).is_in(symbols))
    if df.is_empty():
        return pl.DataFrame()
    def col(name: str, default: float | None = None) -> pl.Expr:
        if name in df.columns:
            return pl.col(name).cast(pl.Float64, strict=False)
        return pl.lit(default, dtype=pl.Float64)

    close = col("close")
    out = df.select(
        pl.col("symbol").cast(pl.Utf8),
        close.alias("close"),
        col("open").fill_null(close).alias("open") if "open" in df.columns else close.alias("open"),
        col("high").fill_null(close).alias("high") if "high" in df.columns else close.alias("high"),
        col("low").fill_null(close).alias("low") if "low" in df.columns else close.alias("low"),
        col("volume", 0.0).fill_null(0.0).alias("volume"),
        pl.when(pl.col("amount").is_not_null() & (pl.col("amount") > 0))
        .then(pl.col("amount").cast(pl.Float64, strict=False))
        .otherwise(close * col("volume", 0.0).fill_null(0.0))
        .alias("amount") if "amount" in df.columns else (close * col("volume", 0.0).fill_null(0.0)).alias("amount"),
    ).unique(subset=["symbol"], keep="last").with_columns(
        pl.lit(today).cast(pl.Date).alias("date"),
    )
    return out


def evaluate_live_buy_signals(
    data_dir: Path,
    live_df: pl.DataFrame,
    *,
    today: date | None = None,
    cache: dict | None = None,
) -> list[dict]:
    """对最新每日清单池内股票评估当前生效买入信号，返回达到买入阈值的命中列表。

    live_df: 实时行情快照（至少含 symbol、close，可含 open/high/low/volume/amount
    及 ma20/ma60/vol_ratio_5d 等已计算特征）。
    """
    data_path = Path(data_dir)
    today = today or cn_today()
    day, pool_symbols, names = load_latest_pool(data_path)
    if not pool_symbols:
        return []
    svc = RulebookService(data_path)
    rules = [r for r in svc.list_rules(status="active", type="buy_signal")]
    if not rules:
        return []
    cfg = svc.get_settings()
    threshold = float(cfg.get("buy_threshold", 1.0))

    live = _build_live_frame(live_df, pool_symbols, today)
    if live.is_empty():
        return []
    history = _load_history(data_path, pool_symbols, today, cache)
    if history.is_empty():
        raw = live.select("symbol", "date", "open", "high", "low", "close", "volume", "amount")
    else:
        raw = pl.concat(
            [
                history.select("symbol", "date", "open", "high", "low", "close", "volume", "amount"),
                live.select("symbol", "date", "open", "high", "low", "close", "volume", "amount"),
            ],
            how="vertical_relaxed",
        )
    needed: set[str] = set()
    for r in rules:
        needed |= rule_fields(r)
    # 所有买卖信号可能引用的常用列都在 needed 中；补全信号阈值计算可用列
    needed |= {"ma5", "ma10", "ma20", "ma30", "ma60", "high_60d", "annual_vol_20d"}
    try:
        # 与日线选池/评估同一复权口径；盘中实时行按最新复权因子对齐历史价格
        adj = load_adj_factors(data_path)
        feats = build_features(raw, needed_fields=needed, adj=adj)
    except Exception as e:  # noqa: BLE001
        logger.warning("规则库盘中特征计算失败: %s", e)
        return []
    if feats.is_empty():
        return []
    today_df = feats.filter(pl.col("date") == today)
    if today_df.is_empty():
        return []
    # 本地历史不足时，用实时快照自带的派生列补全（仅补空值）
    fallback_cols = [c for c in _LIVE_FALLBACK_COLS if c in live.columns]
    if fallback_cols:
        live_fb = live.select(["symbol", *[pl.col(c).cast(pl.Float64, strict=False).alias(f"_live_{c}") for c in fallback_cols]])
        today_df = today_df.join(live_fb, on="symbol", how="left")
        for c in fallback_cols:
            expr = (
                pl.when(pl.col(c).is_null())
                .then(pl.col(f"_live_{c}"))
                .otherwise(pl.col(c))
                .alias(c)
            ) if c in today_df.columns else pl.col(f"_live_{c}").alias(c)
            today_df = today_df.with_columns(expr)
        today_df = today_df.drop([f"_live_{c}" for c in fallback_cols])

    live_map = {r["symbol"]: r for r in live.to_dicts()}
    hits: list[dict] = []
    for row in today_df.to_dicts():
        sym = row["symbol"]
        fired: list[dict] = []
        for r in rules:
            try:
                hit = bool(today_df.filter(pl.col("symbol") == sym).select(rule_hit_expr(r).alias("h")).item())
            except Exception:  # noqa: BLE001
                hit = False
            if hit:
                fired.append({"rule_id": r["id"], "name": r.get("name"), "weight": float(r.get("weight", 1.0))})
        total = sum(f["weight"] for f in fired)
        if total < threshold or not fired:
            continue
        live_row = live_map.get(sym) or {}
        hits.append({
            "symbol": sym,
            "name": names.get(sym, ""),
            "price": row.get("close") if row.get("close") is not None else live_row.get("close"),
            "change_pct": row.get("change_pct") if row.get("change_pct") is not None else live_row.get("change_pct"),
            "total_score": round(total, 2),
            "threshold": threshold,
            "fired": fired,
            "daily_date": day,
        })
    return hits