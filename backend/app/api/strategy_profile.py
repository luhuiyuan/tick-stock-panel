"""策略表现档案 API — 按策略聚合的历次回测摘要, 供列表卡片与详情抽屉展示。

只读为主: 指标由回测/job 回写进入档案, 端点不提供手工录入指标。
rebuild 从 backtest_jobs 结果库重新聚合 (迁移/修复用)。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from app.config import settings
from app.services import strategy_pool, strategy_profile

router = APIRouter(prefix="/api/strategy-profiles", tags=["strategy-profiles"])


def _engine_meta(request: Request) -> dict[str, dict]:
    engine = getattr(request.app.state, "strategy_engine", None)
    if engine is None:
        return {}
    try:
        return {m["id"]: m for m in engine.list_strategies(include_research=True)}
    except Exception:  # noqa: BLE001 — 引擎瞬时不可用时档案仍可只读展示
        return {}


def _empty_summary() -> dict:
    return {
        "n_runs": 0, "n_success": 0, "n_trades_total": 0,
        "last": None, "last_job_id": None, "last_status": None,
        "best_sharpe": None, "best_return": None, "first_at": None, "last_at": None,
        "sample_sufficient": False,
    }


def _list_item(sid: str, meta: dict, prof: dict | None, lib: dict) -> dict:
    summary = (prof or {}).get("summary") or _empty_summary()
    return {
        "strategy_id": sid,
        "name": meta.get("name") or sid,
        "description": meta.get("description") or "",
        "source": meta.get("source"),
        "timeframes": meta.get("timeframes", ["1d"]),
        "execution_available": meta.get("execution_available", True),
        "execution_unavailable_reason": meta.get("execution_unavailable_reason"),
        "archived": lib.get("archived", False),
        "group": lib.get("group"),
        "has_profile": prof is not None,
        "summary": summary,
        "note": (prof or {}).get("note", ""),
        "tags": (prof or {}).get("tags", []),
    }


@router.get("")
def list_profiles(request: Request) -> dict:
    profiles = strategy_profile.list_profiles()
    metas = _engine_meta(request)
    library = strategy_pool.library_metadata(settings.data_dir)
    items = [
        _list_item(sid, metas.get(sid, {}), profiles.get(sid), library.get(sid, {}))
        for sid in sorted(set(metas) | set(profiles))
    ]
    return {"items": items}


@router.get("/{strategy_id}")
def get_profile(strategy_id: str, request: Request) -> dict:
    metas = _engine_meta(request)
    library = strategy_pool.library_metadata(settings.data_dir)
    prof = strategy_profile.get_profile(strategy_id)
    if not metas.get(strategy_id) and prof is None:
        raise HTTPException(404, "策略不存在")
    item = _list_item(strategy_id, metas.get(strategy_id, {}), prof, library.get(strategy_id, {}))
    return {**item, "profile": prof}


@router.get("/{strategy_id}/runs/{job_id}")
def get_run(strategy_id: str, job_id: str, request: Request) -> dict:
    prof = strategy_profile.get_profile(strategy_id)
    if prof is None:
        raise HTTPException(404, "策略档案不存在")
    run = next((r for r in prof["runs"] if r["job_id"] == job_id), None)
    if run is None:
        raise HTTPException(404, "回测记录不存在")
    return {"strategy_id": strategy_id, "run": run}


@router.post("/rebuild")
def rebuild(request: Request) -> dict:
    """从 backtest_jobs 结果库重建档案 (覆盖现有档案快照, 不动 jobs 明细)。"""
    from app.api import backtest_jobs

    store = backtest_jobs.get_store()
    jobs = store.list(limit=500)
    strategy_profile.replace_all({})
    rebuilt = 0
    for job in jobs:
        config = job.get("config") or {}
        sid = config.get("strategy_id")
        if not isinstance(sid, str) or not sid:
            continue
        before = len(strategy_profile.list_profiles())
        strategy_profile.record_job(job)
        if len(strategy_profile.list_profiles()) > before:
            rebuilt += 1
    return {"rebuilt": rebuilt, "runs": sum(
        len(p.get("runs", [])) for p in strategy_profile.list_profiles().values()
    )}
