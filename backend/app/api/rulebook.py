"""全局过滤规则 API — 从信号库注册、评估、人工确认/启停、每日可操作池。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from app.api.auth import require_management
from app.rulebook.daily import get_daily, pool_trend, run_daily
from app.rulebook.data import FEATURE_FIELDS, UNSUPPORTED_FIELDS
from app.rulebook.defaults import SOURCES
from app.rulebook.service import RulebookService
from app.rulebook.streaming import list_trading_dates

router = APIRouter(prefix="/api/rulebook", tags=["rulebook"])


def _svc(request: Request) -> RulebookService:
    return RulebookService(request.app.state.repo.store.data_dir)


class RuleIn(BaseModel):
    signal_id: str
    source: str | None = "面板录入"
    auto_evaluate: bool | None = True


class SettingsPatch(BaseModel):
    updates: dict


class DailyIn(BaseModel):
    date: str | None = None


@router.get("/overview")
def overview(request: Request):
    return _svc(request).overview()


@router.get("/fields")
def fields():
    return {
        "fields": sorted(FEATURE_FIELDS),
        "unsupported": UNSUPPORTED_FIELDS,
        "ops": [">", ">=", "<", "<=", "==", "!="],
        "sources": list(SOURCES),
        "note": "过滤规则条件来自信号库，规则库页面不再提供独立条件编辑器。",
    }


@router.get("/rules")
def list_rules(
    request: Request,
    status: str | None = None,
    source: str | None = None,
    include_legacy: bool = Query(False),
):
    svc = _svc(request)
    return {
        "rules": svc.list_rules(status=status, source=source, include_legacy=include_legacy),
        "sources": list(SOURCES),
    }


@router.get("/rules/{rule_id}")
def get_rule(request: Request, rule_id: str):
    rule = _svc(request).get_rule(rule_id)
    if rule is None:
        raise HTTPException(404, "过滤规则不存在")
    return rule


@router.post("/rules", dependencies=[Depends(require_management)])
def register_rule(request: Request, body: RuleIn):
    try:
        return _svc(request).register_rule(
            body.signal_id,
            source=body.source or "面板录入",
            background=bool(body.auto_evaluate if body.auto_evaluate is not None else True),
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/rules/{rule_id}/evaluate", dependencies=[Depends(require_management)])
def evaluate_rule(request: Request, rule_id: str, background: bool = Query(True)):
    svc = _svc(request)
    try:
        if background:
            return svc.evaluate_rule_background(rule_id)
        return svc.evaluate_rule(rule_id)
    except KeyError as e:
        raise HTTPException(404, "过滤规则不存在") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/rules/{rule_id}/evaluations")
def rule_evaluations(request: Request, rule_id: str):
    svc = _svc(request)
    if svc.store.get_rule(rule_id) is None:
        raise HTTPException(404, "过滤规则不存在")
    return {"evaluations": svc.evaluations_for(rule_id)}


@router.post("/rules/{rule_id}/confirm", dependencies=[Depends(require_management)])
def confirm_rule(request: Request, rule_id: str):
    try:
        return _svc(request).confirm_candidate(rule_id, confirmed_by="面板用户")
    except KeyError as e:
        raise HTTPException(404, "过滤规则不存在") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/rules/{rule_id}/enable", dependencies=[Depends(require_management)])
def enable_rule(request: Request, rule_id: str):
    try:
        return _svc(request).enable_rule(rule_id)
    except KeyError as e:
        raise HTTPException(404, "过滤规则不存在") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/rules/{rule_id}/disable", dependencies=[Depends(require_management)])
def disable_rule(request: Request, rule_id: str):
    try:
        return _svc(request).disable_rule(rule_id)
    except KeyError as e:
        raise HTTPException(404, "过滤规则不存在") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.delete("/rules/{rule_id}", dependencies=[Depends(require_management)])
def remove_rule(request: Request, rule_id: str):
    try:
        return _svc(request).remove_rule(rule_id)
    except KeyError as e:
        raise HTTPException(404, "过滤规则不存在") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/candidates")
def list_candidates(request: Request, status: str | None = None, source: str | None = None):
    svc = _svc(request)
    status_filter = status
    if status in (None, "pending", "pending_confirm", "pending_eval", "evaluating", "all"):
        status_filter = None
    items = [{**r, "candidate_id": r.get("rule_id"), "candidate_status": r.get("status")}
             for r in svc.list_rules(include_legacy=False, source=source)
             if r.get("status") in ("candidate", "rejected")]
    if status_filter:
        items = [r for r in items if r.get("status") == status_filter]
    if status in ("pending", "pending_eval", "evaluating"):
        items = [r for r in items if r.get("evaluation_status") in ("pending", "evaluating")]
    elif status == "pending_confirm":
        items = [r for r in items if r.get("status") == "candidate" and (r.get("validation") or {}).get("passed")]
    return {"candidates": items, "sources": list(SOURCES)}


@router.get("/candidates/{candidate_id}")
def get_candidate(request: Request, candidate_id: str):
    rule = _svc(request).get_rule(candidate_id)
    if rule is None or rule.get("legacy"):
        raise HTTPException(404, "候选不存在")
    return {**rule, "candidate_id": rule.get("rule_id"), "candidate_status": rule.get("status")}


@router.get("/daily-pool")
def daily_pool(
    request: Request,
    date: str | None = Query(None),
    sort_by: str | None = Query(None),
    reason: str | None = Query(None),
    symbol: str | None = Query(None),
):
    data = get_daily(_svc(request).store, day=date, sort_by=sort_by, reason=reason, symbol=symbol)
    if data is None:
        return {
            "status": "empty",
            "message": "尚无可操作池结果，请等待每日盘后任务或点击「重算最新交易日」",
            "pool": [], "rejected": [], "rejected_groups": [], "stacked": [],
        }
    return data


@router.get("/daily-pool/trend")
def daily_pool_trend(request: Request, limit: int = Query(120, ge=1, le=500)):
    return pool_trend(_svc(request).store, limit=limit)


@router.post("/daily-pool/rebuild", dependencies=[Depends(require_management)])
def rebuild_daily(request: Request, body: DailyIn | None = None):
    data_dir = request.app.state.repo.store.data_dir
    requested = body.date if body else None
    days = list_trading_dates(data_dir)
    if not days:
        raise HTTPException(409, "本地无行情数据")
    latest = days[-1]
    if requested:
        try:
            from datetime import date as _date

            req_day = _date.fromisoformat(requested[:10])
        except ValueError as e:
            raise HTTPException(400, "日期格式应为 YYYY-MM-DD") from e
        if req_day != latest:
            raise HTTPException(409, f"仅允许重算最新交易日（{latest.isoformat()}），不覆盖历史结果")
    try:
        result = run_daily(data_dir, as_of=requested, rebuild=True)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    if result.get("status") in ("no_data", "non_trading_day"):
        raise HTTPException(409, result.get("message", "无法生成可操作池"))
    return result


@router.get("/settings")
def get_settings(request: Request):
    return _svc(request).get_settings()


@router.put("/settings", dependencies=[Depends(require_management)])
def put_settings(request: Request, body: SettingsPatch):
    return _svc(request).update_settings(body.updates)


@router.get("/data/status")
def data_status(request: Request):
    return _svc(request).data_status()