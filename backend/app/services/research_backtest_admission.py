"""Lightweight strategy research admission over the normal backtest queue.

No market panel is loaded during preflight: the plan freezes the normalized
backtest configuration, the strategy definition version and the workspace daily
data revisions. Execution reuses ``backtest_jobs`` (``mcp_research`` kind), which
reads enriched parquet / matrix cache exactly like the page strategy backtest.
Factor research stays on the legacy snapshot admission and never enters here.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from app.services.backtest_job_store import (
    MCP_RESEARCH_KIND,
    BacktestJobError,
    BacktestJobStore,
)
from app.services.research_discovery import MAX_SYMBOLS, StrategyBacktestRequest
from app.services.research_plan import EvaluationBudget

STRATEGY_PLAN_MODE = "strategy_backtest"
PLAN_TTL_SECONDS = 1800


def daily_revisions(data_dir: Path | str) -> dict[str, str]:
    from app.services.daily_health import ASSET_LABELS, revision

    root = Path(data_dir)
    return {asset: revision(root, asset) for asset in ASSET_LABELS}


def known_stock_symbols(data_dir: Path | str) -> set[str]:
    from app.repository import KlineRepository
    from app.repository.store import DataStore

    repo = KlineRepository(DataStore(Path(data_dir), defer_database=True))
    frame = repo.get_instruments_asset("stock")
    if frame.is_empty() or "symbol" not in frame.columns:
        return set()
    return {str(value) for value in frame["symbol"].to_list() if value}


def strategy_data_status(data_dir: Path | str) -> dict[str, Any]:
    from app.config import settings
    from app.repository import KlineRepository
    from app.repository.store import DataStore

    root = Path(data_dir)
    earliest: date | None = None
    latest: date | None = None
    symbols = 0
    try:
        repo = KlineRepository(DataStore(root, defer_database=True))
        earliest = repo.earliest_daily_date()
        latest = repo.latest_daily_date()
        frame = repo.get_instruments_asset("stock")
        if not frame.is_empty() and "symbol" in frame.columns:
            symbols = int(frame["symbol"].len())
    except Exception:  # noqa: BLE001 — status is advisory; derive what is available
        pass
    revisions = daily_revisions(root)
    return {
        "latest_trading_day": latest.isoformat() if latest else None,
        "earliest_trading_day": earliest.isoformat() if earliest else None,
        "stock_symbols": symbols,
        "data_revisions": revisions,
        "matrix_cache_enabled": bool(settings.backtest_matrix_disk_cache_enabled),
        "range_guard_max_days": 186 if settings.backtest_range_guard else None,
    }


@dataclass(frozen=True, slots=True)
class StrategyBacktestPlan:
    """Public plan projection plus a one-call evaluation budget."""

    _snapshot: dict[str, Any]
    budget: EvaluationBudget

    def snapshot(self) -> dict[str, Any]:
        return dict(self._snapshot)


def validate_backtest_params(domain: dict[str, Any], params: dict[str, Any]) -> None:
    """Validate page-style params: any declared parameter with a type/domain-valid value."""
    from fractions import Fraction
    from math import isfinite

    rows = domain.get("parameters") if isinstance(domain, dict) else None
    rows = rows if isinstance(rows, dict) else {}

    def type_ok(kind: str, value: Any) -> bool:
        if kind == "int":
            return type(value) is int and abs(value) <= 2**53 - 1
        if kind in {"float", "percent"}:
            return (type(value) is float and isfinite(value)) or type_ok("int", value)
        if kind == "bool":
            return type(value) is bool
        if kind == "select":
            return isinstance(value, str)
        return False

    for name, value in params.items():
        row = rows.get(name)
        if not row:
            raise ValueError(f"未知策略参数: {name}")
        kind = row.get("type", "float")
        if not type_ok(kind, value):
            raise ValueError(f"参数 {name} 类型错误，应为 {kind}")
        if "options" in row and value not in row["options"]:
            raise ValueError(f"参数 {name} 取值不在允许选项内")
        if kind in {"int", "float", "percent"} and all(
                key in row and row[key] is not None for key in ("min", "max", "step")):
            try:
                lo, hi, step = (Fraction(str(row[key])) for key in ("min", "max", "step"))
                number = Fraction(str(value))
            except (ValueError, ZeroDivisionError) as exc:
                raise ValueError(f"参数 {name} 取值域无效") from exc
            if not (lo <= number <= hi and (number - lo) % step == 0):
                raise ValueError(f"参数 {name} 超出允许范围")


class StrategyBacktestAdmission:
    """Preflight/submit boundary for strategy research on workspace data."""

    def __init__(
        self, store: BacktestJobStore, data_dir: Path | str, *,
        describe_strategy: Callable[[str], dict[str, Any]],
        data_status: Callable[[], dict[str, Any]] | None = None,
        revisions: Callable[[], dict[str, str]] | None = None,
        known_symbols: Callable[[], set[str]] | None = None,
    ) -> None:
        self.store = store
        self.data_dir = Path(data_dir)
        self.describe_strategy = describe_strategy
        self._data_status = data_status or (lambda: strategy_data_status(self.data_dir))
        self._revisions = revisions or (lambda: daily_revisions(self.data_dir))
        self._known_symbols = known_symbols or (lambda: known_stock_symbols(self.data_dir))

    def data_status(self) -> dict[str, Any]:
        return self._data_status()

    @staticmethod
    def _invalid(exc: ValidationError) -> ValueError:
        first = exc.errors()[0] if exc.errors() else {"loc": (), "msg": "invalid"}
        location = ".".join(str(part) for part in first.get("loc", ()))
        message = str(first.get("msg", "invalid"))
        return ValueError(f"策略回测请求不合法({location}): {message}" if location else f"策略回测请求不合法: {message}")

    def preflight(self, *, subject: str, request: dict[str, Any]) -> tuple[str, StrategyBacktestPlan]:
        if not subject.strip():
            raise ValueError("A research subject is required")
        try:
            body = StrategyBacktestRequest.model_validate(request)
        except ValidationError as exc:
            raise self._invalid(exc) from exc

        try:
            info = self.describe_strategy(body.strategy_id)
        except Exception as exc:  # noqa: BLE001 — unknown strategy is a request error
            raise ValueError(f"策略不存在或不可用: {body.strategy_id}") from exc
        domain = info.get("parameter_domain") or {}
        params = body.params or None
        if params:
            try:
                validate_backtest_params(domain, params)
            except ValueError as exc:
                raise ValueError(f"params 不合法: {exc}") from exc

        status = self._data_status()
        latest_raw = status.get("latest_trading_day")
        latest = date.fromisoformat(latest_raw) if latest_raw else None
        if latest is None:
            raise BacktestJobError("RESEARCH_UNAVAILABLE", "工作区日线数据尚未就绪")
        earliest_raw = status.get("earliest_trading_day")
        earliest = date.fromisoformat(earliest_raw) if earliest_raw else None
        if body.start > body.end:
            raise ValueError("开始日期不能晚于结束日期")
        if earliest is not None and body.start < earliest:
            raise ValueError(f"开始日期 {body.start.isoformat()} 早于最早可用交易日 {earliest.isoformat()}")
        if body.end > latest:
            raise ValueError(f"结束日期 {body.end.isoformat()} 晚于最新可用交易日 {latest.isoformat()}")
        max_days = status.get("range_guard_max_days")
        days = (body.end - body.start).days + 1
        if max_days and days > int(max_days):
            raise ValueError(f"回测区间最多支持 {int(max_days)} 天")

        symbols: list[str] | None = None
        if body.symbols is not None:
            if not body.symbols:
                raise ValueError("symbols 不能为空列表；全市场请省略该字段")
            cleaned = [str(item).strip() for item in body.symbols]
            if any(not item for item in cleaned):
                raise ValueError("symbols 含空标的")
            if len(set(cleaned)) != len(cleaned):
                raise ValueError("symbols 含重复标的")
            if len(cleaned) > MAX_SYMBOLS:
                raise ValueError(f"显式 symbols 最多 {MAX_SYMBOLS} 只；全市场请省略该字段")
            known = set(self._known_symbols())
            if known:
                unknown = sorted(set(cleaned) - known)
                if unknown:
                    raise ValueError(f"未知标的: {', '.join(unknown[:5])}")
            symbols = cleaned

        payload = body.model_dump(mode="json")
        payload["symbols"] = ",".join(symbols) if symbols is not None else None
        payload["params"] = params
        from fastapi import HTTPException

        from app.api.backtest_jobs import _build_strategy_config, _encode_config

        try:
            config, pinned = _build_strategy_config(payload)
            encoded = _encode_config("strategy", config)
        except HTTPException as exc:
            raise ValueError(str(exc.detail)) from exc
        except Exception as exc:  # noqa: BLE001 — surface config validation concisely
            raise ValueError(f"策略回测配置不合法: {exc}") from exc
        if pinned:
            raise ValueError("策略研究请求不支持快照回测")

        canonical = json.dumps(encoded, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=False, default=str).encode("utf-8")
        config_sha256 = sha256(canonical).hexdigest()
        revisions = self._revisions()
        created = datetime.now(UTC)
        expires = created + timedelta(seconds=PLAN_TTL_SECONDS)
        symbols_count = len(symbols) if symbols is not None else int(status.get("stock_symbols") or 0)
        public = {
            "mode": STRATEGY_PLAN_MODE,
            "request": body.model_dump(mode="json"),
            "strategy_id": body.strategy_id,
            "strategy_version": info.get("strategy_version"),
            "strategy_digest": info.get("strategy_version"),
            "start": body.start.isoformat(),
            "end": body.end.isoformat(),
            "symbols": symbols,
            "symbols_count": symbols_count,
            "params": encoded.get("params"),
            "config_sha256": config_sha256,
            "data_revisions": revisions,
            "expires_at": expires.isoformat(),
        }
        internal = {**public, "subject": subject, "config": encoded}
        plan_id = self.store.save_research_plan(subject, internal)
        budget = EvaluationBudget(1, 1, 0, 0, 0, 1)
        return plan_id, StrategyBacktestPlan(public, budget)

    def submit(self, *, subject: str, plan_id: str, idempotency_key: str) -> dict[str, Any]:
        if not subject.strip() or not idempotency_key.strip():
            raise ValueError("Research subject and idempotency key are required")
        key = self.store.research_request_key(subject, idempotency_key)
        existing = self.store.find_request(key)
        if existing is not None:
            if (existing["kind"] != MCP_RESEARCH_KIND
                    or existing["config"].get("plan_id") != plan_id):
                raise BacktestJobError("IDEMPOTENCY_CONFLICT", "幂等键已用于不同的研究计划")
            return existing
        snapshot = self.store.get_research_plan(subject, plan_id)
        if snapshot is None or snapshot.get("mode") != STRATEGY_PLAN_MODE:
            raise BacktestJobError("PLAN_NOT_FOUND", "研究计划不存在")
        expires_raw = snapshot.get("expires_at")
        try:
            expires = datetime.fromisoformat(str(expires_raw))
        except ValueError:
            expires = None
        if expires is None or datetime.now(UTC) > expires:
            raise BacktestJobError("PLAN_EXPIRED", "研究计划已过期，请重新预检")
        try:
            info = self.describe_strategy(snapshot["strategy_id"])
            current_version = info.get("strategy_version")
        except Exception as exc:  # noqa: BLE001 — strategy disappeared or broke
            raise BacktestJobError("PLAN_INPUT_DRIFT", "策略定义已变化，请重新预检") from exc
        if current_version != snapshot.get("strategy_digest"):
            raise BacktestJobError("PLAN_INPUT_DRIFT", "策略定义已变化，请重新预检")
        current_revisions = self._revisions()
        if current_revisions != snapshot.get("data_revisions"):
            raise BacktestJobError("PLAN_INPUT_DRIFT", "日线数据版本已变化，请重新预检")
        wrapper = {
            "mode": STRATEGY_PLAN_MODE,
            "subject": subject,
            "plan_id": plan_id,
            "config_sha256": snapshot.get("config_sha256"),
            "strategy_id": snapshot.get("strategy_id"),
            "strategy_digest": snapshot.get("strategy_digest"),
            "request": snapshot.get("request"),
            "backtest": snapshot.get("config"),
        }
        return self.store.create(
            request_key=key, kind=MCP_RESEARCH_KIND, config=wrapper,
            data_revisions=snapshot.get("data_revisions"),
        )
