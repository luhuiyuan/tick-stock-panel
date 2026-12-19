from __future__ import annotations

import json

import polars as pl
import pytest

from app.rulebook.daily import get_daily, pool_trend, run_daily
from app.rulebook.dsl import snapshot_hit_expr
from app.rulebook.service import RulebookService
from app.rulebook.store import RulebookStore
from tests.rulebook.helpers import atom_signal, composite_signal, make_active_rule, save_signal


def test_empty_initialization_no_seed_rules(market_dir):
    svc = RulebookService(market_dir)
    assert svc.list_rules() == []
    state = json.loads((market_dir / "user_data" / "rulebook" / "filter_rules.json").read_text(encoding="utf-8"))
    assert state["initialized"] is True and state["rules"] == []
    counts = svc.overview()["rule_counts"]
    assert counts["total"] == 0 and counts["active"] == 0 and counts["legacy"] == 0
    settings = svc.get_settings()
    assert "seed_rules" not in settings and "top_n" not in settings and "feishu_push_enabled" not in settings


def test_register_from_signal_library_and_snapshot_isolation(market_dir):
    sig = atom_signal("below_ma20", "跌破20日线", [{"left": "close", "op": "<", "right": "field:ma20"}])
    save_signal(market_dir, sig)
    svc = RulebookService(market_dir)
    rule = svc.register_rule("below_ma20")
    assert rule["status"] == "candidate" and rule["evaluation_status"] == "pending"
    assert rule["signal_id"] == "below_ma20" and rule["signal_snapshot"]["signal"]["conditions"] == sig["conditions"]
    assert len(rule["signal_version"]) == 16
    with pytest.raises(ValueError, match="已注册"):
        svc.register_rule("below_ma20")

    # 修改信号库定义：已注册规则仍按旧快照判定，列表提示信号有更新
    changed = atom_signal("below_ma20", "已修改", [{"left": "close", "op": ">", "right": "field:ma20"}])
    save_signal(market_dir, changed)
    listed = svc.list_rules()
    assert listed[0]["snapshot_outdated"] is True
    frame = pl.DataFrame({"symbol": ["A"], "close": [8.0], "ma20": [10.0]})
    assert frame.select(snapshot_hit_expr(listed[0]["signal_snapshot"]).alias("hit"))["hit"].to_list() == [True]  # 旧口径 close < ma20

    # 采用新版需重新注册并重新评估
    rule2 = svc.register_rule("below_ma20")
    assert rule2["rule_id"] != rule["rule_id"]
    assert rule2["signal_version"] != rule["signal_version"]
    assert frame.select(snapshot_hit_expr(rule2["signal_snapshot"]).alias("hit"))["hit"].to_list() == [False]


def test_register_rejects_invalid_signal_definitions(market_dir):
    save_signal(market_dir, atom_signal("intraday_sig", "盘中", [{"left": "close", "op": "<", "right": "10"}], timeframe="intraday"))
    save_signal(market_dir, atom_signal("bad_field", "坏字段", [{"left": "turnover_rate", "op": ">", "right": "1"}]))
    save_signal(market_dir, atom_signal("archived_sig", "归档", [{"left": "close", "op": ">", "right": "1"}], archived=True))
    save_signal(market_dir, atom_signal("a1", "原子1", [{"left": "close", "op": "<", "right": "10"}]))
    save_signal(market_dir, atom_signal("a2", "原子2", [{"left": "close", "op": ">", "right": "5"}]))
    save_signal(market_dir, composite_signal("comp_missing", "坏复合", {"op": "and", "args": [{"ref": "a1"}, {"ref": "no_such_atom"}]}))
    svc = RulebookService(market_dir)
    with pytest.raises(ValueError, match="日线"):
        svc.register_rule("intraday_sig")
    with pytest.raises(ValueError, match="不受支持"):
        svc.register_rule("bad_field")
    with pytest.raises(ValueError, match="归档"):
        svc.register_rule("archived_sig")
    with pytest.raises(ValueError, match="不存在"):
        svc.register_rule("comp_missing")

    # 复合信号整体快照（含引用的原子），可表达组合而不拆解
    save_signal(market_dir, composite_signal("comp_ok", "组合", {"op": "and", "args": [{"ref": "a1"}, {"ref": "a2"}]}))
    rule = svc.register_rule("comp_ok")
    assert set(rule["signal_snapshot"]["referenced_signals"]) == {"a1", "a2"}
    frame = pl.DataFrame({"symbol": ["X"], "close": [7.0], "raw_close": [7.0]})
    assert frame.select(snapshot_hit_expr(rule["signal_snapshot"]).alias("hit"))["hit"].to_list() == [True]


