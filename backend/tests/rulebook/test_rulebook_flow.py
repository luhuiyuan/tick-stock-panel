from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from app.rulebook.daily import get_daily, portfolio_report, run_daily
from app.rulebook.evaluator import evaluate_rule
from app.rulebook.service import RulebookService
from tests.rulebook.conftest import build_daily, write_dataset


def _metric_frame(n_days: int = 80, n_symbols: int = 5) -> pl.DataFrame:
    rows = []
    d0 = date(2025, 1, 2)
    dates = []
    d = d0
    while len(dates) < n_days:
        if d.weekday() < 5:
            dates.append(d)
        d = date.fromordinal(d.toordinal() + 1)
    for di, day in enumerate(dates):
        for si in range(n_symbols):
            # 前 2 只上涨趋势、后 3 只下跌；高分与高收益正相关
            up = si < 2
            ret5 = 0.02 if up else -0.01
            ret1 = 0.004 if up else -0.002
            rows.append({
                "symbol": f"00000{si}.SZ", "date": day, "close": 10.0 + di * 0.01 + si,
                "ma60": 9.0, "ma20": 9.5, "vol_ratio_5d": 2.0 if up else 1.0,
                "amount": 1e8, "avg_amount_5d": 1e8, "annual_vol_20d": 0.2,
                "raw_open": 10.0, "raw_close": 10.0, "raw_high": 10.1, "raw_low": 9.9,
                "limit_up_price": 11.0, "limit_down_price": 9.0, "one_word_limit_up": False,
                "limit_up_5d": 1 if up else 0, "change_pct": 0.01 if up else -0.01,
                "fwd_1": ret1, "fwd_5": ret5, "fwd_10": ret5 * 2, "fwd_20": ret5 * 4,
            })
    return pl.DataFrame(rows)


def test_evaluate_direction_and_liquidity():
    df = _metric_frame()
    cfg = {"liquidity_min_amount": 2e7, "horizons": [1, 5, 10, 20], "commission_pct": 0.00025,
           "stamp_tax_pct": 0.001, "slippage_pct": 0.002, "data_note": ""}
    soft = {"id": "s", "name": "s", "type": "soft_rule", "threshold": 1.0,
            "conditions": [{"left": "money_score", "op": ">", "right": "0.5"}]}
    # 用构造列替代：直接把 score 列作为条件字段不可行，这里用 vol_ratio_5d 命中上涨组
    soft["conditions"] = [{"left": "vol_ratio_5d", "op": ">=", "right": "1.5", "weight": 1.0}]
    m = evaluate_rule(df, soft, cfg, horizon=5)
    assert m["sample_count"] == 80 * 2
    assert m["discrimination"] == pytest.approx(0.03, abs=1e-9)
    assert m["win_rate"] == 1.0
    assert m["net_return"] is not None and m["net_return"] <= m["gross_return"]
    assert m["turnover"] == 0.0
    assert m["monotonicity"] == 1.0
    # 硬规则：放量不足剔除（保留上涨组，剔除下跌组）
    hard = {"id": "h", "name": "h", "type": "hard_rule", "hard_exclude": True,
            "conditions": [{"left": "vol_ratio_5d", "op": "<", "right": "1.5"}]}
    hm = evaluate_rule(df, hard, cfg, horizon=5)
    assert hm["discrimination"] == pytest.approx(0.03, abs=1e-9)
    # 买入信号：上涨组触发，平均 5 日 +2%
    buy = {"id": "b", "name": "b", "type": "buy_signal",
           "conditions": [{"left": "vol_ratio_5d", "op": ">=", "right": "1.5"}]}
    bm = evaluate_rule(df, buy, cfg, horizon=5)
    assert bm["primary_return"] == pytest.approx(0.02, abs=1e-9)
    assert bm["contrast"] == pytest.approx(0.03, abs=1e-9)
    # 卖出信号方向取相反数
    sell = {**buy, "id": "se", "type": "sell_signal"}
    sm = evaluate_rule(df, sell, cfg, horizon=5)
    assert sm["primary_return"] == pytest.approx(-0.02, abs=1e-9)
    assert sm["win_rate"] == 0.0


