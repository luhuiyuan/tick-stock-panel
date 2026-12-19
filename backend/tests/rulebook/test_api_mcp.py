from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.research_tasks import make_research_router
from app.api.rulebook import router as rulebook_router
from app.rulebook.service import RulebookService
from app.services import api_tokens
from app.services.backtest_job_store import BacktestJobStore
from app.services.research_access import ResearchTasks
from tests.rulebook.helpers import atom_signal, make_active_rule, relax_settings, save_signal


def _panel_client(market_dir: Path) -> TestClient:
    app = FastAPI()
    app.include_router(rulebook_router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=market_dir))
    return TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


def test_rulebook_api_empty_register_evaluate_and_confirm_gate(market_dir):
    save_signal(market_dir, atom_signal("below_ma60", "跌破60日线", [{"left": "close", "op": "<", "right": "field:ma60"}]))
    relax_settings(market_dir)
    client = _panel_client(market_dir)

    overview = client.get("/api/rulebook/overview").json()
    assert overview["rule_counts"]["total"] == 0 and overview["rule_counts"]["active"] == 0
    assert client.get("/api/rulebook/rules").json()["rules"] == []
    assert client.get("/api/rulebook/candidates").json()["candidates"] == []
    fields = client.get("/api/rulebook/fields").json()
    assert "ma60" in fields["fields"] and fields["sources"] == ["面板录入", "MCP"]
    assert client.get("/api/rulebook/daily-pool").json()["status"] == "empty"
    assert client.get("/api/rulebook/daily-pool/trend").json()["points"] == []

    created = client.post("/api/rulebook/rules", json={"signal_id": "below_ma60", "auto_evaluate": False})
    assert created.status_code == 200, created.text
    rule = created.json()
    rid = rule["rule_id"]
    assert rule["status"] == "candidate" and rule["evaluation_status"] == "pending"
    assert rule["source"] == "面板录入"
    # 同信号同版本重复注册拒绝；不存在的信号返回 400
    assert client.post("/api/rulebook/rules", json={"signal_id": "below_ma60", "auto_evaluate": False}).status_code == 400
    assert client.post("/api/rulebook/rules", json={"signal_id": "no_such_signal"}).status_code == 400

    # 未评估通过不能人工确认
    assert client.post(f"/api/rulebook/rules/{rid}/confirm").status_code == 400
    assert client.post(f"/api/rulebook/rules/{rid}/enable").status_code == 400
    assert client.post(f"/api/rulebook/rules/{rid}/disable").status_code == 400

    # 同步评估可执行并落评估历史
    evaluated = client.post(f"/api/rulebook/rules/{rid}/evaluate?background=false")
    assert evaluated.status_code == 200, evaluated.text
    body = evaluated.json()
    assert body["evaluation_status"] == "done"
    history = client.get(f"/api/rulebook/rules/{rid}/evaluations").json()["evaluations"]
    assert len(history) == 1
    assert "dev" in history[0] and "holdout" in history[0]

    # 候选查询与详情
    candidates = client.get("/api/rulebook/candidates").json()["candidates"]
    assert any(c["candidate_id"] == rid for c in candidates)
    detail = client.get(f"/api/rulebook/candidates/{rid}").json()
    assert detail["candidate_id"] == rid and detail["signal_id"] == "below_ma60"
    assert client.get("/api/rulebook/rules/nope").status_code == 404
    assert client.delete(f"/api/rulebook/rules/{rid}").status_code == 200  # candidate can remove
    assert client.get(f"/api/rulebook/rules/{rid}").status_code == 200  # record retained


def test_rulebook_api_write_endpoints_require_management(market_dir, monkeypatch):
    from app.services import auth

    monkeypatch.setattr(auth, "is_configured", lambda: True)
    monkeypatch.setattr(auth, "is_valid_session", lambda _cookie: False)
    client = _panel_client(market_dir)
    for method, path, body in [
        ("post", "/api/rulebook/rules", {"signal_id": "x"}),
        ("post", "/api/rulebook/rules/r1/evaluate", None),
        ("post", "/api/rulebook/rules/r1/confirm", None),
        ("post", "/api/rulebook/rules/r1/enable", None),
        ("post", "/api/rulebook/rules/r1/disable", None),
        ("delete", "/api/rulebook/rules/r1", None),
        ("put", "/api/rulebook/settings", {"updates": {"eval_years": 3}}),
        ("post", "/api/rulebook/daily-pool/rebuild", None),
    ]:
        resp = getattr(client, method)(path, json=body) if body is not None else getattr(client, method)(path)
        assert resp.status_code == 401, (method, path, resp.status_code, resp.text)
    # 读接口仍可用
    assert client.get("/api/rulebook/overview").status_code == 200


