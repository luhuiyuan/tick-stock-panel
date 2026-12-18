from __future__ import annotations

from app.rulebook import notify
from app.rulebook.daily import run_daily
from app.rulebook.evaluator import required_t_threshold
from app.rulebook.service import RulebookService


def test_multiple_testing_threshold_tightens_with_attempts():
    cfg = {"multiple_testing_base_t": 1.2}
    t1 = required_t_threshold(cfg, 1)
    t10 = required_t_threshold(cfg, 10)
    t100 = required_t_threshold(cfg, 100)
    assert t1 >= 1.2
    assert t10 > t1 and t100 > t10


def test_candidate_correlated_with_active_rule_rejected(market_dir):
    svc = RulebookService(market_dir)
    # 先放一条生效软规则作为被相关对象（上涨日）
    state = svc.store.load_rules_state()
    state["rules"].append({
        "id": "active_up_day", "name": "上涨日", "type": "soft_rule", "status": "active",
        "weight": 1.0, "threshold": 1.0, "source": "种子规则",
        "conditions": [{"left": "change_pct", "op": ">", "right": "0", "weight": 1.0}],
        "evolution": {},
    })
    svc.store.save_rules_state(state)
    # 与 active_up_day 命中几乎相同但定义写法不同
    cand = svc.submit_candidate({
        "id": "corr_up_day", "name": "上涨日近似", "type": "soft_rule",
        "conditions": [{"left": "change_pct", "op": ">=", "right": "0.00001", "weight": 1.0}],
        "threshold": 1.0,
    }, source="面板录入")
    assert cand["status"] == "rejected"
    assert any("高度相关" in r or "定义相同" in r for r in (cand.get("reasons") or [])), cand.get("reasons")
    # 审计日志记录了提交
    entries = svc.store.load_audit(50)
    assert any(e.get("action") == "submit_candidate" and e.get("rule_id") == "corr_up_day" for e in entries)


def test_feishu_push_switchable(market_dir, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "push_feishu", lambda title, subtitle, content: sent.append((title, subtitle, content)) or True)
    svc = RulebookService(market_dir)
    # 默认关闭：不推送
    run_daily(market_dir)
    assert sent == []
    svc.update_settings({"feishu_push_enabled": 1})
    run_daily(market_dir)
    assert len(sent) == 1 and sent[0][0] == "规则库每日清单"
    evo = svc.run_evolution(trigger="manual")
    assert len(sent) == 2 and sent[1][0] == "规则库月度调权"
    assert evo["version"]["id"] in sent[1][2]