def test_lifecycle_manual_confirm_disable_restore_remove(market_dir):
    save_signal(market_dir, atom_signal("s1", "信号1", [{"left": "close", "op": "<", "right": "field:ma20"}]))
    svc = RulebookService(market_dir)
    rule = svc.register_rule("s1")
    rid = rule["rule_id"]
    with pytest.raises(ValueError, match="评估尚未通过"):
        svc.confirm_candidate(rid)
    with pytest.raises(ValueError, match="候选规则"):
        svc.enable_rule(rid)
    # 模拟评估通过结论
    with svc.store.lock:
        state = svc.store.load_state()
        rec = next(r for r in state["rules"] if r["rule_id"] == rid)
        rec["validation"] = {"passed": True, "signal_version": rec["signal_version"], "reasons": []}
        rec["evaluation_status"] = "done"
        svc.store.save_state(state)
    active = svc.confirm_candidate(rid, confirmed_by="测试")
    assert active["status"] == "active" and active["confirmed_by"] == "测试"
    disabled = svc.disable_rule(rid)
    assert disabled["status"] == "disabled"
    restored = svc.enable_rule(rid)
    assert restored["status"] == "active"
    with pytest.raises(ValueError, match="先停用"):
        svc.remove_rule(rid)
    svc.disable_rule(rid)
    svc.remove_rule(rid)
    assert svc.list_rules() == []
    assert svc.get_rule(rid) is not None  # 记录与评估历史保留


def test_daily_pool_union_reasons_and_no_overwrite(market_dir):
    from app.rulebook.data import load_raw_daily
    raw = load_raw_daily(market_dir)
    last_day = raw["date"].max()
    last = raw.filter(pl.col("date") == last_day).sort("raw_close" if "raw_close" in raw.columns else "close")
    closes = sorted(last["close"].to_list())
    symbols = last.sort("close")["symbol"].to_list()
    p1, p2, _p3 = closes
    # 规则 A 命中最低两只，规则 B 命中最低一只 -> 最低那只同时命中两条
    sig_a = atom_signal("low_two", "低价两只", [{"left": "close", "op": "<=", "right": str(p2 + 0.001)}])
    sig_b = atom_signal("low_one", "最低一只", [{"left": "close", "op": "<=", "right": str(p1 + 0.001)}])
    save_signal(market_dir, sig_a)
    save_signal(market_dir, sig_b)
    make_active_rule(market_dir, sig_a)
    make_active_rule(market_dir, sig_b)

    result = run_daily(market_dir)
    assert result["status"] == "ok"
    assert result["universe_count"] == 3 and result["rejected_count"] == 2 and result["pool_count"] == 1
    assert symbols[2] in {x["symbol"] for x in result["pool"]}
    rejected = {r["symbol"]: r for r in result["rejected"]}
    assert symbols[0] in rejected and len(rejected[symbols[0]]["reasons"]) == 2
    assert len(rejected[symbols[1]]["reasons"]) == 1
    assert all(r["fwd_5_mature"] is False for r in result["rejected"])
    stacked = result["stacked"]
    assert len(stacked) == 2
    assert stacked[-1]["pool_size"] == 1 and stacked[-1]["cumulative_removed"] == 2
    assert stacked[1]["overlap_with_previous"] == 1

    store = RulebookStore(market_dir)
    queried = get_daily(store, symbol=symbols[0])
    assert queried["symbol_query"]["in_pool"] is False
    assert len(queried["symbol_query"]["reasons"]) == 2
    assert get_daily(store, symbol=symbols[2])["symbol_query"]["in_pool"] is True
    assert pool_trend(store)["points"][-1]["pool_count"] == 1

    # 非交易日不覆盖
    generated_at = result["generated_at"]
    non_trading = run_daily(market_dir, as_of="2026-12-13")
    assert non_trading["status"] == "non_trading_day"
    assert store.load_daily(result["date"])["generated_at"] == generated_at

    # 非交易日/数据未更新时 rebuild 不覆盖既有结果
    unchanged = run_daily(market_dir, rebuild=True)
    assert unchanged["status"] == "unchanged"
    assert store.load_daily(result["date"])["generated_at"] == generated_at
    # 不带 rebuild 再次运行同样保留原结果
    again = run_daily(market_dir)
    assert again["status"] == "unchanged"
    assert store.load_daily(result["date"])["generated_at"] == generated_at