def test_rulebook_api_settings_daily_pool_and_rebuild_guard(market_dir):
    relax_settings(market_dir)
    save_signal(market_dir, atom_signal("all", "全部剔除", [{"left": "close", "op": ">", "right": "0"}]))
    make_active_rule(market_dir, _signal_from_store(market_dir, "all"))
    client = _panel_client(market_dir)

    settings = client.get("/api/rulebook/settings").json()
    assert settings["eval_years"] == 2 and settings["min_pool_size"] == 1
    patched = client.put("/api/rulebook/settings", json={"updates": {"max_removal_ratio": 0.7}}).json()
    assert patched["max_removal_ratio"] == 0.7

    # 仅允许重算最新交易日
    old = client.post("/api/rulebook/daily-pool/rebuild", json={"date": "2026-12-17"})
    assert old.status_code == 409
    rebuilt = client.post("/api/rulebook/daily-pool/rebuild", json={"date": "2026-12-18"})
    assert rebuilt.status_code == 200, rebuilt.text
    assert rebuilt.json()["status"] == "ok"
    daily = client.get("/api/rulebook/daily-pool").json()
    assert daily["status"] == "ok" and daily["active_rules"][0]["signal_id"] == "all"
    assert daily["pool_count"] == 0 and daily["rejected_count"] == 3
    # 按 symbol 查询全部原因
    one = client.get(f"/api/rulebook/daily-pool?symbol={daily['rejected'][0]['symbol']}").json()
    assert one["symbol_query"]["in_pool"] is False and len(one["symbol_query"]["reasons"]) == 1
    assert len(client.get("/api/rulebook/daily-pool/trend").json()["points"]) == 1


def _signal_from_store(market_dir, signal_id):
    from app.strategy import custom_signals

    for sig in custom_signals.load_all(market_dir):
        if sig.get("id") == signal_id:
            return sig
    raise AssertionError(signal_id)


def test_overview_data_status_cache_avoids_repeated_full_scan(market_dir, monkeypatch):
    import polars as pl

    svc = RulebookService(market_dir)
    first = svc.overview()["data_status"]
    cache = market_dir / "user_data" / "rulebook" / "_data_status_cache.json"
    assert cache.exists()
    assert first["last_date"] == "2026-12-18"

    def boom(*args, **kwargs):
        raise AssertionError("overview 第二次调用不应再全量扫描行情分区")

    monkeypatch.setattr(pl, "scan_parquet", boom)
    second = svc.overview()["data_status"]
    assert second["last_date"] == first["last_date"]
    assert second["daily_rows"] == first["daily_rows"] == 960