def test_pool_and_not_in_pool(market_dir):
    svc = RulebookService(market_dir)
    out = run_daily(market_dir)
    assert out["status"] == "ok"
    pool_syms = {x["symbol"] for x in out["pool"]}
    # 000001.SZ 持续下跌，被“60日线以下剔除”硬规则过滤
    assert "000001.SZ" not in pool_syms
    not_by_sym = {x["symbol"]: x for x in out["not_in_pool"]}
    assert "000001.SZ" in not_by_sym
    assert not_by_sym["000001.SZ"]["reason_category"] == "hard_rule"
    # 600000.SH 近期涨停 + 回调，应进入标的池并触发涨停回调买入信号
    assert "600000.SH" in pool_syms
    sig = next(x for x in out["signals"] if x["symbol"] == "600000.SH")
    assert sig["triggered"] is True
    assert any(f["rule_id"] == "seed_limit_up_pullback" for f in sig["fired"])
    assert sig["suggested_weight"] > 0
    assert out["not_in_pool_stats"]["count"] == len(out["not_in_pool"])
    assert out["not_in_pool_stats"]["horizons"]["5"]["pending"] >= 1
    # 落盘与读取 + 排序
    got = get_daily(svc.store, day=out["date"], sort_by="fwd_5")
    assert got is not None and got["date"] == out["date"]
    vals = [x["fwd_5"] for x in got["not_in_pool"] if x["fwd_5"] is not None]
    assert vals == sorted(vals, reverse=True)


def test_portfolio_executes_next_day_with_t1_and_fees(tmp_path):
    from app.rulebook.data import load_raw_daily
    root = tmp_path / "data"
    df = build_daily({
        "600000.SH": {"start": 8.0, "drift": 0.003, "recent_limit_up": True, "pullback_offset": 8, "amount": 2e8},
        "000001.SZ": {"start": 20.0, "drift": -0.002, "amount": 1.5e8},
    }, n=320)
    write_dataset(root, df)
    raw = load_raw_daily(root)
    days = sorted(raw["date"].unique().to_list())
    # D 日（回调日）生成挂单，D+1 日开盘成交
    run_daily(root, as_of=days[-9].isoformat())
    p1 = portfolio_report(RulebookService(root).store)
    assert p1["pending_buys"], "D 日应产生次日买入挂单"
    run_daily(root, as_of=days[-8].isoformat())
    p2 = portfolio_report(RulebookService(root).store)
    buys = [t for t in p2["trades"] if t["side"] == "buy"]
    assert buys, "次日开盘应成交买入"
    assert buys[0]["status"] == "filled"
    assert buys[0]["qty"] % 100 == 0
    assert buys[0]["fee"] > 0
    buy_sym = buys[0]["symbol"]
    pos = p2["positions"][buy_sym]
    assert pos["buy_date"] == days[-8].isoformat()
    assert len(p2["nav"]) == 2
    # 同日重跑不重复成交
    run_daily(root, as_of=days[-8].isoformat())
    p3 = portfolio_report(RulebookService(root).store)
    assert len([t for t in p3["trades"] if t["side"] == "buy"]) == len(buys)
    assert p3["metrics"]["max_drawdown"] >= 0
    assert p3["monthly"]


