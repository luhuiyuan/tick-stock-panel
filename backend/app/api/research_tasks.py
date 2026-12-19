"""Versioned, opt-in local research transport and panel routes."""
from collections.abc import Callable
from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from app.services.backtest_job_store import (
    AGENT_RESEARCH_KIND,
    PANEL_RESEARCH_SUBJECT,
    BacktestJobError,
    BacktestJobStore,
)
from app.services.research_access import ResearchTasks
from app.services.research_plan import ResearchPlanAdmission
from app.services.research_results import read_research_result_page


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"\S")


_STATUS = {
    "INVALID_CREDENTIAL": 401,
    "CLIENT_REQUIRED": 400,
    "STRATEGY_BUSY": 409,
    "STRATEGY_LOCKED": 409,
    "ALREADY_LOCKED": 409,
    "RESEARCH_FORBIDDEN": 403,
    "RESEARCH_NETWORK_DENIED": 403,
    "NOT_FOUND": 404,
    "PLAN_NOT_FOUND": 404,
    "PLAN_EXPIRED": 410,
    "IDEMPOTENCY_CONFLICT": 409,
    "PLAN_INPUT_DRIFT": 409,
    "RESEARCH_HOLDOUT_REUSE": 409,
    "RESULT_NOT_READY": 409,
    "RESEARCH_TASK_EXPIRED": 410,
    "INVALID_PAGE": 422,
    "RESEARCH_CALENDAR_UNVERIFIED": 422,
    "RESEARCH_DSL_INVALID": 422,
    "RESEARCH_MEMBERSHIP_UNVERIFIED": 422,
    "RESEARCH_DEPENDENCIES_UNVERIFIED": 422,
    "RESEARCH_RATE_LIMIT": 429,
    "RESEARCH_INPUT_RATE_LIMIT": 429,
    "RESULT_UNAVAILABLE": 503,
    "RESEARCH_UNAVAILABLE": 503,
    "RESEARCH_ADMISSION_BUSY": 503,
}