def test_research_mcp_read_submit_and_forbidden_lifecycle(market_dir, monkeypatch):
    save_signal(market_dir, atom_signal("s1", "信号1", [{"left": "close", "op": "<", "right": "field:ma20"}]))
    save_signal(market_dir, atom_signal("s2", "信号2", [{"left": "close", "op": ">", "right": "0"}]))
    # 避免后台线程与断言竞争：提交保持 pending 即可验证候选流转
    monkeypatch.setattr(RulebookService, "_start_background_eval", lambda self, rule_id: threading.Thread())

    store = BacktestJobStore(market_dir / "jobs")
    tasks = ResearchTasks(store, market_dir)
    _, reader = api_tokens.issue_research_token(market_dir, "reader", ["read:research"])
    _, writer = api_tokens.issue_research_token(market_dir, "writer", ["read:research", "submit:research"])
    app = FastAPI()
    app.include_router(make_research_router(tasks, lambda request: "127.0.0.1"))
    client = TestClient(app)

    def hdr(tok):
        return {"Authorization": f"Bearer {tok}", "X-Research-Client": "pytest"}

    caps = client.get("/api/research/v1/capabilities", headers=hdr(reader)).json()
    assert caps["operations"]["rulebook_signals"] is True
    assert caps["operations"]["rulebook_submit_candidate"] is False
    caps_w = client.get("/api/research/v1/capabilities", headers=hdr(writer)).json()
    assert caps_w["operations"]["rulebook_submit_candidate"] is True

    signals = client.get("/api/research/v1/rulebook/signals", headers=hdr(reader)).json()["signals"]
    assert {s["id"] for s in signals} == {"s1", "s2"}
    fields = client.get("/api/research/v1/rulebook/fields", headers=hdr(reader)).json()
    assert fields["schema"]["submit"]

    # 只读 token 不能提交
    denied = client.post("/api/research/v1/rulebook/candidates", headers=hdr(reader), json={"signal_id": "s1"})
    assert denied.status_code == 403 and denied.json()["detail"]["code"] == "RESEARCH_FORBIDDEN"

    # 提交候选只引用信号库，来源 MCP，重复提交去重且不自动启用
    created = client.post("/api/research/v1/rulebook/candidates", headers=hdr(writer), json={"signal_id": "s1"})
    assert created.status_code == 200, created.text
    cand = created.json()
    assert cand["signal_id"] == "s1" and cand["source"] == "MCP" and cand["candidate_status"] == "candidate"
    assert cand["deduplicated"] is False
    again = client.post("/api/research/v1/rulebook/candidates", headers=hdr(writer), json={"signal_id": "s1"})
    assert again.status_code == 200 and again.json()["rule_id"] == cand["rule_id"]
    assert again.json()["deduplicated"] is True
    listed = client.get("/api/research/v1/rulebook/candidates", headers=hdr(reader)).json()["candidates"]
    assert [c["rule_id"] for c in listed] == [cand["rule_id"]]
    detail = client.get(f"/api/research/v1/rulebook/candidates/{cand['rule_id']}", headers=hdr(reader)).json()
    assert detail["candidate_id"] == cand["rule_id"]
    assert client.post("/api/research/v1/rulebook/candidates", headers=hdr(writer), json={}).status_code == 422
    assert client.post("/api/research/v1/rulebook/candidates", headers=hdr(writer), json={"signal_id": "missing"}).status_code == 422

    rules = client.get("/api/research/v1/rulebook/rules", headers=hdr(reader)).json()["rules"]
    assert [r["rule_id"] for r in rules] == [cand["rule_id"]]
    assert client.get(f"/api/research/v1/rulebook/rules/{cand['rule_id']}/evaluations", headers=hdr(reader)).json()["evaluations"] == []
    assert client.get("/api/research/v1/rulebook/daily", headers=hdr(reader)).json()["status"] == "empty"
    assert client.get("/api/research/v1/rulebook/daily-trend", headers=hdr(reader)).json()["points"] == []

    # MCP 禁止启用/确认/停用/移除/修改信号定义
    rid = cand["rule_id"]
    for method, path in [
        ("post", f"/api/research/v1/rulebook/rules/{rid}/enable"),
        ("post", f"/api/research/v1/rulebook/rules/{rid}/confirm"),
        ("post", f"/api/research/v1/rulebook/rules/{rid}/disable"),
        ("delete", f"/api/research/v1/rulebook/rules/{rid}"),
        ("put", "/api/research/v1/rulebook/signals/s1"),
    ]:
        kwargs = {"headers": hdr(writer)} if method == "delete" else {"headers": hdr(writer), "json": {}}
        resp = getattr(client, method)(path, **kwargs)
        assert resp.status_code == 403, (path, resp.status_code, resp.text)
        assert resp.json()["detail"]["code"] == "RESEARCH_FORBIDDEN"
        assert "需由用户在面板" in resp.json()["detail"]["message"] or "信号库" in resp.json()["detail"]["message"]

    # 规则未被启用且信号定义未被远程改写
    svc = RulebookService(market_dir)
    assert svc.get_rule(rid)["status"] == "candidate"
    import json
    entries = [json.loads(line) for line in
               (market_dir / "user_data" / "rulebook" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
               if line.strip()]
    submits = [e for e in entries if e.get("action") == "mcp_submit_candidate"]
    assert len(submits) == 2
    assert submits[0]["deduplicated"] is False and submits[1]["deduplicated"] is True
    assert svc.get_rule(rid)["source"] == "MCP"