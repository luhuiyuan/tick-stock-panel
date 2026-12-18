
import polars as pl
import pytest

from app.rulebook.data import add_forward_returns, build_features, load_raw_daily
from app.rulebook.dsl import (
    future_leak_check,
    hard_rule_pass_expr,
    rule_hit_expr,
    rule_score_expr,
    validate_candidate_definition,
    variant_hash,
)


def test_validate_rejects_unsupported_and_future_fields():
    base = {"id": "r1", "name": "测试", "type": "hard_rule",
            "conditions": [{"left": "close", "op": "<", "right": "field:ma60"}], "hard_exclude": True}
    out = validate_candidate_definition(base)
    assert out["hard_exclude"] is True
    assert future_leak_check(out) == []
    with pytest.raises(ValueError, match="不受支持"):
        validate_candidate_definition({**base, "conditions": [{"left": "turnover_rate", "op": ">", "right": "3"}]})
    with pytest.raises(ValueError, match="0~60"):
        validate_candidate_definition({**base, "conditions": [{"left": "close", "op": "<", "right": "field:ma60", "leftDays": -1}]})
    with pytest.raises(ValueError, match="白名单"):
        validate_candidate_definition({**base, "conditions": [{"left": "not_a_field", "op": ">", "right": "1"}]})
    with pytest.raises(ValueError, match="权重"):
        validate_candidate_definition({**base, "weight": 5.0})
    with pytest.raises(ValueError, match="运算符"):
        validate_candidate_definition({**base, "conditions": [{"left": "close", "op": "contains", "right": "1"}]})
    # 负偏移绕过校验时 future_leak_check 仍会拦截
    bad = {**out, "conditions": [{"left": "close", "op": "<", "right": "field:ma60", "leftDays": -1}]}
    assert future_leak_check(bad)


def test_soft_rule_weighted_score_and_hard_rule_eval():
    df = pl.DataFrame({
        "symbol": ["A", "B", "C"],
        "close": [10.0, 8.0, 12.0],
        "ma60": [9.0, 9.0, 11.0],
        "vol_ratio_5d": [2.0, 3.0, 1.0],
    })
    soft = validate_candidate_definition({
        "id": "s1", "name": "加权", "type": "soft_rule", "threshold": 1.5,
        "conditions": [
            {"left": "close", "op": ">", "right": "field:ma60", "weight": 1.0},
            {"left": "vol_ratio_5d", "op": ">=", "right": "1.5", "weight": 1.0},
        ],
    })
    scores = df.select(rule_score_expr(soft).alias("s"), rule_hit_expr(soft).alias("h"))
    assert scores["s"].to_list() == [2.0, 1.0, 1.0]
    assert scores["h"].to_list() == [True, False, False]
    hard = validate_candidate_definition({
        "id": "h1", "name": "60日线以下剔除", "type": "hard_rule", "hard_exclude": True,
        "conditions": [{"left": "close", "op": "<", "right": "field:ma60"}],
    })
    assert df.select(hard_rule_pass_expr(hard).alias("p"))["p"].to_list() == [True, False, True]
    assert variant_hash(soft) == variant_hash({**soft, "id": "s2", "name": "改名"})


def test_features_adjustment_and_forward_returns(market_dir):
    raw = load_raw_daily(market_dir)
    assert raw.height == 320 * 3
    feats = build_features(raw, {"ma60", "limit_up_5d", "vol_ratio_5d", "annual_vol_20d"})
    feats = add_forward_returns(feats, [1, 5])
    last = feats.filter(pl.col("symbol") == "600000.SH").sort("date").tail(1)
    # 最近一次涨停在倒数第 4 日，最后一日仍在 5 日窗口内
    assert last["limit_up_5d"].item() == 1
    assert last["ma60"].item() is not None
    # 最后一日缺少 T+1 开盘 → 前向收益为空（未成熟）
    assert last["fwd_5"].item() is None
    earlier = feats.filter(pl.col("symbol") == "600000.SH").sort("date").slice(-10, 1)
    assert earlier["fwd_5"].item() is not None


