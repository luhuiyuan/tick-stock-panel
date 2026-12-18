from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import rulebook as rulebook_api


def _client(root) -> TestClient:
    app = FastAPI()
    app.include_router(rulebook_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=root))
    return TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


def test_rulebook_api_end_to_end(market_dir):
    c = _client(market_dir)
    ov = c.get("/api/rulebook/overview")
    assert ov.status_code == 200
    assert ov.json()["rule_counts"]["active"] == 6
    fields = c.get("/api/rulebook/fields").json()
    assert "ma60" in fields["fields"] and "turnover_rate" in fields["unsupported"]
    assert "短视频" not in fields["sources"]

    # 提交候选 → 达标待确认 → 确认生效
    r = c.post("/api/rulebook/rules/candidate", json={
        "id": "api_ma20", "name": "API 候选", "type": "soft_rule", "source": "MCP",
        "conditions": [{"left": "close", "op": ">", "right": "field:ma20", "weight": 1.0}],
        "threshold": 1.0,
    })
    assert r.status_code == 200, r.text
    cand = r.json()
    assert cand["status"] == "pending_confirm", cand.get("reasons")
    assert cand["source"] == "MCP"
    assert c.get("/api/rulebook/candidates", params={"source": "MCP"}).json()["candidates"][0]["candidate_id"] == cand["candidate_id"]
    assert c.post(f"/api/rulebook/candidates/{cand['candidate_id']}/confirm").status_code == 200
    rules = c.get("/api/rulebook/rules", params={"status": "active"}).json()["rules"]
    assert any(x["id"] == "api_ma20" for x in rules)

    # 非法定义 400
    bad = c.post("/api/rulebook/rules/candidate", json={
        "id": "bad_api", "name": "bad", "type": "hard_rule",
        "conditions": [{"left": "turnover_rate", "op": ">", "right": "1"}],
    })
    assert bad.status_code == 400

    # 重算每日清单 → 查询与排序
    rb = c.post("/api/rulebook/daily-pool/rebuild", json={})
    assert rb.status_code == 200, rb.text
    day = rb.json()["date"]
    dp = c.get("/api/rulebook/daily-pool", params={"date": day, "sort_by": "fwd_5", "reason": "hard_rule"})
    assert dp.status_code == 200
    body = dp.json()
    assert all(x["reason_category"] == "hard_rule" for x in body["not_in_pool"])

    # 设置更新
    st = c.put("/api/rulebook/settings", json={"updates": {"top_n": 30}})
    assert st.status_code == 200 and st.json()["top_n"] == 30

    # 月度进化与回滚
    ev = c.post("/api/rulebook/evolution/run", json={})
    assert ev.status_code == 200, ev.text
    vid = ev.json()["version"]["id"]
    versions = c.get("/api/rulebook/weight-versions").json()["versions"]
    assert versions[0]["id"] == vid
    rollback = c.post(f"/api/rulebook/weight-versions/{vid}/rollback")
    assert rollback.status_code == 200 and rollback.json()["reason"].startswith("rollback:")

    # 模拟组合
    pf = c.get("/api/rulebook/portfolio")
    assert pf.status_code == 200
    assert "metrics" in pf.json() and "monthly" in pf.json()
    assert c.get("/api/rulebook/data/status").status_code == 200


def test_api_no_data(market_dir, tmp_path):
    empty = tmp_path / "empty_data"
    c = _client(empty)
    assert c.get("/api/rulebook/daily-pool").json()["status"] == "empty"
    assert c.post("/api/rulebook/daily-pool/rebuild", json={}).status_code == 409
    assert c.post("/api/rulebook/evolution/run", json={}).status_code == 409
    assert c.get("/api/rulebook/rules").status_code == 200


def test_rulebook_ai_text_intake(market_dir, monkeypatch):
    from app.services import ai_provider

    async def fake_ai(messages, **kwargs):
        assert "ma60" in messages[0]["content"]
        return '```json\n{"name":"放量站上20日线","type":"soft_rule","description":"测试",' \
               '"conditions":[{"left":"close","op":">","right":"field:ma20","weight":1.0},' \
               '{"left":"vol_ratio_5d","op":">=","right":"1.5","weight":1.0}],"threshold":2.0}\n```'

    monkeypatch.setattr(ai_provider, "generate_ai_text", fake_ai)
    c = _client(market_dir)
    draft = c.post("/api/rulebook/ai/draft", json={"text": "放量站上20日线", "source": "对话转写"})
    assert draft.status_code == 200, draft.text
    rule = draft.json()["rule"]
    assert rule["id"].startswith("ai_") and rule["source"] == "对话转写"
    assert rule["type"] == "soft_rule" and len(rule["conditions"]) == 2
    assert rule["conditions"][0]["leftDays"] == 0

    submitted = c.post("/api/rulebook/ai/submit", json={"text": "放量站上20日线", "source": "面板录入"})
    assert submitted.status_code == 200, submitted.text
    cand = submitted.json()
    assert cand["source"] == "面板录入" and cand["rule"]["status"] == "candidate"

    # AI 编造白名单外字段会被拒绝
    async def bad_ai(messages, **kwargs):
        return '{"name":"bad","type":"hard_rule","conditions":[{"left":"turnover_rate","op":">","right":"5"}]}'

    monkeypatch.setattr(ai_provider, "generate_ai_text", bad_ai)
    bad = c.post("/api/rulebook/ai/draft", json={"text": "换手率大于5", "source": "面板录入"})
    assert bad.status_code == 400
    assert "不符合口径" in bad.json()["detail"]
