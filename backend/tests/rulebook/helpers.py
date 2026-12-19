from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from app.rulebook.dsl import build_signal_snapshot, signal_snapshot_hash
from app.rulebook.store import RulebookStore, now_iso
from app.strategy import custom_signals


def atom_signal(sid: str, name: str, conditions: list[dict], *, kind: str = "exit", **extra) -> dict:
    return {
        "id": sid, "name": name, "kind": kind, "type": "atom", "timeframe": "daily",
        "enabled": True, "conditions": conditions, **extra,
    }


def composite_signal(sid: str, name: str, expr: dict, *, kind: str = "exit", **extra) -> dict:
    return {
        "id": sid, "name": name, "kind": kind, "type": "composite", "timeframe": "daily",
        "enabled": True, "expr": expr, **extra,
    }


def save_signal(data_dir: Path, sig: dict) -> None:
    custom_signals.save_one(Path(data_dir), deepcopy(sig))


def relax_settings(data_dir: Path, **updates) -> dict:
    base = {
        "min_eval_samples": 10,
        "min_discrimination": 0.0001,
        "max_negative_month_ratio": 0.8,
        "max_removal_ratio": 0.8,
        "min_pool_size": 1,
        "min_pool_ratio": 0.0,
        "redundancy_threshold": 0.95,
        "holdout_months": 4,
        "eval_years": 2,
    }
    base.update(updates)
    return RulebookStore(Path(data_dir)).save_settings(base)


def make_active_rule(data_dir: Path, sig: dict, *, rule_id: str | None = None) -> dict:
    """测试辅助：不走评估，直接用信号快照写入一条 active 过滤规则（用于每日池/并集/快照测试）。"""
    store = RulebookStore(Path(data_dir))
    store.ensure_initialized()
    catalog = {s["id"]: s for s in custom_signals.load_all(Path(data_dir)) if isinstance(s, dict) and s.get("id")}
    catalog[sig["id"]] = sig
    snapshot = build_signal_snapshot(sig, catalog)
    ts = now_iso()
    with store.lock:
        state = store.load_state()
        rec = {
            "rule_id": rule_id or f"fr_{sig['id']}",
            "signal_id": sig["id"],
            "signal_version": signal_snapshot_hash(snapshot),
            "signal_snapshot": snapshot,
            "status": "active",
            "evaluation_status": "done",
            "validation": {"passed": True, "reasons": [], "evaluated_at": ts,
                           "signal_version": signal_snapshot_hash(snapshot),
                           "dev": {"removal": {"avg_removal_ratio": 0.1}}, "holdout": {}},
            "created_at": ts, "updated_at": ts, "source": "面板录入",
            "confirmed_at": ts, "confirmed_by": "测试",
        }
        state["rules"].append(rec)
        store.save_state(state)
    return rec