def invoke(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except BacktestJobError as exc:
        code = _STATUS.get(exc.code)
        if code is None:
            raise
        detail = {"code": exc.code, "message": str(exc)}
        if exc.missing:
            # Name the concrete gate so an external client can self-verify
            # instead of re-sending variants of the same request.
            detail["missing"] = list(exc.missing)
        raise HTTPException(code, detail=detail) from exc
    except ValueError as exc:
        raise HTTPException(422, detail={"code": "INVALID_RESEARCH_REQUEST", "message": str(exc)}) from exc


def make_research_router(tasks: ResearchTasks, client_ip: Callable[[Request], str | None]) -> APIRouter:
    bearer = HTTPBearer(auto_error=False)

    def credentials(request: Request, auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
        client = request.headers.get("x-research-client")
        return ((auth.credentials if auth else ""), client_ip(request),
                client.strip() if isinstance(client, str) and client.strip() else None)

    caller_dep = Annotated[tuple[str, str | None, str | None], Depends(credentials)]

    def authenticate(caller: caller_dep):
        token, source, _client = caller
        invoke(tasks.authenticate_transport, token, client_ip=source)

    router = APIRouter(prefix="/api/research/v1", dependencies=[Depends(authenticate)])
    page_offset = Annotated[int, Query(ge=0)]
    page_limit = Annotated[int, Query(ge=1, le=100)]

    @router.get("/capabilities")
    def capabilities(caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.capabilities, token, client_ip=source, client=client)

    @router.get("/evolution-guide")
    def evolution_guide(caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.evolution_guide, token, client_ip=source, client=client)

    @router.get("/data-status")
    def data_status(caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.data_status, token, client_ip=source, client=client)

    @router.get("/inputs")
    def list_inputs(caller: caller_dep, kind: Literal["strategy", "snapshot"],
                    offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        token, source, client = caller
        return invoke(tasks.list_inputs, token, kind=kind, offset=offset, limit=limit, client_ip=source, client=client)

    @router.get("/strategies/ranking")
    def strategy_ranking(
        caller: caller_dep, start: date | None = None, end: date | None = None,
        limit: int = Query(20, ge=1, le=100), ensure: bool = False,
        objective: str = "sharpe", exclude_studied: bool = False,
    ):
        token, source, client = caller
        return invoke(tasks.strategy_ranking, token, start=start, end=end, limit=limit,
                      ensure=ensure, objective=objective, exclude_studied=exclude_studied,
                      client_ip=source, client=client)

    @router.get("/strategies/{strategy_id}/parameters")
    def strategy_parameters(strategy_id: str, caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.strategy_parameters, token, strategy_id, client_ip=source, client=client)

    @router.post("/factor-inputs")
    def factor_inputs(caller: caller_dep, body: dict[str, Any]):
        token, source, client = caller
        return invoke(tasks.factor_inputs, token, pool_probe=body, client_ip=source, client=client)

    @router.post("/preflight")
    def preflight(body: dict[str, Any], caller: caller_dep):
        token, source, client = caller
        plan_id, plan = invoke(tasks.preflight, token, body, client_ip=source, client=client)
        return {"plan_id": plan_id, **plan.snapshot(), "evaluation_calls": plan.budget.total_calls}

    @router.post("/tasks", status_code=202)
    def submit(body: Submission, caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.submit, token, body.plan_id, body.idempotency_key,
                      client_ip=source, client=client)

    @router.post("/strategies/{strategy_id}/release")
    def release(strategy_id: str, caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.release, token, strategy_id, client_ip=source, client=client)

    @router.get("/tasks")
    def history(caller: caller_dep, offset: page_offset = 0, limit: page_limit = 50,
                strategy_id: str | None = None):
        token, source, client = caller
        items, total = invoke(tasks.history, token, client_ip=source, offset=offset, limit=limit,
                              strategy_id=strategy_id, client=client)
        return {"items": items, "total": total}

    @router.get("/tasks/{job_id}")
    def status(job_id: str, caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.status, token, job_id, client_ip=source, client=client)

    @router.get("/tasks/{job_id}/result")
    def result(job_id: str, caller: caller_dep, section: str = "summary",
               offset: page_offset = 0, limit: int = Query(50, ge=1, le=1000)):
        token, source, client = caller
        return invoke(tasks.result, token, job_id, client_ip=source, section=section,
                      offset=offset, limit=limit, client=client)

    @router.post("/tasks/{job_id}/cancel")
    def cancel(job_id: str, caller: caller_dep):
        token, source, client = caller
        return {"accepted": invoke(tasks.cancel, token, job_id, client_ip=source, client=client)}

    # ── 过滤规则扩展（只读 + 提交候选；生命周期操作统一拒绝） ──
    @router.get("/rulebook/overview")
    def rulebook_overview(caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.rulebook_overview, token, client_ip=source, client=client)

    @router.get("/rulebook/fields")
    def rulebook_fields(caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.rulebook_fields, token, client_ip=source, client=client)

    @router.get("/rulebook/signals")
    def rulebook_signals(caller: caller_dep, include_archived: bool = False):
        token, source, client = caller
        return invoke(tasks.rulebook_signals, token, include_archived=include_archived,
                      client_ip=source, client=client)

    @router.get("/rulebook/rules")
    def rulebook_rules(caller: caller_dep, status: str | None = None, include_legacy: bool = False):
        token, source, client = caller
        return invoke(tasks.rulebook_rules, token, status=status, include_legacy=include_legacy,
                      client_ip=source, client=client)

    @router.get("/rulebook/rules/{rule_id}/evaluations")
    def rulebook_evaluations(rule_id: str, caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.rulebook_evaluations, token, rule_id, client_ip=source, client=client)

    @router.get("/rulebook/candidates")
    def rulebook_candidates(caller: caller_dep, status: str | None = None,
                            source_filter: str | None = Query(None, alias="source")):
        token, source, client = caller
        return invoke(tasks.rulebook_candidates, token, status=status, source=source_filter,
                      client_ip=source, client=client)

    @router.post("/rulebook/candidates")
    def rulebook_submit_candidate(body: dict[str, Any], caller: caller_dep):
        token, source, client = caller
        signal_id = body.get("signal_id")
        if not signal_id and isinstance(body.get("rule"), dict):
            signal_id = body["rule"].get("signal_id")
        return invoke(tasks.rulebook_submit_candidate, token, signal_id, client_ip=source, client=client)

    @router.get("/rulebook/candidates/{candidate_id}")
    def rulebook_candidate(candidate_id: str, caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.rulebook_candidate, token, candidate_id, client_ip=source, client=client)

    @router.get("/rulebook/daily")
    def rulebook_daily(caller: caller_dep, date: str | None = None, sort_by: str | None = None,
                       reason: str | None = None, symbol: str | None = None):
        token, source, client = caller
        return invoke(tasks.rulebook_daily, token, date=date, sort_by=sort_by, reason=reason,
                      symbol=symbol, client_ip=source, client=client)

    @router.get("/rulebook/daily-trend")
    def rulebook_daily_trend(caller: caller_dep, limit: int = Query(120, ge=1, le=500)):
        token, source, client = caller
        return invoke(tasks.rulebook_daily_trend, token, limit=limit, client_ip=source, client=client)

    # 以下 MCP 生命周期操作明确拒绝：只能由用户在面板确认/启停/移除，信号定义只能在信号库修改。
    @router.post("/rulebook/rules/{rule_id}/enable")
    def rulebook_enable_rejected(rule_id: str, caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.rulebook_forbidden_operation, token, "启用", client_ip=source, client=client)

    @router.post("/rulebook/rules/{rule_id}/confirm")
    def rulebook_confirm_rejected(rule_id: str, caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.rulebook_forbidden_operation, token, "确认", client_ip=source, client=client)

    @router.post("/rulebook/rules/{rule_id}/disable")
    def rulebook_disable_rejected(rule_id: str, caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.rulebook_forbidden_operation, token, "停用", client_ip=source, client=client)

    @router.delete("/rulebook/rules/{rule_id}")
    def rulebook_remove_rejected(rule_id: str, caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.rulebook_forbidden_operation, token, "移除", client_ip=source, client=client)

    @router.put("/rulebook/signals/{signal_id}")
    def rulebook_modify_signal_rejected(signal_id: str, caller: caller_dep):
        token, source, client = caller
        return invoke(tasks.rulebook_forbidden_operation, token, "修改信号定义",
                      client_ip=source, client=client)

    return router


def make_panel_research_router(
    store: BacktestJobStore, *, valid_session: Callable[[Request], bool],
    allow_cancel: Callable[[Request], bool],
    allow_submit: Callable[[Request], bool] | None = None,
    admission: ResearchPlanAdmission | None = None,
    runner_ready: Callable[[], bool] = lambda: False,
    describe_strategy: Callable | None = None,
) -> APIRouter:
    """Unmounted panel routes; host supplies session and CSRF-aware write checks."""
    router = APIRouter(prefix="/api/panel/research/v1")

    def require_session(request: Request) -> None:
        if request.headers.get("authorization") or not valid_session(request):
            raise HTTPException(401, detail={"code": "PANEL_SESSION_REQUIRED"})

    def get_job(job_id: str):
        row = store.get(job_id)
        if not row or row["kind"] != AGENT_RESEARCH_KIND:
            raise HTTPException(404, detail={"code": "NOT_FOUND"})
        return row

    def can_submit():
        return admission is not None and allow_submit is not None and runner_ready()

    def require_submit(request: Request):
        if allow_submit is not None and not allow_submit(request):
            raise HTTPException(403, detail={"code": "PANEL_SUBMIT_FORBIDDEN"})
        if not can_submit():
            raise HTTPException(503, detail={"code": "RESEARCH_UNAVAILABLE"})

    def project(row):
        config = row["config"]
        inputs = config.get("request", {}).get("request", {})
        return {**ResearchTasks._status(row),
                "source": "panel" if config["subject"] == PANEL_RESEARCH_SUBJECT else "external",
                "category": "strategy" if inputs.get("strategy_id") else "factor",
                **({"candidate_method": "explicit" if "candidates" in inputs else inputs.get("search_method")}
                   if inputs.get("strategy_id") else {}),
                **{k: inputs[k] for k in ("strategy_id", "factor_ids", "factor_mode", "start", "end") if k in inputs}}

    @router.get("/capabilities", dependencies=[Depends(require_session)])
    def capabilities(request: Request):
        return {"submission_enabled": can_submit(), "cancel_enabled": allow_cancel(request)}

    @router.get("/strategies/{strategy_id}/parameters", dependencies=[Depends(require_session)])
    def parameters(strategy_id: str):
        if not can_submit() or describe_strategy is None:
            raise HTTPException(503, detail={"code": "RESEARCH_UNAVAILABLE"})
        return invoke(describe_strategy, strategy_id)

    @router.post("/preflight", dependencies=[Depends(require_session), Depends(require_submit)])
    def preflight(body: dict[str, Any]):
        settings = body.get("factor_exploration")
        if isinstance(settings, dict) and "drafts" in settings:
            raise HTTPException(422, detail={"code": "PANEL_DSL_NOT_ALLOWED"})
        plan_id, plan = invoke(admission.preflight, subject=PANEL_RESEARCH_SUBJECT, request=body)
        return {"plan_id": plan_id, **plan.snapshot(), "evaluation_calls": plan.budget.total_calls}

    @router.post("/tasks", status_code=202, dependencies=[Depends(require_session), Depends(require_submit)])
    def submit(body: Submission):
        return project(invoke(admission.submit, subject=PANEL_RESEARCH_SUBJECT,
                              plan_id=body.plan_id, idempotency_key=body.idempotency_key))

    @router.get("/tasks", dependencies=[Depends(require_session)])
    def history(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
                source: Literal["panel", "external"] | None = None,
                category: Literal["strategy", "factor"] | None = None,
                status: Literal["queued", "running", "cancelling", "succeeded", "failed", "cancelled", "interrupted"] | None = None):
        rows, total = store.list_page(kind=AGENT_RESEARCH_KIND, include_agent_research=True,
                                      research_source=source, research_category=category,
                                      status=status, offset=offset, limit=limit)
        return {"items": [project(row) for row in rows], "total": total}

    @router.get("/tasks/{job_id}", dependencies=[Depends(require_session)])
    def status(job_id: str):
        return project(get_job(job_id))

    @router.get("/tasks/{job_id}/result", dependencies=[Depends(require_session)])
    def result(job_id: str, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        row = get_job(job_id)
        result = invoke(read_research_result_page, store, subject=row["config"]["subject"],
                        job_id=job_id, offset=offset, limit=limit)
        # Display external DSL only from the original public request, never the internal execution payload.
        inputs = row["config"].get("request", {}).get("request", {})
        drafts = (inputs.get("factor_exploration") or {}).get("drafts", {})
        return {**result, "drafts": drafts}

    @router.post("/tasks/{job_id}/cancel", dependencies=[Depends(require_session)])
    def cancel(job_id: str, request: Request):
        if not allow_cancel(request):
            raise HTTPException(403, detail={"code": "PANEL_CANCEL_FORBIDDEN"})
        return {"accepted": invoke(store.cancel_research_as_admin, job_id)}

    return router
