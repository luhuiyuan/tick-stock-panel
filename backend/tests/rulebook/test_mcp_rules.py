from __future__ import annotations

import json
import time

import pytest

from app.rulebook.defaults import SOURCES
from app.services import api_tokens
from app.services.backtest_job_store import BacktestJobError, BacktestJobStore
from app.services.research_access import ResearchTasks


def _tasks(data_dir, tmp_path):
    return ResearchTasks(BacktestJobStore(tmp_path / "jobs"), data_dir)


def test_mcp_rulebook_read_and_submit_boundary(market_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("OPEN_API_RATE_LIMIT_PER_MIN", "1000")
    api = _tasks(market_dir, tmp_path)
    origin = {"client_ip": "127.0.0.1"}
    _, read_token = api_tokens.issue_research_token(market_dir, "reader", ["read:research"])
    _, submit_token = api_tokens.issue_research_token(market_dir, "miner", ["read:research", "submit:research"])

    caps = api.capabilities(read_token, **origin)
    assert caps["operations"]["rulebook_overview"] is True
    assert caps["operations"]["rulebook_submit_candidate"] is False
    caps_submit = api.capabilities(submit_token, **origin)
    assert caps_submit["operations"]["rulebook_submit_candidate"] is True

    ov = api.rulebook_overview(read_token, **origin)
    assert ov["rule_count" if "rule_count" in ov else "rule_counts"]["active"] == 6
    fields = api.rulebook_fields(read_token, **origin)
    assert "ma60" in fields["fields"] and "turnover_rate" in fields["unsupported"]
    assert "短视频" not in fields["sources"]
    assert "MCP" in fields["sources"] and tuple(fields["sources"]) == SOURCES
    assert len(api.rulebook_rules(read_token, **origin)["rules"]) == 6
    assert api.rulebook_daily(read_token, **origin)["status"] == "empty"
    assert "metrics" in api.rulebook_portfolio(read_token, **origin)

    # 只读凭据不能提交候选
    with pytest.raises(BacktestJobError) as denied:
        api.rulebook_submit_candidate(read_token, {"id": "x", "name": "x", "type": "hard_rule",
                                                    "conditions": [{"left": "close", "op": ">", "right": "field:ma20"}]},
                                      **origin)
    assert denied.value.code == "RESEARCH_FORBIDDEN"

    # 提交候选：管理字段被丢弃、来源强制 MCP、进入评测流程并写审计
    cand = api.rulebook_submit_candidate(submit_token, {
        "id": "mcp_ma20", "name": "MCP 候选", "type": "soft_rule",
        "status": "active", "weight": 2.0, "locked": True, "source": "种子规则",
        "conditions": [{"left": "close", "op": ">", "right": "field:ma20", "weight": 1.0}],
        "threshold": 1.0,
    }, **origin)
    assert cand["source"] == "MCP"
    assert cand["rule"]["status"] == "candidate"
    assert cand["rule"]["weight"] == 1.0
    assert not cand["rule"].get("locked")
    # MCP 提交立即返回 pending_eval，后台完成评估，避免 30 秒客户端超时
    assert cand["status"] in ("pending_eval", "evaluating", "pending_confirm", "rejected")
    got = cand
    for _ in range(200):
        got = api.rulebook_candidate(read_token, cand["candidate_id"], **origin)
        if got["status"] in ("pending_confirm", "rejected"):
            break
        time.sleep(0.05)
    assert got["status"] in ("pending_confirm", "rejected")

    # 审计与尝试次数落盘
    audit_path = market_dir / "user_data" / "rulebook" / "audit.jsonl"
    entries = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    assert any(e.get("action") == "mcp_submit_candidate" and e.get("rule_id") == "mcp_ma20" for e in entries)
    assert any(e.get("action") == "submit_candidate" and e.get("source") == "MCP" for e in entries)
    attempts = json.loads((market_dir / "user_data" / "rulebook" / "attempts.json").read_text(encoding="utf-8"))
    assert attempts["total"] >= 1

    # 提交后可按 candidate_id 查询状态和完整结果（只读凭据）
    assert got["candidate_id"] == cand["candidate_id"]
    assert "metrics" in got and "holdout_metrics" in got
    assert api.rulebook_candidates(read_token, source="MCP", **origin)["candidates"][0]["candidate_id"] == cand["candidate_id"]

    # 非法定义在 MCP 层被拒绝
    with pytest.raises(ValueError):
        api.rulebook_submit_candidate(submit_token, {
            "id": "mcp_bad", "name": "bad", "type": "hard_rule",
            "conditions": [{"left": "turnover_rate", "op": ">", "right": "1"}],
        }, **origin)

    # 没有直接启停/调权/删除入口
    for name in ("rulebook_confirm_candidate", "rulebook_patch_rule", "rulebook_set_weight",
                 "rulebook_disable_rule", "rulebook_delete_rule"):
        assert not hasattr(api, name)
