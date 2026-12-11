"""Internal, subject-scoped access to published research archives."""
from typing import Any

from app.services.backtest_job_store import AGENT_RESEARCH_KIND, BacktestJobError, BacktestJobStore


def read_research_result_page(
    store: BacktestJobStore, *, subject: str, job_id: str, offset: int = 0, limit: int = 50,
) -> dict[str, Any]:
    """The caller resolves the authenticated subject; request input is not identity."""
    if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 100:
        raise BacktestJobError("INVALID_PAGE", "分页偏移必须非负，页大小须为 1 至 100")

    job = store.get(job_id)
    if not job or job["kind"] != AGENT_RESEARCH_KIND or job["config"]["subject"] != subject:
        raise BacktestJobError("NOT_FOUND", "研究任务不存在")
    if job["state"] != "succeeded" or not job["result_path"]:
        raise BacktestJobError("RESULT_NOT_READY", "研究结果尚未发布")

    archive = store.read_result(job_id)
    if not isinstance(archive, dict) or not isinstance(archive.get("items"), list) or not archive.get("result_id"):
        raise BacktestJobError("RESULT_UNAVAILABLE", "已发布的研究结果归档不可读")
    items = archive["items"]
    return {
        "job_id": job_id,
        "result_id": archive["result_id"],
        "items": items[offset:offset + limit],
        "total": len(items),
        "next_offset": offset + limit if offset + limit < len(items) else None,
    }