def test_legacy_migration_is_idempotent_and_readonly(market_dir):
    root = market_dir / "user_data" / "rulebook"
    root.mkdir(parents=True, exist_ok=True)
    (root / "rules.json").write_text(json.dumps({
        "initialized": True,
        "rules": [
            {"id": "seed_above_ma60", "name": "股价在60日线以下剔除", "type": "hard_rule",
             "status": "active", "conditions": [{"left": "close", "op": "<", "right": "field:ma60"}]},
            {"id": "seed_limit_up_pullback", "name": "涨停回调买入", "type": "buy_signal", "status": "active",
             "conditions": [{"left": "limit_up_5d", "op": ">=", "right": "1"}]},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    (root / "candidates.json").write_text(json.dumps({"candidates": [
        {"candidate_id": "cand_1", "rule": {"id": "seed_above_ma60", "type": "hard_rule"},
         "status": "pending_confirm", "passed": True, "reasons": [], "evaluated_at": "2026-01-01T00:00:00",
         "metrics": {"discrimination": 0.01}},
    ]}, ensure_ascii=False), encoding="utf-8")
    (root / "weight_versions.json").write_text(json.dumps({"versions": [{"id": "v_old"}]}), encoding="utf-8")
    (root / "daily").mkdir(parents=True, exist_ok=True)
    (root / "daily" / "2026-12-18.json").write_text(json.dumps({
        "status": "ok", "date": "2026-12-18", "thresholds": {"pool_threshold": 0.5}, "pool": [],
    }), encoding="utf-8")

    svc = RulebookService(market_dir)
    assert (root / "daily" / "legacy" / "2026-12-18.json").exists()
    assert not (root / "daily" / "2026-12-18.json").exists()
    assert svc.store.load_daily("2026-12-18") is None
    assert svc.store.list_daily_days() == []
    assert svc.list_rules() == []  # 遗留规则默认不参与当前过滤规则列表
    legacy = svc.list_rules(include_legacy=True)
    assert len(legacy) == 2
    assert all(r["legacy"] and r["status"] == "disabled" for r in legacy)
    seed = next(r for r in legacy if r["legacy_definition"]["id"] == "seed_above_ma60")
    assert seed["validation"]["passed"] is True and seed["validation"]["legacy_metrics"]["discrimination"] == 0.01
    assert (root / "weight_versions.json").exists()
    summary = svc.migrate_legacy()
    assert summary["migrated"] == 0 and summary["skipped"] == 2
    with pytest.raises(ValueError, match="历史遗留"):
        svc.evaluate_rule(seed["rule_id"])
    with pytest.raises(ValueError, match="历史遗留"):
        svc.enable_rule(seed["rule_id"])
    assert svc.overview()["rule_counts"]["legacy"] == 2
    assert svc.overview()["rule_counts"]["active"] == 0