"""试点策略新增公共指标的手算对拍与盘中/盘后口径测试。"""
from __future__ import annotations

import math
from datetime import date, timedelta

import polars as pl
import pytest

from app.indicators.pipeline import compute_enriched_today, compute_indicators
from app.tickflow.repository import DataStore, KlineRepository

TODAY = date(2026, 8, 3)


def _bars(days_count: int = 299) -> pl.DataFrame:
    days: list[date] = []
    d = TODAY - timedelta(days=days_count)
    while d < TODAY:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    rows = []
    for n, symbol in enumerate(("600001.SH", "000002.SZ")):
        for i, day in enumerate([*days, TODAY]):
            trend = (0.035 if n == 0 else -0.015) * min(i, 240)
            close = round(10.0 + n * 5 + trend + 0.8 * math.sin(i * 0.37 + n), 2)
            open_ = round(close * (0.99 + 0.01 * math.sin(i * 0.21)), 2)
            high = round(max(open_, close) * 1.015, 2)
            low = round(min(open_, close) * 0.985, 2)
            rows.append((symbol, day, open_, high, low, close))
    return pl.DataFrame(
        rows,
        schema=["symbol", "date", "open", "high", "low", "close"],
        orient="row",
    ).with_columns(
        pl.lit(1000.0).alias("volume"),
        (pl.col("close") * 1000.0).alias("amount"),
        pl.col("close").alias("raw_close"),
        pl.col("high").alias("raw_high"),
        pl.col("low").alias("raw_low"),
    ).sort(["symbol", "date"])


def _manual_rsi(closes: list[float], n: int) -> list[float]:
    out: list[float] = []
    avg_gain = 0.0
    avg_loss = 0.0
    alpha = 1.0 / n
    for i, close in enumerate(closes):
        if i == 0:
            gain = loss = 0.0
        else:
            delta = close - closes[i - 1]
            gain = delta if delta > 0 else 0.0
            loss = -delta if delta < 0 else 0.0
        avg_gain = (1 - alpha) * avg_gain + alpha * gain if i > 0 else gain
        avg_loss = (1 - alpha) * avg_loss + alpha * loss if i > 0 else loss
        out.append(100.0 - 100.0 / (1.0 + avg_gain / (avg_loss if avg_loss != 0 else 1e-12)))
    return out


def test_new_indicators_manual_values():
    bars = _bars().filter(pl.col("symbol") == "600001.SH").sort("date")
    full = compute_indicators(bars)
    closes = bars["close"].to_list()
    opens = bars["open"].to_list()
    highs = bars["high"].to_list()
    lows = bars["low"].to_list()
    n = len(closes)

    alpha200 = 2.0 / 201.0
    ema200 = closes[0]
    ema_series = [ema200]
    for c in closes[1:]:
        ema200 = alpha200 * c + (1 - alpha200) * ema200
        ema_series.append(ema200)

    rsi7 = _manual_rsi(closes, 7)
    rsi14 = _manual_rsi(closes, 14)

    raw: list[float | None] = []
    for i in range(n):
        if i < 13:
            raw.append(None)
            continue
        window = rsi14[i - 13 : i + 1]
        lo, hi = min(window), max(window)
        raw.append((rsi14[i] - lo) / (hi - lo) * 100.0 if hi > lo else None)
    k_series: list[float | None] = []
    for i in range(n):
        if i < 2 or any(v is None for v in raw[i - 2 : i + 1]):
            k_series.append(None)
        else:
            k_series.append(sum(raw[i - 2 : i + 1]) / 3.0)  # type: ignore[arg-type]
    d_series: list[float | None] = []
    for i in range(n):
        if i < 2 or any(v is None for v in k_series[i - 2 : i + 1]):
            d_series.append(None)
        else:
            d_series.append(sum(k_series[i - 2 : i + 1]) / 3.0)  # type: ignore[arg-type]

    ha_close = [(o + h + l + c) / 4.0 for o, h, l, c in zip(opens, highs, lows, closes)]
    ha_open: list[float] = []
    for i in range(n):
        if i == 0:
            ha_open.append((opens[i] + closes[i]) / 2.0)
        else:
            ha_open.append((ha_open[i - 1] + ha_close[i - 1]) / 2.0)
    ha_high = [max(highs[i], ha_open[i], ha_close[i]) for i in range(n)]
    ha_low = [min(lows[i], ha_open[i], ha_close[i]) for i in range(n)]
    body = [(ha_close[i] - ha_open[i]) / ha_close[i] for i in range(n)]
    lower = [(min(ha_open[i], ha_close[i]) - ha_low[i]) / ha_close[i] for i in range(n)]

    assert full["ema_200"].to_list()[-1] == pytest.approx(ema_series[-1], rel=1e-10)
    assert full["rsi_7"].to_list()[-1] == pytest.approx(rsi7[-1], rel=1e-10)
    assert full["stochrsi_k"].to_list()[-1] == pytest.approx(k_series[-1], rel=1e-10)
    assert full["stochrsi_d"].to_list()[-1] == pytest.approx(d_series[-1], rel=1e-10)
    assert full["ha_open"].to_list()[-1] == pytest.approx(ha_open[-1], rel=1e-10)
    assert full["ha_close"].to_list()[-1] == pytest.approx(ha_close[-1], rel=1e-10)
    assert full["ha_high"].to_list()[-1] == pytest.approx(ha_high[-1], rel=1e-10)
    assert full["ha_low"].to_list()[-1] == pytest.approx(ha_low[-1], rel=1e-10)
    assert full["ha_body_pct"].to_list()[-1] == pytest.approx(body[-1], rel=1e-10)
    assert full["ha_lower_shadow_pct"].to_list()[-1] == pytest.approx(lower[-1], rel=1e-10)
    # 临时列不得泄漏
    assert not [c for c in full.columns if c.startswith("_")]


