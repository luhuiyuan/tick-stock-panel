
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
