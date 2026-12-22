"""定义加载诊断、快照预检缓存、引用前置检查与统一刷新服务。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import definitions as definitions_api
from app.api import factors as factors_api
from app.api import signals as signals_api
from app.config import settings
from app.factors import store as factor_store
from app.services import definition_runtime, resource_bundle
from app.strategy import custom_signals
from app.strategy.premarket_signal_definitions import SIGNALS as PREMARKET_SIGNALS
from app.factors.premarket import FACTORS as PREMARKET_FACTORS
from app.strategy.signal_seeds import SEED_SIGNALS
from app.definitions import definition_dependencies


def _write(path: Path, payload: dict | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _signal(sid: str) -> dict:
    return {
        "id": sid,
        "name": sid,
        "kind": "entry",
        "timeframe": "daily",
        "enabled": True,
        "conditions": [{"left": "close", "op": ">", "right": "field:ma20",
                        "leftDays": 0, "rightDays": 0}],
    }


def _factor(fid: str, formula: str = "close / ts_delay(close, 1) - 1") -> dict:
    return {
        "id": fid,
        "kind": "custom",
        "label": fid,
        "formula": formula,
        "version": 1,
        "status": "draft",
    }


def test_definition_diagnostics_reports_load_and_validation_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write(tmp_path / "user_data/custom_signals/s_ok.json", _signal("s_ok"))
    _write(tmp_path / "user_data/custom_signals/broken.json", "{not-json")
    _write(tmp_path / "user_data/custom_factors/uf_ok.json", _factor("uf_ok"))
    _write(tmp_path / "user_data/custom_factors/uf_bad.json", _factor("uf_bad", "bad (("))

    class FakeEngine:
        def load_errors(self):
            return [{"file": "/tmp/strategies/custom/bad.py", "error": "boom"}]

        def list_strategies(self, include_research=False):
            assert include_research is True
            return [{"id": "custom_ok"}]

    app = FastAPI()
    app.include_router(definitions_api.router)
    app.state.strategy_engine = FakeEngine()

    response = TestClient(app).get("/api/definitions/diagnostics")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is False
    assert body["counts"] == {"signal": 1, "factor": 1, "strategy": 1}
    assert body["errors"]["signal"][0]["file"] == "broken.json"
    assert any(item["file"] == "uf_bad.json" for item in body["errors"]["factor"])
    assert body["errors"]["strategy"] == [
        {"file": "bad.py", "path": "/tmp/strategies/custom/bad.py", "error": "boom"}
    ]


def test_project_inspection_cache_hits_and_invalidates_on_runtime_change(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    resource_bundle.clear_project_inspection_cache()
    calls = []
    original = resource_bundle._inspect

    def counting(uploads):
        calls.append(len(uploads))
        return original(uploads)

    monkeypatch.setattr(resource_bundle, "_inspect", counting)
    try:
        first = resource_bundle.inspect_project_definitions()
        second = resource_bundle.inspect_project_definitions()
        assert first["revision"] == second["revision"]
        assert len(calls) == 1

        _write(tmp_path / "user_data/custom_signals/s_new.json", _signal("s_new"))
        third = resource_bundle.inspect_project_definitions()
        assert third["revision"] != first["revision"]
        assert len(calls) == 2
    finally:
        resource_bundle.clear_project_inspection_cache()


def test_factor_delete_blocks_strategy_py_and_signal_references(tmp_path, monkeypatch):
    factor_id = "uf_ref_guard"
    _write(tmp_path / "user_data/custom_factors" / f"{factor_id}.json", _factor(factor_id))
    # 策略源码通过 META.scoring 引用因子
    _write(
        tmp_path / "strategies/custom/custom_ref.py",
        "META = {'id': 'custom_ref', 'name': 'ref', 'scoring': {'uf_ref_guard': 1.0}}\n",
    )
    # 自定义信号条件引用同一个因子
    _write(
        tmp_path / "user_data/custom_signals/s_ref.json",
        {
            "id": "s_ref", "name": "s_ref", "kind": "entry", "timeframe": "daily",
            "conditions": [{"left": factor_id, "op": ">", "right": "0", "leftDays": 0, "rightDays": 0}],
        },
    )

    app = FastAPI()
    app.include_router(factors_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=Path(tmp_path)))
    client = TestClient(app)

    response = client.delete(f"/api/factors/custom/{factor_id}")
    assert response.status_code == 409, response.text
    refs = response.json()["detail"]["references"]
    assert "strategies/custom/custom_ref.py" in refs
    assert "custom_signals/s_ref.json" in refs
    assert (tmp_path / "user_data/custom_factors" / f"{factor_id}.json").exists()


def test_signal_delete_blocks_strategy_reference_until_force(tmp_path):
    signal_id = "s_delete_guard"
    _write(tmp_path / "user_data/custom_signals" / f"{signal_id}.json", _signal(signal_id))
    _write(
        tmp_path / "strategies/custom/custom_uses_signal.py",
        "META = {'id': 'custom_uses_signal'}\nENTRY_SIGNALS = ['signal_s_delete_guard']\n",
    )
    app = FastAPI()
    app.include_router(signals_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=Path(tmp_path)))
    client = TestClient(app)

    blocked = client.delete(f"/api/custom-signals/{signal_id}")
    assert blocked.status_code == 409, blocked.text
    assert "strategies/custom/custom_uses_signal.py" in blocked.json()["detail"]["references"]
    assert (tmp_path / "user_data/custom_signals" / f"{signal_id}.json").exists()

    forced = client.delete(f"/api/custom-signals/{signal_id}?force=true")
    assert forced.status_code == 200, forced.text
    assert not (tmp_path / "user_data/custom_signals" / f"{signal_id}.json").exists()


def test_refresh_definition_runtime_invalidates_all_layers(tmp_path, monkeypatch):
    events = []
    from app.indicators import pipeline
    from app.services import strategy_cache
    from app.strategy import custom_signals as cs, paper_watch

    monkeypatch.setattr(cs, "invalidate_intraday_cache", lambda: events.append("intraday"))
    monkeypatch.setattr(pipeline, "invalidate_custom_signals", lambda: events.append("signals"))
    monkeypatch.setattr(strategy_cache, "clear_cache", lambda _d: events.append("strategy_cache"))
    monkeypatch.setattr(paper_watch, "sync_from_state", lambda _state, _d: events.append("paper"))

    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=Path(tmp_path)),
        clear_cache=lambda: events.append("repo"),
    )
    monitor = SimpleNamespace(invalidate_strategy_state=lambda: events.append("monitor"))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo, monitor_engine=monitor)))

    definition_runtime.refresh_definition_runtime(request, strategies=True)
    assert events == ["intraday", "signals", "strategy_cache", "repo", "monitor", "paper"]


def test_distribution_sources_do_not_drift():
    snapshot = resource_bundle._PROJECT_SNAPSHOT
    for seed in SEED_SIGNALS:
        path = snapshot / "custom_signals" / f"{seed['id']}.json"
        assert path.is_file(), f"种子信号不在项目快照: {seed['id']}"
        assert json.loads(path.read_text(encoding="utf-8")) == seed

    for factor in PREMARKET_FACTORS:
        path = snapshot / "custom_factors" / f"{factor['id']}.json"
        assert path.is_file(), f"盘前因子不在项目快照: {factor['id']}"
        assert json.loads(path.read_text(encoding="utf-8")) == factor

    snapshot_signal_ids = {p.stem for p in (snapshot / "custom_signals").glob("*.json")}
    for signal in PREMARKET_SIGNALS:
        assert signal["id"] in snapshot_signal_ids, f"盘前信号不在项目快照: {signal['id']}"
        assert definition_dependencies("signal", signal) is not None