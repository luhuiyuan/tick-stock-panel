"""非阻断定义重复诊断：信号/因子/策略语义指纹及 API/导入预览返回。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import definitions as definitions_api
from app.config import settings
from app.services import definition_health, resource_bundle
from app.services.definition_duplicates import (
    duplicate_groups,
    strategy_definition_from_source,
)


def _write(path: Path, payload: dict | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _signal(sid: str, *, conditions=None, kind: str = "entry", timeframe: str = "daily", **extra) -> dict:
    return {
        "id": sid,
        "name": extra.pop("name", sid),
        "kind": kind,
        "timeframe": timeframe,
        "enabled": True,
        "conditions": conditions if conditions is not None else [
            {"left": "close", "op": ">", "right": "field:ma20", "leftDays": 0, "rightDays": 0},
        ],
        **extra,
    }


def _factor(fid: str, formula: str) -> dict:
    return {
        "id": fid,
        "kind": "custom",
        "label": fid,
        "formula": formula,
        "version": 1,
        "status": "draft",
    }


def _strategy_source(sid: str, *, name: str = "", stop_loss: float = -0.05) -> str:
    return f'''"""test strategy"""
META = {{
    "id": "{sid}",
    "name": "{name or sid}",
    "description": "desc",
    "scoring": {{"change_pct": 1.0, "vol_ratio_5d": 0.5}},
}}
ENTRY_SIGNALS = ["csg_buy_a", "csg_buy_b"]
EXIT_SIGNALS = ["csg_exit_a"]
STOP_LOSS = {stop_loss}
MAX_HOLD_DAYS = 5


def filter(df, params):
    return df
'''


def test_signal_duplicate_groups_ignore_condition_order_and_display_name():
    first = _signal("s_a", conditions=[
        {"left": "close", "op": ">", "right": "field:ma20", "leftDays": 0, "rightDays": 0},
        {"left": "volume", "op": ">", "right": "100", "leftDays": 0, "rightDays": 0},
    ], name="A")
    second = _signal("s_b", conditions=[
        {"left": "volume", "op": ">", "right": 100.0, "leftDays": 0, "rightDays": 0},
        {"left": "close", "op": ">", "right": "field:ma20", "leftDays": 0, "rightDays": 0},
    ], name="B")
    different = _signal("s_c", conditions=[
        {"left": "close", "op": ">", "right": "field:ma60", "leftDays": 0, "rightDays": 0},
    ])
    groups = duplicate_groups("signal", [first, second, different])
    assert len(groups) == 1
    assert {item["id"] for item in groups[0]["items"]} == {"s_a", "s_b"}


def test_composite_signal_duplicate_groups_normalize_and_or_argument_order():
    first = {
        "id": "s_comp_a", "name": "A", "kind": "entry", "timeframe": "daily", "type": "composite",
        "expr": {"op": "and", "args": [
            {"ref": "csg_a", "days": 0},
            {"op": "or", "args": [{"ref": "csg_b", "days": 1}, {"ref": "csg_c", "days": 0}]},
        ]},
    }
    second = {
        "id": "s_comp_b", "name": "B", "kind": "entry", "timeframe": "daily", "type": "composite",
        "expr": {"op": "and", "args": [
            {"op": "or", "args": [{"ref": "csg_c", "days": 0}, {"ref": "csg_b", "days": 1}]},
            {"ref": "csg_a", "days": 0},
        ]},
    }
    groups = duplicate_groups("signal", [first, second])
    assert len(groups) == 1
    assert {item["id"] for item in groups[0]["items"]} == {"s_comp_a", "s_comp_b"}


def test_factor_duplicate_groups_normalize_formula_ast_and_composite_members():
    f1 = _factor("uf_a", "close + open")
    f2 = _factor("uf_b", "(open + close)")
    f3 = _factor("uf_c", "close * open")
    groups = duplicate_groups("factor", [f1, f2, f3])
    assert len(groups) == 1
    assert {item["id"] for item in groups[0]["items"]} == {"uf_a", "uf_b"}

    c1 = {"id": "cf_a", "kind": "composite", "members": {"uf_a": 0.5, "uf_b": 0.5}}
    c2 = {"id": "cf_b", "kind": "composite", "members": {"uf_b": 0.5, "uf_a": 0.5}}
    groups = duplicate_groups("factor", [c1, c2])
    assert len(groups) == 1
    assert {item["id"] for item in groups[0]["items"]} == {"cf_a", "cf_b"}


def test_strategy_duplicate_groups_compare_trading_structure_only():
    a = strategy_definition_from_source(_strategy_source("p_a", name="甲"), "p_a")
    b = strategy_definition_from_source(_strategy_source("p_b", name="乙"), "p_b")
    c = strategy_definition_from_source(_strategy_source("p_c", stop_loss=-0.08), "p_c")
    assert a and b and c
    groups = duplicate_groups("strategy", [a, b, c])
    assert len(groups) == 1
    assert {item["id"] for item in groups[0]["items"]} == {"p_a", "p_b"}


def test_definition_diagnostics_reports_duplicates_without_blocking(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write(tmp_path / "user_data/custom_signals/s_a.json", _signal("s_a"))
    _write(tmp_path / "user_data/custom_signals/s_b.json", _signal("s_b", name="重命名"))
    _write(tmp_path / "user_data/custom_factors/uf_a.json", _factor("uf_a", "close + open"))
    _write(tmp_path / "user_data/custom_factors/uf_b.json", _factor("uf_b", "open + close"))

    def strategy(sid: str) -> SimpleNamespace:
        return SimpleNamespace(
            meta={"id": sid, "name": sid, "scoring": {"change_pct": 1.0}},
            entry_signals=["csg_buy"], exit_signals=["csg_exit"],
            stop_loss=-0.05, take_profit=None, max_hold_days=5,
            trailing_stop=None, trailing_take_profit_activate=None,
            trailing_take_profit_drawdown=None, entry_signal_logic="or",
            hold_limit_up=False, take_profit_mode="intraday",
        )

    engine = SimpleNamespace(
        load_errors=lambda: [],
        list_strategies=lambda include_research=False: [{"id": "p_a"}, {"id": "p_b"}],
        strategy_definitions=lambda: (strategy("p_a"), strategy("p_b")),
    )
    result = definition_health.collect_definition_diagnostics(tmp_path, engine)
    assert result["ok"] is True
    assert result["total_errors"] == 0
    assert result["total_duplicates"] == 3
    assert result["counts"] == {"signal": 2, "factor": 2, "strategy": 2}
    assert {item["id"] for item in result["duplicates"]["signal"][0]["items"]} == {"s_a", "s_b"}
    assert {item["id"] for item in result["duplicates"]["factor"][0]["items"]} == {"uf_a", "uf_b"}
    assert {item["id"] for item in result["duplicates"]["strategy"][0]["items"]} == {"p_a", "p_b"}

    app = FastAPI()
    app.include_router(definitions_api.router)
    app.state.strategy_engine = engine
    response = TestClient(app).get("/api/definitions/diagnostics")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total_duplicates"] == 3
    assert body["duplicates"]["signal"][0]["reason"]


def test_project_preview_reports_semantic_duplicate_against_local_definition(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    resource_bundle.clear_project_inspection_cache()
    snapshot_dir = Path(__file__).resolve().parents[1] / "app/definition_snapshot/custom_signals"
    target = next(path for path in sorted(snapshot_dir.glob("*.json")))
    snapshot_signal = json.loads(target.read_text(encoding="utf-8"))
    local_def = {k: snapshot_signal[k] for k in ("kind", "timeframe", "conditions", "expr", "type") if k in snapshot_signal}
    local_id = "local_semantic_dup"
    local_def.update({"id": local_id, "name": "本地同逻辑副本", "enabled": True})
    if not local_def.get("type") and "expr" not in local_def:
        local_def["conditions"] = snapshot_signal.get("conditions") or []
    _write(tmp_path / "user_data/custom_signals" / f"{local_id}.json", local_def)
    try:
        preview = resource_bundle.inspect_project_definitions()
        entry = next(e for e in preview["entries"] if e["kind"] == "signal" and e["id"] == snapshot_signal["id"])
        assert entry["duplicate_warnings"]
        warning = next(w for w in entry["duplicate_warnings"] if w["id"] == local_id)
        assert warning["scope"] == "local"
        assert warning["kind"] == "signal"
        assert any(group["kind"] == "signal" for group in preview["duplicates"]["signal"])
    finally:
        resource_bundle.clear_project_inspection_cache()
