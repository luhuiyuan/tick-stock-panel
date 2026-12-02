"""wave_research 波段预计算与过滤规则统计的口径测试。"""

import polars as pl
import pytest

from app.services.wave_research import stock_waves, summarize_waves


def _bars(closes: list[float]) -> pl.DataFrame:
    """构造一只股票的日线：date 为逐日顺延的真实日期。"""
    from datetime import date as _date, timedelta as _timedelta

    n = len(closes)
    closes = [float(c) for c in closes]
    return pl.DataFrame({
        "date": [(_date(2026, 1, 1) + _timedelta(days=i)).isoformat() for i in range(n)],
        "open": closes,
        "high": [c * 1.01 for c in closes],
        "low": [c * 0.99 for c in closes],
        "close": closes,
        "volume": [1000.0] * n,
    })


def test_stock_waves_segments_and_consec_counts():
    # 三轮"涨8天跌8天"锯齿 → 摆动高低点均能被对称窗口确认, 产出 UP/DOWN 交替波段。
    closes: list[float] = []
    price = 100.0
    for _cycle in range(3):
        closes += [price := price + 2.0 for _ in range(8)]
        closes += [price := price - 2.0 for _ in range(8)]
    waves = stock_waves(_bars(closes))
    states = [w["state"] for w in waves]
    assert "DOWN" in states and "UP" in states
    ups = [w for w in waves if w["state"] == "UP"]
    assert len(waves) >= 3
    # 每个 UP 段净涨约 16/100 量级
    assert all(w["net_return"] > 0.1 for w in ups)
    # ma60 warmup 不足(48 天 < 60) → 启动日一律视为未站稳
    assert all(w["consec_above_ma60"] == 0 for w in waves)


def test_consec_counts_track_hold_days():
    """启动日连续站稳计数：强上涨后浅回调不破60日线再启动 → consec 延续并 ≥3。"""
    closes: list[float] = []
    price = 100.0
    for _cycle in range(8):  # 64 天横盘锯齿(均线 warmup 完成)
        closes += [price := price + 1.0 for _ in range(4)]
        closes += [price := price - 1.0 for _ in range(4)]
    closes += [price := price + 2.0 for _ in range(24)]  # 强上涨 → 远离60日线
    closes += [price := price - 1.0 for _ in range(3)]   # 浅回调, 不破60日线
    closes += [price := price + 2.0 for _ in range(8)]   # 再启动
    closes += [price := price - 1.0 for _ in range(3)]   # 再次浅回调(不破线)
    closes += [price := price + 2.0 for _ in range(8)]   # 第三段上涨
    closes += [price := price - 1.0 for _ in range(3)]   # 尾部回调(供确认)
    waves = stock_waves(_bars(closes))
    ups = [w for w in waves if w["state"] == "UP"]
    assert ups, "应产出 UP 波段"
    counts = [w["consec_above_ma60"] for w in ups]
    # 后段 UP 的启动日(浅回调低点)已连续多日站上60日线
    assert counts[-1] >= 3


def test_summarize_waves_denominator_and_buckets():
    segments = pl.DataFrame([
        # 涨波段: 2 个站稳( consec>=3 ), 2 个未站稳
        {"symbol": "A", "state": "UP", "start_date": _d(1), "end_date": _d(5),
         "start_price": 10.0, "end_price": 12.0, "net_return": 0.20, "days": 5,
         "confirmed_date": _d(8), "consec_above_ma60": 3, "consec_above_ma20": 3,
         "consec_trend_up": 0},
        {"symbol": "A", "state": "UP", "start_date": _d(10), "end_date": _d(14),
         "start_price": 12.0, "end_price": 11.0, "net_return": 0.02, "days": 5,
         "confirmed_date": _d(17), "consec_above_ma60": 0, "consec_above_ma20": 0,
         "consec_trend_up": 0},
        {"symbol": "B", "state": "UP", "start_date": _d(2), "end_date": _d(6),
         "start_price": 10.0, "end_price": 14.0, "net_return": 0.40, "days": 5,
         "confirmed_date": _d(9), "consec_above_ma60": 5, "consec_above_ma20": 5,
         "consec_trend_up": 5},
        {"symbol": "B", "state": "UP", "start_date": _d(12), "end_date": _d(16),
         "start_price": 14.0, "end_price": 20.0, "net_return": 0.43, "days": 5,
         "confirmed_date": _d(19), "consec_above_ma60": 0, "consec_above_ma20": 0,
         "consec_trend_up": 0},
        # 跌波段: 1 个被放走
        {"symbol": "C", "state": "DOWN", "start_date": _d(3), "end_date": _d(9),
         "start_price": 20.0, "end_price": 16.0, "net_return": -0.20, "days": 7,
         "confirmed_date": _d(12), "consec_above_ma60": 0, "consec_above_ma20": 0,
         "consec_trend_up": 0},
    ], schema_overrides={
        "start_date": pl.Date, "end_date": pl.Date, "confirmed_date": pl.Date,
        "start_price": pl.Float64, "end_price": pl.Float64, "net_return": pl.Float64,
    })
    result = summarize_waves(
        segments, date_from=_d(1), date_to=_d(20), n_days=3
    )
    rows = {(r["rule_id"], r["state"]): r for r in result["rows"]}
    # 分母
    up = rows[("flt_ma60_hold", "UP")]
    assert up["total"] == 4
    assert up["kept_count"] == 2 and up["released_count"] == 2
    # 放走的两个涨波段 0.02(2%) / 0.43(43%) → 均值与分档
    assert up["released_mean_return"] == pytest.approx(0.225)
    buckets = up["released_buckets"]
    assert buckets.get("<5%") == 1 and buckets.get("≥30%") == 1
    # 跌波段分母与放走
    down = rows[("flt_ma60_hold", "DOWN")]
    assert down["total"] == 1
    assert down["released_count"] == 1
    assert down["released_worst_return"] == pytest.approx(-0.20)


def _d(day: int):
    from datetime import date as _date

    return _date(2026, 1, day)