def test_price_thresholds_use_raw_price_but_field_comparisons_use_adjusted():
    from app.rulebook.dsl import compile_condition

    df = pl.DataFrame({
        "symbol": ["A", "B", "C"],
        "close": [6.0, 4.0, 10.0],
        "open": [6.0, 4.0, 10.0],
        "high": [6.0, 4.0, 10.0],
        "low": [6.0, 4.0, 10.0],
        "raw_close": [12.0, 8.0, 20.0],
        "raw_open": [11.0, 8.0, 21.0],
        "raw_high": [12.0, 7.0, 20.0],
        "raw_low": [11.0, 8.0, 19.0],
        "ma60": [8.0, 8.0, 8.0],
    })

    def hit(left: str, op: str, right: str, **kw) -> list[bool]:
        expr = compile_condition({"left": left, "op": op, "right": right, **kw})
        return df.select(expr.fill_null(False).alias("h"))["h"].to_list()

    # 与固定数字比较按不复权原始价
    assert hit("close", ">", "10") == [True, False, True]
    assert hit("open", ">", "10") == [True, False, True]
    assert hit("high", "<", "10") == [False, True, False]
    assert hit("low", ">", "10") == [True, False, True]
    assert hit("raw_close", ">", "10") == [True, False, True]
    # 字段之间比较仍走复权价（close<ma60 与 raw_close<ma60 结论不同）
    assert hit("close", "<", "field:ma60") == [True, True, False]

    # 回看偏移与 prev_close 按同一标的的时间序列取原始价
    time_df = pl.DataFrame({
        "symbol": ["A", "A", "A"],
        "close": [6.0, 4.0, 10.0],
        "raw_close": [12.0, 8.0, 20.0],
    })

    def time_hit(left: str, op: str, right: str, **kw) -> list[bool]:
        expr = compile_condition({"left": left, "op": op, "right": right, **kw})
        return time_df.select(expr.fill_null(False).alias("h"))["h"].to_list()

    assert time_hit("close", ">", "10", leftDays=1) == [False, True, False]
    assert time_hit("prev_close", ">", "10") == [False, True, False]

    # 均线/区间极值对固定阈值同样使用原始价
    seq = pl.DataFrame({
        "symbol": ["A"] * 6,
        "close": [6.0] * 6,
        "raw_close": [8.0, 8.0, 8.0, 12.0, 12.0, 12.0],
        "raw_high": [12.0, 8.0, 20.0, 12.0, 8.0, 12.0],
        "raw_low": [11.0, 8.0, 19.0, 11.0, 8.0, 12.0],
        "ma5": [6.0] * 6,
        "high_60d": [6.0] * 6,
        "low_60d": [10.0] * 6,
    })
    ma5_expr = compile_condition({"left": "ma5", "op": ">", "right": "10"})
    assert seq.select(ma5_expr.alias("h"))["h"].to_list() == [False, False, False, False, False, True]
    h60_expr = compile_condition({"left": "high_60d", "op": ">", "right": "10"})
    assert seq.select(h60_expr.alias("h"))["h"].to_list() == [True, True, True, True, True, True]
    l60_expr = compile_condition({"left": "low_60d", "op": "<", "right": "10"})
    assert seq.select(l60_expr.alias("h"))["h"].to_list() == [False, True, True, True, True, True]
    # 均线字段之间比较仍使用复权列
    ma_expr = compile_condition({"left": "ma5", "op": ">", "right": "field:high_60d"})
    assert seq.select(ma_expr.alias("h"))["h"].to_list() == [False] * 6


def test_compact_features_keep_raw_ohlc_and_rule_uses_raw_price(tmp_path):
    from datetime import date

    from app.rulebook.data import build_features
    from app.rulebook.service import slim_eval_panel

    raw = pl.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ"],
        "date": [date(2026, 1, 5), date(2026, 1, 6)],
        "open": [20.0, 20.0], "high": [20.5, 20.5], "low": [19.5, 19.5],
        "close": [20.0, 20.0], "volume": [1e5, 1e5], "amount": [1e8, 1e8],
    })
    adj = pl.DataFrame({
        "symbol": ["000001.SZ"], "trade_date": [date(2026, 1, 6)], "ex_factor": [0.5],
    })
    feats = build_features(raw, needed_fields={"close", "open", "high", "low"}, adj=adj, compact=True)
    assert {"raw_open", "raw_high", "raw_low", "raw_close"} <= set(feats.columns)
    # 首日复权 close=40，与复权价比较会错误命中 >30；原始价口径应两日均不命中
    assert feats["close"].to_list()[0] != feats["raw_close"].to_list()[0]
    rule = {"type": "hard_rule", "conditions": [{"left": "close", "op": ">", "right": "30"}]}
    hits = feats.select(rule_hit_expr(rule).alias("h"))["h"].to_list()
    assert hits == [False, False]
    rule["conditions"][0]["right"] = "15"
    hits = feats.select(rule_hit_expr(rule).alias("h"))["h"].to_list()
    assert hits == [True, True]
    # 评估面板瘦身后仍保留原始价列，保证编译后的条件可求值
    slim = slim_eval_panel(feats, [rule], [1])
    assert {"raw_open", "raw_high", "raw_low", "raw_close"} <= set(slim.columns)
