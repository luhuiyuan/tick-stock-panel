"""全局规则库 API — 薄胶水：参数校验与响应映射。"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from app.api.auth import require_management
from app.rulebook import ai as rulebook_ai
from app.rulebook import data_prep
from app.rulebook.daily import get_daily, portfolio_report, run_daily
from app.rulebook.data import FEATURE_FIELDS, UNSUPPORTED_FIELDS
from app.rulebook.defaults import SOURCES
from app.rulebook.service import RulebookService

router = APIRouter(prefix="/api/rulebook", tags=["rulebook"])


def _svc(request: Request) -> RulebookService:
    return RulebookService(request.app.state.repo.store.data_dir)


class CandidateIn(BaseModel):
    rule: dict | None = None
    # 兼容直接传定义
    id: str | None = None
    name: str | None = None
    type: str | None = None
    description: str | None = None
    conditions: list[dict] | None = None
    threshold: float | None = None
    hard_exclude: bool | None = None
    params: dict | None = None
    source: str | None = None


class RulePatch(BaseModel):
    weight: float | None = None
    locked: bool | None = None
    status: str | None = None


class SettingsPatch(BaseModel):
    updates: dict


class EvolutionIn(BaseModel):
    as_of: str | None = None


class DailyIn(BaseModel):
    date: str | None = None


class PrepareIn(BaseModel):
    years: int = 5


class AiTextIn(BaseModel):
    text: str
    source: str = "面板录入"


@router.get("/overview")
def overview(request: Request):
    return _svc(request).overview()


@router.get("/fields")
def fields():
    return {
        "fields": sorted(FEATURE_FIELDS),
        "unsupported": UNSUPPORTED_FIELDS,
        "ops": [">", ">=", "<", "<=", "==", "!="],
        "types": ["hard_rule", "soft_rule", "buy_signal", "sell_signal", "risk_sell"],
        "sources": list(SOURCES),
    }


@router.get("/rules")
def list_rules(request: Request, status: str | None = None, type: str | None = None):
    return {"rules": _svc(request).list_rules(status=status, type=type)}


@router.post("/rules/candidate", dependencies=[Depends(require_management)])
def submit_candidate(request: Request, body: CandidateIn):
    payload = body.rule or body.model_dump(exclude={"rule"}, exclude_none=True)
    try:
        return _svc(request).submit_candidate(payload, source=body.source)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.patch("/rules/{rule_id}", dependencies=[Depends(require_management)])
def patch_rule(request: Request, rule_id: str, body: RulePatch):
    svc = _svc(request)
    try:
        rule = None
        if body.weight is not None:
            rule = svc.set_rule_weight(rule_id, body.weight)
        if body.locked is not None:
            rule = svc.set_rule_locked(rule_id, body.locked)
        if body.status is not None:
            rule = svc.set_rule_status(rule_id, body.status)
        if rule is None:
            raise HTTPException(400, "没有需要更新的字段")
        return rule
    except KeyError as e:
        raise HTTPException(404, "规则不存在") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/candidates")
def list_candidates(request: Request, status: str | None = None, source: str | None = None):
    return {"candidates": _svc(request).list_candidates(status=status, source=source), "sources": list(SOURCES)}


@router.post("/candidates/{candidate_id}/evaluate", dependencies=[Depends(require_management)])
def evaluate_candidate(request: Request, candidate_id: str):
    try:
        return _svc(request).evaluate_candidate(candidate_id)
    except KeyError as e:
        raise HTTPException(404, "候选不存在") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/candidates/{candidate_id}/confirm", dependencies=[Depends(require_management)])
def confirm_candidate(request: Request, candidate_id: str):
    try:
        return _svc(request).confirm_candidate(candidate_id)
    except KeyError as e:
        raise HTTPException(404, "候选不存在") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/candidates/{candidate_id}/reject", dependencies=[Depends(require_management)])
def reject_candidate(request: Request, candidate_id: str):
    try:
        return _svc(request).reject_candidate(candidate_id)
    except KeyError as e:
        raise HTTPException(404, "候选不存在") from e


@router.post("/ai/draft")
async def ai_draft_candidate(body: AiTextIn):
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "请先粘贴策略描述")
    if len(text) > 4000:
        raise HTTPException(400, "描述过长（最多 4000 字）")
    source = body.source if body.source in ("面板录入", "对话转写") else "面板录入"
    from app.services.ai_provider import generate_ai_text

    try:
        raw = await generate_ai_text(rulebook_ai.build_messages(text), temperature=0.2, max_tokens=None)
    except Exception as e:
        raise HTTPException(400, f"AI 转写失败: {e}") from e
    try:
        rule = rulebook_ai.parse_and_normalize(raw, "ai_" + uuid.uuid4().hex[:8], source)
    except ValueError as e:
        raise HTTPException(400, f"AI 返回的规则不符合口径: {e}") from e
    return {"rule": rule, "source": source}


@router.post("/ai/submit", dependencies=[Depends(require_management)])
async def ai_submit_candidate(request: Request, body: AiTextIn):
    draft = await ai_draft_candidate(body)
    try:
        return _svc(request).submit_candidate({"rule": draft["rule"]}, source=draft["source"])
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/daily-pool")
def daily_pool(request: Request, date: str | None = Query(None), sort_by: str | None = Query(None),
               reason: str | None = Query(None)):
    data = get_daily(_svc(request).store, day=date, sort_by=sort_by, reason=reason)
    if data is None:
        return {"status": "empty", "message": "尚无每日清单，请先回补行情后点击「重算今日清单」", "not_in_pool": []}
    return data


@router.post("/daily-pool/rebuild", dependencies=[Depends(require_management)])
def rebuild_daily(request: Request, body: DailyIn | None = None):
    data_dir = request.app.state.repo.store.data_dir
    requested = body.date if body else None
    if requested:
        from app.rulebook.service import _parse_day
        from app.rulebook.streaming import list_trading_dates

        try:
            req_day = _parse_day(requested)
        except ValueError as e:
            raise HTTPException(400, "日期格式应为 YYYY-MM-DD") from e
        days = list_trading_dates(data_dir)
        if days and req_day != days[-1]:
            raise HTTPException(409, f"仅允许重算最新交易日（{days[-1]}），历史日期重结算会破坏模拟组合账本")
    try:
        result = run_daily(data_dir, as_of=requested)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    if result.get("status") == "no_data":
        raise HTTPException(409, result.get("message", "无本地行情数据"))
    return result


@router.get("/weight-versions")
def weight_versions(request: Request):
    return {"versions": _svc(request).list_versions()}


@router.post("/evolution/run", dependencies=[Depends(require_management)])
def evolution_run(request: Request, body: EvolutionIn | None = None):
    try:
        return _svc(request).run_evolution(trigger="manual", as_of=body.as_of if body else None)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e


@router.post("/weight-versions/{version_id}/rollback", dependencies=[Depends(require_management)])
def rollback(request: Request, version_id: str):
    try:
        return _svc(request).rollback_version(version_id)
    except KeyError as e:
        raise HTTPException(404, "权重版本不存在") from e


@router.get("/portfolio")
def portfolio(request: Request):
    return portfolio_report(_svc(request).store)


@router.get("/settings")
def get_settings(request: Request):
    return _svc(request).get_settings()


@router.put("/settings", dependencies=[Depends(require_management)])
def put_settings(request: Request, body: SettingsPatch):
    return _svc(request).update_settings(body.updates)


@router.get("/data/status")
def data_status(request: Request):
    svc = _svc(request)
    return {**svc.data_status(), "prepare_job": data_prep.job_status(svc.data_dir)}


@router.post("/data/prepare", dependencies=[Depends(require_management)])
def prepare_data(request: Request, body: PrepareIn | None = None):
    years = max(1, min(10, int(body.years if body else 5)))
    state = request.app.state
    repo = state.repo
    capset = getattr(state, "capabilities", None)
    if capset is None:
        from app.tickflow.policy import detect_capabilities

        capset = detect_capabilities()
    return data_prep.start_prepare(repo.store.data_dir, repo, capset, years=years)
