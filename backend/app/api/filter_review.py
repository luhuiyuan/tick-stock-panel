"""「过滤规则验证」页后端：L0 波段预计算 + 过滤规则放走机会统计。

三个接口：
- ``POST /rebuild``：后台重算全市场 L0 波段（显式触发，GET 只读）；
- ``GET /status``：重算任务状态 + 当前波段库 meta（as_of / 总段数）；
- ``GET /summary``：按研究区间与 N 日站稳口径，统计每条内置规则的
  保留/放走对比（涨波段=错过的机会，跌波段=躲过的下跌）。
"""

from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.services.wave_research import WaveResearch

router = APIRouter(prefix="/api/filter-review", tags=["filter-review"])

_services: dict[str, WaveResearch] = {}


def _service(request: Request) -> WaveResearch:
    data_dir = request.app.state.repo.store.data_dir
    key = str(data_dir)
    service = _services.get(key)
    if service is None:
        service = WaveResearch(data_dir)
        _services[key] = service
    return service


@router.post("/rebuild", status_code=202)
def rebuild(request: Request):
    """重算全市场 L0 波段（后台运行，用 /status 轮询）。"""
    try:
        return _service(request).start_rebuild()
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/status")
def status(request: Request, job: str = Query("", max_length=16)):
    """重算任务状态 + 波段库元信息（as_of / 总段数）。"""
    service = _service(request)
    record = None
    if job:
        try:
            record = service.status(job)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if record is None:
            raise HTTPException(404, "未找到重算任务")
    return {"job": record, "meta": service.meta()}


@router.get("/summary")
def summary(
    request: Request,
    date_from: date = Query(...),
    date_to: date = Query(...),
    n_days: int = Query(3, ge=1, le=30),
):
    """每条内置过滤规则放走多少机会 / 躲掉多少下跌（波段级统计，只读）。"""
    if date_from > date_to:
        raise HTTPException(400, "开始日期不能晚于结束日期")
    result: dict[str, Any] = _service(request).summary(
        date_from=date_from, date_to=date_to, n_days=n_days
    )
    if not result.get("computed"):
        raise HTTPException(409, "波段库还没算好，请先点「重算波段」")
    return result