@pytest.mark.parametrize(
    "column",
    [
        "ema_200", "rsi_7", "stochrsi_k", "stochrsi_d",
        "ha_open", "ha_high", "ha_low", "ha_close",
        "ha_body_pct", "ha_lower_shadow_pct", "ha_upper_shadow_pct",
    ],
)
def test_intraday_new_indicators_match_full(tmp_path, column):
    bars = _bars()
    history = bars.filter(pl.col("date") < TODAY)
    history_indicators = compute_indicators(history)
    latest = history["date"].max()

    repo = KlineRepository(DataStore(tmp_path))
    repo._enriched_history_cache = history_indicators
    repo._build_live_agg(latest)

    incremental = compute_enriched_today(
        repo.get_live_agg(),
        history_indicators.filter(pl.col("date") == latest),
        bars.filter(pl.col("date") == TODAY).drop("raw_close", "raw_high", "raw_low"),
        None,
    ).sort("symbol")
    full = compute_indicators(bars).filter(pl.col("date") == TODAY).sort("symbol")
    assert incremental[column].to_list() == pytest.approx(full[column].to_list(), rel=1e-9, abs=1e-12)


def test_live_agg_fallback_warmup_matches_full(tmp_path):
    """降级路径 (无 enriched 历史缓存) 也必须完整暖机 ema_200 与平均K线。"""
    from app.indicators.pipeline import ENRICHED_STORAGE_COLS

    bars = _bars()
    store = DataStore(tmp_path)
    out = bars.with_columns([
        pl.lit(None, dtype=pl.Float64).alias("turnover_rate"),
        pl.lit(0, dtype=pl.UInt32).alias("consecutive_limit_ups"),
        pl.lit(0, dtype=pl.UInt32).alias("consecutive_limit_downs"),
        pl.lit(None, dtype=pl.Datetime("ms", "Asia/Shanghai")).alias("quote_ts"),
    ]).select([c for c in ENRICHED_STORAGE_COLS if c in bars.columns or c in {
        "turnover_rate", "consecutive_limit_ups", "consecutive_limit_downs", "quote_ts",
    }])
    for part in out.filter(pl.col("date") < TODAY).partition_by("date"):
        day = part["date"][0]
        path = store.data_dir / "kline_daily_enriched" / f"date={day.isoformat()}" / "part.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        part.write_parquet(path)
    latest = bars.filter(pl.col("date") < TODAY)["date"].max()
    repo = KlineRepository(store)
    repo._enriched_history_cache = None
    df_hist, agg = repo._build_live_agg_from_parquet(latest, latest - timedelta(days=90))
    full = compute_indicators(bars).filter(pl.col("date") == latest).sort("symbol")
    assert not df_hist.is_empty() and not agg.is_empty()
    agg = agg.sort("symbol")
    for col in ("ema_200", "ha_open", "ha_close"):
        assert col in agg.columns
        assert agg[col].to_list() == pytest.approx(full[col].to_list(), rel=1e-9, abs=1e-12)
