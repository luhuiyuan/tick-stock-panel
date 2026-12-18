from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl

from app.rulebook.data import load_raw_daily
from app.rulebook.intraday import evaluate_live_buy_signals
from app.rulebook.store import RulebookStore
from app.strategy import monitor_rules
from app.strategy.monitor import MonitorRuleEngine


def _prepare(tmp_path: Path, market_dir: Path) -> tuple[Path, str]:
    data_dir = market_dir
    store = RulebookStore(data_dir)
    store.ensure_initialized()
    store.save_daily("2026-12-18", {
        "date": "2026-12-18",
        "pool": [{"symbol": "600000.SH", "name": "浦发银行", "score": 1.0}],
        "not_in_pool": [],
    })
    return data_dir, "2026-12-18"


def _live_row(market_dir: Path, today: date = date(2026, 12, 18)) -> pl.DataFrame:
    raw = load_raw_daily(market_dir, symbols=["600000.SH"])
    last = raw.filter(pl.col("date") == today).to_dicts()[0]
    return pl.DataFrame([{
        "symbol": "600000.SH",
        "open": last["open"],
        "high": last["high"],
        "low": last["low"],
        "close": last["close"],
        "volume": last["volume"],
        "amount": last["amount"],
    }])


def test_live_buy_signal_hits_pool_stock(tmp_path: Path, market_dir: Path) -> None:
    data_dir, day = _prepare(tmp_path, market_dir)
    live = _live_row(market_dir)
    hits = evaluate_live_buy_signals(data_dir, live, today=date.fromisoformat(day))
    assert len(hits) == 1
    assert hits[0]["symbol"] == "600000.SH"
    assert hits[0]["total_score"] >= hits[0]["threshold"]
    assert any(f["rule_id"] == "seed_limit_up_pullback" for f in hits[0]["fired"])


def test_non_pool_symbol_not_evaluated(tmp_path: Path, market_dir: Path) -> None:
    data_dir, day = _prepare(tmp_path, market_dir)
    live = pl.DataFrame([{
        "symbol": "000001.SZ", "open": 10.0, "high": 10.0, "low": 10.0,
        "close": 10.0, "volume": 1.0, "amount": 1e7,
    }])
    assert evaluate_live_buy_signals(data_dir, live, today=date.fromisoformat(day)) == []


def test_rulebook_monitor_rule_validation_and_engine_event(tmp_path: Path, market_dir: Path) -> None:
    data_dir, _day = _prepare(tmp_path, market_dir)
    rule = monitor_rules.normalize({
        "id": "mr_rulebook_pool",
        "name": "规则池信号",
        "type": "rulebook",
        "cooldown_seconds": 1800,
        "severity": "warn",
        "enabled": True,
    })
    assert rule["scope"] == "all"
    assert rule["asset_type"] == "stock"
    assert rule["conditions"] == []
    monitor_rules.validate(rule)

    bad = dict(rule, conditions=[{"field": "close", "op": ">", "value": 10}])
    try:
        monitor_rules.validate(bad)
        raise AssertionError("rulebook 类型不应接受自定义 conditions")
    except ValueError:
        pass

    live = _live_row(market_dir)
    engine = MonitorRuleEngine()
    engine._data_dir = data_dir
    engine.add_rule(rule)
    events = engine._evaluate_rule(live, rule, now=1000.0)
    assert len(events) == 1
    ev = events[0]
    assert ev["source"] == "rulebook"
    assert ev["type"] == "rulebook_buy"
    assert ev["symbol"] == "600000.SH"
    assert ev["signals"] == ["seed_limit_up_pullback"]
    assert ev["rulebook_score"] >= ev["rulebook_threshold"]
    # 冷却期内不重复触发
    assert engine._evaluate_rule(live, rule, now=1100.0) == []