def test_candidate_reject_confirm_and_lifecycle(market_dir):
    svc = RulebookService(market_dir)
    # 无效定义直接拒绝
    with pytest.raises(ValueError):
        svc.submit_candidate({"id": "bad", "name": "bad", "type": "hard_rule",
                              "conditions": [{"left": "turnover_rate", "op": ">", "right": "1"}]})
    # 候选评估：上涨市场中的均线条件应达标 or 至少走完评估流程并保持候选不生效
    cand = svc.submit_candidate({
        "id": "cand_ma20_hold", "name": "20日线上方", "type": "soft_rule", "source": "面板录入",
        "conditions": [{"left": "close", "op": ">", "right": "field:ma20", "weight": 1.0}],
        "threshold": 1.0,
    })
    assert cand["status"] in ("pending_confirm", "rejected")
    assert cand["metrics"] is not None
    assert cand["metrics"]["sample_count"] > 0
    assert cand["eval_window"]["mature_offset"] == 5
    assert svc.get_rule("cand_ma20_hold") is None, "未确认候选不得进入生效规则库"
    if cand["status"] == "pending_confirm":
        confirmed = svc.confirm_candidate(cand["candidate_id"])
        assert confirmed["status"] == "active"
        rule = svc.get_rule("cand_ma20_hold")
        assert rule["status"] == "active" and rule["weight"] == 1.0
        svc.set_rule_status("cand_ma20_hold", "disabled")
        assert svc.get_rule("cand_ma20_hold")["status"] == "disabled"
        svc.set_rule_status("cand_ma20_hold", "active")
        assert svc.get_rule("cand_ma20_hold")["status"] == "active"
    else:
        assert cand["reasons"]
    # 已有 id 不允许重复提交
    with pytest.raises(ValueError):
        svc.submit_candidate({"id": "seed_above_ma60", "name": "dup", "type": "hard_rule",
                              "conditions": [{"left": "close", "op": "<", "right": "field:ma60"}], "hard_exclude": True})


def test_evolution_confirm_streak_disable_and_rollback(market_dir):
    svc = RulebookService(market_dir)
    # 追加快照版本：构造一条持续亏钱的软规则验证降权/停用
    state = svc.store.load_rules_state()
    state["rules"].append({
        "id": "bad_soft", "name": "反向软规则", "type": "soft_rule", "status": "active",
        "locked": False, "weight": 1.0, "source": "面板录入", "version": 1,
        "conditions": [{"left": "close", "op": "<", "right": "field:ma60", "weight": 1.0}],
        "threshold": 1.0,
    })
    svc.store.save_rules_state(state)
    svc._append_snapshot("test_setup", None)
    # 第一次月度评估：方向建立但不调权（需连续 2 个月同向）
    svc.run_evolution(trigger="manual")
    state1 = svc.store.load_rules_state()
    after1 = {r["id"]: r["weight"] for r in state1["rules"]}
    assert after1["bad_soft"] == 1.0
    # 第二次同数据评估：连续同向确认 → 降权或停用
    v2 = svc.run_evolution(trigger="manual")
    state2 = svc.store.load_rules_state()
    r2 = next(r for r in state2["rules"] if r["id"] == "bad_soft")
    assert r2["weight"] <= 0.8 or r2["status"] == "disabled"
    # 版本可回滚
    versions = svc.list_versions()
    original = next(v for v in versions if v["reason"] == "test_setup")
    rolled = svc.rollback_version(original["id"])
    assert rolled["reason"] == f"rollback:{original['id']}"
    state3 = svc.store.load_rules_state()
    r3 = next(r for r in state3["rules"] if r["id"] == "bad_soft")
    assert r3["weight"] == 1.0 and r3["status"] == "active"
    # 硬规则锁定不被停用
    svc.set_rule_locked("seed_above_ma60", True)
    for _ in range(3):
        svc.run_evolution(trigger="manual")
    assert svc.get_rule("seed_above_ma60")["status"] == "active"
    svc.set_rule_locked("seed_above_ma60", False)
    # 样本不足不调权
    assert all("action" in row for row in v2["rows"])


def test_settings_and_source_filters(market_dir):
    svc = RulebookService(market_dir)
    s = svc.update_settings({"top_n": 20, "unknown_key": 123})
    assert s["top_n"] == 20
    assert "unknown_key" not in s
    c = svc.submit_candidate({
        "id": "cand_mcp", "name": "MCP 候选", "type": "soft_rule", "source": "MCP",
        "conditions": [{"left": "vol_ratio_5d", "op": ">=", "right": "1.5", "weight": 1.0}],
        "threshold": 1.0,
    })
    mcp = svc.list_candidates(source="MCP")
    assert len(mcp) == 1 and mcp[0]["candidate_id"] == c["candidate_id"]
    assert all(x["rule"]["source"] != "短视频" for x in svc.list_candidates())
