from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from app.rulebook.evaluator import FilterWindowAccumulator, judge_filter_candidate
from app.rulebook.service import RulebookService
from tests.rulebook.helpers import atom_signal, relax_settings, save_signal


def _metric_frame() -> pl.DataFrame:
    jan = [date(2026, 1, 26 + i) for i in range(4)]
    feb = [date(2026, 2, 2 + i) for i in range(4)]
    rows = []
    for d in jan:
        rows += [
            {"symbol": "A", "date": d, "hit": True, "active_hit": True, "fwd_1": -0.01, "fwd_5": -0.05, "fwd_10": -0.08, "fwd_20": -0.10},
            {"symbol": "C", "date": d, "hit": True, "active_hit": False, "fwd_1": -0.01, "fwd_5": -0.04, "fwd_10": -0.06, "fwd_20": -0.08},
            {"symbol": "B", "date": d, "hit": False, "active_hit": True, "fwd_1": 0.02, "fwd_5": 0.10, "fwd_10": 0.12, "fwd_20": 0.15},
            {"symbol": "D", "date": d, "hit": False, "active_hit": False, "fwd_1": 0.01, "fwd_5": 0.03, "fwd_10": 0.04, "fwd_20": 0.05},
        ]
    for d in feb:
        rows += [
            {"symbol": "A", "date": d, "hit": True, "active_hit": True, "fwd_1": 0.01, "fwd_5": 0.05, "fwd_10": 0.06, "fwd_20": 0.08},
            {"symbol": "C", "date": d, "hit": True, "active_hit": False, "fwd_1": 0.01, "fwd_5": 0.04, "fwd_10": 0.05, "fwd_20": 0.06},
            {"symbol": "B", "date": d, "hit": False, "active_hit": True, "fwd_1": 0.00, "fwd_5": 0.01, "fwd_10": 0.02, "fwd_20": 0.03},
            {"symbol": "D", "date": d, "hit": False, "active_hit": False, "fwd_1": 0.00, "fwd_5": 0.00, "fwd_10": 0.01, "fwd_20": 0.01},
        ]
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date))


def _cfg(**over):
    cfg = {
        "horizons": [1, 5, 10, 20], "main_horizon": 5,
        "min_eval_samples": 10, "min_discrimination": 0.0001,
        "max_negative_month_ratio": 0.6, "max_removal_ratio": 0.8,
        "min_pool_size": 1, "min_pool_ratio": 0.0,
        "redundancy_threshold": 0.8, "false_kill_top_pct": 0.10,
        "strong_gain_threshold": 0.10, "data_note": "测试口径",
    }
    cfg.update(over)
    return cfg


def test_filter_accumulator_metrics_removed_vs_kept_and_pool():
    df = _metric_frame()
    acc = FilterWindowAccumulator(
        pl.col("hit"), {"active": pl.col("active_hit")}, _cfg(),
        start=df["date"].min(), end=df["date"].max(), horizons=[1, 5, 10, 20], main_horizon=5,
    )
    acc.add(df)
    report = acc.finalize(window_label="dev", data_note="测试口径")

    h5 = report["horizons"]["5"]
    assert h5["removed_samples"] == 16 and h5["kept_samples"] == 16
    assert h5["removed_mean"] == pytest.approx(0.0, abs=1e-9)   # 1 月 -0.045 与 2 月 +0.045 抵消
    assert h5["kept_mean"] == pytest.approx(0.035, abs=1e-9)
    assert h5["discrimination"] == pytest.approx(0.035, abs=1e-9)

    # 多窗口均给出剔除/保留对照
    assert report["horizons"]["1"]["discrimination"] > 0
    assert report["horizons"]["10"]["discrimination"] > 0
    assert report["horizons"]["20"]["discrimination"] > 0

    # 剔除比例、月度稳定性
    assert report["removal"]["avg_removal_ratio"] == pytest.approx(0.5)
    assert report["removal"]["max_removal_ratio"] == pytest.approx(0.5)
    monthly = report["monthly"]
    assert monthly["month_count"] == 2 and monthly["negative_months"] == 1
    assert monthly["negative_month_ratio"] == pytest.approx(0.5)

    # 误杀成本：剔除组内前 10% 样本均值为正（1 月大跌与 2 月大涨的右尾）
    fk = report["false_kill"]
    assert fk["removed_samples"] == 16
    assert fk["top_decile_mean_return"] is not None and fk["top_decile_mean_return"] > 0
    assert fk["strong_gain_count"] == 0  # 剔除组最高 +5%，未达到 +10% 显著大涨阈值

    # 叠加池子：active 保留 C/D；再叠加候选后只剩 D
    pool = report["pool"]
    assert pool["active_avg_pool_size"] == pytest.approx(2.0)
    assert pool["combined_avg_pool_size"] == pytest.approx(1.0)
    assert pool["combined_avg_pool_ratio"] == pytest.approx(0.25)
    assert pool["combined_avg_removal_ratio"] == pytest.approx(0.75)
    assert pool["pool_delta"] == pytest.approx(1.0)

    # 重叠与边际：候选(A,C) 与 active(A,B) 重叠 1/2；active 保留组内 C vs D 区分度 0.015
    red = report["redundancy"]
    assert red["overlap_by_rule"]["active"] == pytest.approx(0.5)
    assert red["max_overlap"] == pytest.approx(0.5)
    assert red["max_overlap_rule"] == "active"
    assert red["marginal_discrimination"] == pytest.approx(0.015, abs=1e-9)
    assert red["marginal_removed_ratio"] == pytest.approx(0.5)


