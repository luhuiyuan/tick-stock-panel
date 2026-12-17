"""Internal, subject-scoped access to published research archives."""
import re
from typing import Any

from app.services.backtest_job_store import AGENT_RESEARCH_KIND, BacktestJobError, BacktestJobStore

_FAILURE_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/)(?:[^\s:;,'\"\uff0c\u3002\uff1b]+[/\\])+[^\s:;,'\"\uff0c\u3002\uff1b]*")
_FAILURE_LIMIT = 300


def public_failure_detail(error: Any) -> str | None:
    """Bounded, path-free failure summary safe to expose to research callers."""
    if not error:
        return None
    text = " ".join(str(error).split())
    text = _FAILURE_PATH_RE.sub("[内部路径]", text)
    if len(text) > _FAILURE_LIMIT:
        text = text[: _FAILURE_LIMIT - 1] + "\u2026"
    return text or None


def strategy_failure_stop_reason(error: Any) -> str:
    raw = str(error or "")
    return "PLAN_INPUT_DRIFT" if ("\u65e5K" in raw or "\u6570\u636e\u5df2\u4fee\u6b63" in raw) else "RESEARCH_EXECUTION_FAILED"


def read_research_result_page(
    store: BacktestJobStore, *, subject: str, job_id: str, offset: int = 0, limit: int = 50,
) -> dict[str, Any]:
    """The caller resolves the authenticated subject; request input is not identity."""
    if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 100:
        raise BacktestJobError("INVALID_PAGE", "分页偏移必须非负，limit 须为 1 至 100")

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


STRATEGY_RESULT_SECTIONS = ("summary", "equity", "trades", "per_symbol", "candidates", "validation")
_SECTION_LIMITS = {
    "summary": 1000, "equity": 1000, "trades": 500, "per_symbol": 500,
    "candidates": 1000, "validation": 1000,
}
_SUMMARY_STAT_KEYS = (
    "total_return", "annual_return", "sharpe", "max_drawdown", "win_rate",
    "n_trades", "n_days", "sortino", "calmar", "profit_factor",
)
_EVIDENCE_KEYS = (
    "run_id", "created_at", "config_sha256", "strategy", "data",
    "lookahead", "reproducibility_sha256", "limitations",
)


def read_strategy_research_result(
    store: BacktestJobStore, *, subject: str, job_id: str,
    section: str = "summary", offset: int = 0, limit: int = 50,
) -> dict[str, Any]:
    """Subject-scoped, sectioned reading of a strategy backtest result archive."""
    from app.services.backtest_job_store import MCP_RESEARCH_KIND

    if section not in STRATEGY_RESULT_SECTIONS:
        raise ValueError(
            "无效的结果分区，请使用 summary / equity / trades / per_symbol / candidates / validation"
        )
    if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= _SECTION_LIMITS[section]:
        raise BacktestJobError("INVALID_PAGE", "分页偏移必须非负，limit 超出该分区上限")
    job = store.get(job_id)
    if not job or job["kind"] != MCP_RESEARCH_KIND or (job["config"] or {}).get("subject") != subject:
        raise BacktestJobError("NOT_FOUND", "研究任务不存在")
    if job["state"] == "failed":
        return {
            "job_id": job_id,
            "section": section,
            "state": "failed",
            "stop_reason": strategy_failure_stop_reason(job.get("error")),
            "error": public_failure_detail(job.get("error")),
        }
    if job["state"] != "succeeded" or not job.get("result_path"):
        raise BacktestJobError("RESULT_NOT_READY", "研究结果尚未发布")
    archive = store.read_result(job_id)
    if not isinstance(archive, dict):
        raise BacktestJobError("RESULT_UNAVAILABLE", "已发布的研究结果归档不可读")
    if section == "summary":
        stats = archive.get("stats") if isinstance(archive.get("stats"), dict) else {}
        metrics = {key: stats.get(key) for key in _SUMMARY_STAT_KEYS if key in stats}
        if archive.get("elapsed_ms") is not None:
            metrics["elapsed_ms"] = archive["elapsed_ms"]
        evidence = archive.get("evidence") if isinstance(archive.get("evidence"), dict) else {}
        public_evidence = {key: evidence[key] for key in _EVIDENCE_KEYS if key in evidence}
        payload = {
            "job_id": job_id,
            "section": "summary",
            "metrics": metrics,
            "config": archive.get("config"),
            "strategy_info": archive.get("strategy_info"),
            "data_revisions": job.get("data_revisions") or {},
            "evidence": public_evidence,
        }
        if archive.get("batch"):
            payload.update({
                "batch": True,
                "objective": archive.get("objective"),
                "candidates_count": len(archive.get("candidates") or []),
                "baseline": archive.get("baseline"),
                "recommendation": archive.get("recommendation"),
                "validation_summary": archive.get("validation_summary"),
            })
        return payload
    if section in ("candidates", "validation"):
        items = archive.get(section) if isinstance(archive.get(section), list) else []
        total = len(items)
        return {
            "job_id": job_id,
            "section": section,
            "items": items[offset:offset + limit],
            "total": total,
            "next_offset": offset + limit if offset + limit < total else None,
        }
    if section == "equity":
        drawdown = {
            item.get("date"): item.get("value")
            for item in (archive.get("drawdown_curve") or [])
            if isinstance(item, dict)
        }
        items = [
            {
                "date": item.get("date"),
                "value": item.get("value"),
                "drawdown": drawdown.get(item.get("date")),
                "positions": item.get("positions"),
            }
            for item in (archive.get("equity_curve") or [])
            if isinstance(item, dict)
        ]
    elif section == "trades":
        fields = ("symbol", "entry_date", "exit_date", "entry_price", "exit_price",
                  "pnl_pct", "duration", "exit_reason", "pnl_amount")
        items = [
            {key: item.get(key) for key in fields}
            for item in (archive.get("trades") or [])
            if isinstance(item, dict)
        ]
    else:
        fields = ("symbol", "n_trades", "total_return", "win_rate", "best", "worst")
        items = [
            {key: item.get(key) for key in fields}
            for item in (archive.get("per_symbol_stats") or [])
            if isinstance(item, dict)
        ]
    total = len(items)
    return {
        "job_id": job_id,
        "section": section,
        "items": items[offset:offset + limit],
        "total": total,
        "next_offset": offset + limit if offset + limit < total else None,
    }