def test_judge_thresholds_holdout_removal_pool_and_redundancy():
    df = _metric_frame()
    acc = FilterWindowAccumulator(
        pl.col("hit"), {"active": pl.col("active_hit")}, _cfg(),
        start=df["date"].min(), end=df["date"].max(), horizons=[1, 5, 10, 20], main_horizon=5,
    )
    acc.add(df)
    dev = acc.finalize(window_label="dev")
    passed, reasons, checks = judge_filter_candidate(dev, dev, _cfg())
    assert passed is True, reasons
    assert checks["warnings"]  # 剔除组前 10% 平均收益为正，给出误杀风险提示

    bad_hold = {**dev, "main": {**dev["main"], "discrimination": -0.001}}
    passed, reasons, _ = judge_filter_candidate(dev, bad_hold, _cfg())
    assert not passed and any("留出窗口" in r for r in reasons)

    passed, reasons, _ = judge_filter_candidate(dev, dev, _cfg(max_removal_ratio=0.4))
    assert not passed and any("剔除比例超限" in r for r in reasons)

    passed, reasons, _ = judge_filter_candidate(dev, dev, _cfg(min_pool_size=5))
    assert not passed and any("池子规模过窄" in r for r in reasons)

    passed, reasons, _ = judge_filter_candidate(dev, dev, _cfg(max_negative_month_ratio=0.4))
    assert not passed and any("按月稳定性" in r for r in reasons)

    passed, reasons, _ = judge_filter_candidate(dev, dev, _cfg(min_eval_samples=100))
    assert not passed and any("样本不足" in r for r in reasons)

    # 与启用规则完全相同：命中重叠 100%，边际区分度无改善（无新增剔除样本）→ 冗余
    same = FilterWindowAccumulator(
        pl.col("hit"), {"active": pl.col("hit")}, _cfg(),
        start=df["date"].min(), end=df["date"].max(), horizons=[1, 5], main_horizon=5,
    )
    same.add(df)
    dev_same = same.finalize(window_label="dev")
    assert dev_same["redundancy"]["max_overlap"] == pytest.approx(1.0)
    passed, reasons, _ = judge_filter_candidate(dev_same, dev_same, _cfg())
    assert not passed and any("冗余" in r for r in reasons)


def test_service_evaluate_persists_report_and_history(market_dir):
    relax_settings(market_dir)
    save_signal(market_dir, atom_signal(
        "below_ma60", "跌破60日线",
        [{"left": "close", "op": "<", "right": "field:ma60"}],
    ))
    svc = RulebookService(market_dir)
    rule = svc.register_rule("below_ma60")
    evaluated = svc.evaluate_rule(rule["rule_id"])
    assert evaluated["evaluation_status"] == "done"
    assert evaluated["status"] in ("candidate", "rejected")
    val = evaluated["validation"]
    assert val["signal_version"] == rule["signal_version"]
    assert val["evaluated_at"] and val["reasons"] is not None
    assert "dev" in val and "holdout" in val
    assert val["dev"]["data_limits"]["no_historical_st_or_delist"] is True
    assert val["dev"]["data_note"]
    assert val["data_version"]["digest"]
    assert val["dev"]["horizons"].keys() == {"1", "5", "10", "20"}
    assert "false_kill" in val["dev"] and "monthly" in val["dev"] and "pool" in val["dev"] and "redundancy" in val["dev"]
    # 评估历史落盘，可重复评估对比
    svc.evaluate_rule(rule["rule_id"])
    history = svc.evaluations_for(rule["rule_id"])
    assert len(history) == 2
    assert history[0]["evaluation_id"] != history[1]["evaluation_id"]
    assert len(history[0]["reasons"]) == len(history[0]["reasons"])  # 结论与原因均保留


def test_service_evaluate_requires_snapshot_and_data(market_dir, tmp_path):
    svc = RulebookService(tmp_path / "empty_data")
    save_signal(tmp_path / "empty_data", atom_signal("s", "s", [{"left": "close", "op": "<", "right": "10"}]))
    rule = svc.register_rule("s")
    with pytest.raises(ValueError, match="本地日线数据不足"):
        svc.evaluate_rule(rule["rule_id"])