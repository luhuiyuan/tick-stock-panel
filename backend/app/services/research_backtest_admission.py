"""Lightweight strategy research admission over the normal backtest queue.

No market panel is loaded during preflight: the plan freezes the normalized
backtest configuration, the strategy definition version and the workspace daily
data revisions. Execution reuses ``backtest_jobs`` (``mcp_research`` kind), which
reads enriched parquet / matrix cache exactly like the page strategy backtest.
Factor research stays on the legacy snapshot admission and never enters here.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Iterable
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
from app.services.research_discovery import (
    MAX_CANDIDATES, MAX_SYMBOLS, OBJECTIVE_METRICS, StrategyBacktestRequest,
)
from app.services.research_plan import EvaluationBudget
from app.services.research_strategy_baselines import (
    MIN_SAMPLE_TRADES, baseline_key, load_baselines,
)

STRATEGY_PLAN_MODE = "strategy_backtest"
PLAN_TTL_SECONDS = 1800
DEFAULT_RANKING_DAYS = 365
DEFAULT_OBJECTIVE = "sharpe"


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
        list_strategies: Callable[[], Iterable[dict[str, Any]]] | None = None,
    ) -> None:
        self.store = store
        self.data_dir = Path(data_dir)
        self.describe_strategy = describe_strategy
        self.list_strategies = list_strategies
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
        defaults = info.get("research_default_overrides") or {}
        caller_overrides = dict(body.overrides) if isinstance(body.overrides, dict) else {}
        effective_overrides = (
            {**defaults, **caller_overrides} if (defaults or caller_overrides) else None
        )
        from app.backtest.engine import (
            COOLDOWN_BACKTEST_BLOCK_REASON, loss_cooldown_enabled,
        )
        effective = effective_overrides or {}
        if loss_cooldown_enabled(
            effective.get("cooldown_loss_streak", info.get("cooldown_loss_streak")),
            effective.get("cooldown_days", info.get("cooldown_days")),
        ):
            raise ValueError(f"策略当前不可回测: {COOLDOWN_BACKTEST_BLOCK_REASON}")
        block_reason = info.get("backtest_block_reason")
        if block_reason:
            raise ValueError(f"策略当前不可回测: {block_reason}")
        domain = info.get("parameter_domain") or {}
        params = body.params or None
        if params:
            try:
                validate_backtest_params(domain, params)
            except ValueError as exc:
                raise ValueError(f"params 不合法: {exc}") from exc
        if body.candidates is not None:
            seen: set[str] = set()
            for index, candidate in enumerate(body.candidates):
                try:
                    validate_backtest_params(domain, candidate)
                except ValueError as exc:
                    raise ValueError(f"candidates[{index}] 不合法: {exc}") from exc
                key = json.dumps(candidate, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                if key in seen:
                    raise ValueError(f"candidates[{index}] 与前面的候选重复")
                seen.add(key)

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
        if body.validation is not None:
            val = body.validation
            if val.start > val.end:
                raise ValueError("复核区间开始日期不能晚于结束日期")
            if earliest is not None and val.start < earliest:
                raise ValueError(f"复核区间开始日期 {val.start.isoformat()} 早于最早可用交易日 {earliest.isoformat()}")
            if val.end > latest:
                raise ValueError(f"复核区间结束日期 {val.end.isoformat()} 晚于最新可用交易日 {latest.isoformat()}")
            val_days = (val.end - val.start).days + 1
            if max_days and val_days > int(max_days):
                raise ValueError(f"复核区间最多支持 {int(max_days)} 天")
            if not (val.end < body.start or val.start > body.end):
                raise ValueError("复核区间不能与主区间重叠")
            candidate_count = len(body.candidates or ())
            if val.top_k > candidate_count:
                raise ValueError(f"validation.top_k 不能超过候选数量 {candidate_count}")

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

        from fastapi import HTTPException

        from app.api.backtest_jobs import _build_strategy_config, _encode_config

        public_request = {**body.model_dump(mode="json"), "overrides": effective_overrides}
        payload = dict(public_request)
        payload["symbols"] = ",".join(symbols) if symbols is not None else None
        payload["params"] = params

        def encode(candidate_params: dict[str, Any] | None) -> dict[str, Any]:
            candidate_payload = {**payload, "params": candidate_params}
            try:
                config, pinned = _build_strategy_config(candidate_payload)
                encoded_config = _encode_config("strategy", config)
            except HTTPException as exc:
                raise ValueError(str(exc.detail)) from exc
            except Exception as exc:  # noqa: BLE001 — surface config validation concisely
                raise ValueError(f"策略回测配置不合法: {exc}") from exc
            if pinned:
                raise ValueError("策略研究请求不支持快照回测")
            return encoded_config

        revisions = self._revisions()
        created = datetime.now(UTC)
        expires = created + timedelta(seconds=PLAN_TTL_SECONDS)
        symbols_count = len(symbols) if symbols is not None else int(status.get("stock_symbols") or 0)

        if body.candidates is None:
            encoded = encode(params)
            canonical = json.dumps(encoded, sort_keys=True, separators=(",", ":"),
                                   ensure_ascii=False, default=str).encode("utf-8")
            config_sha256 = sha256(canonical).hexdigest()
            public = {
                "mode": STRATEGY_PLAN_MODE,
                "request": public_request,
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
            internal = {**public, "subject": subject, "config": encoded, "evaluation_calls": 1}
            plan_id = self.store.save_research_plan(subject, internal)
            budget = EvaluationBudget(1, 1, 0, 0, 0, 1)
            return plan_id, StrategyBacktestPlan(public, budget)

        entries: list[dict[str, Any]] = []
        if body.include_baseline:
            entries.append({"params": None, "is_baseline": True, "config": encode(None)})
        for candidate in body.candidates:
            entries.append({"params": dict(candidate), "is_baseline": False, "config": encode(candidate)})
        validation = body.validation.model_dump(mode="json") if body.validation is not None else None
        canonical = json.dumps({
            "mode": "strategy_batch", "objective": body.objective, "validation": validation,
            "entries": entries,
        }, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
        config_sha256 = sha256(canonical).hexdigest()
        public = {
            "mode": STRATEGY_PLAN_MODE,
            "request": public_request,
            "strategy_id": body.strategy_id,
            "strategy_version": info.get("strategy_version"),
            "strategy_digest": info.get("strategy_version"),
            "start": body.start.isoformat(),
            "end": body.end.isoformat(),
            "symbols": symbols,
            "symbols_count": symbols_count,
            "params": None,
            "candidates": [
                {"params": entry["params"], "is_baseline": entry["is_baseline"]} for entry in entries
            ],
            "include_baseline": body.include_baseline,
            "objective": body.objective,
            "validation": validation,
            "config_sha256": config_sha256,
            "data_revisions": revisions,
            "expires_at": expires.isoformat(),
        }
        final_calls = (body.validation.top_k + (1 if body.include_baseline else 0)) if body.validation else 0
        total_calls = len(entries) + final_calls
        budget = EvaluationBudget(len(entries), 1, 0, final_calls, 0, total_calls)
        internal = {
            **public, "subject": subject, "config": entries[0]["config"],
            "batch": {"entries": entries, "objective": body.objective, "validation": validation},
            "evaluation_calls": budget.total_calls,
        }
        plan_id = self.store.save_research_plan(subject, internal)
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
            "evaluation_calls": int(snapshot.get("evaluation_calls") or 1),
        }
        if snapshot.get("batch") is not None:
            wrapper["batch"] = snapshot["batch"]
        return self.store.create(
            request_key=key, kind=MCP_RESEARCH_KIND, config=wrapper,
            data_revisions=snapshot.get("data_revisions"),
        )

    def _resolve_ranking_window(self, status: dict[str, Any], start: Any, end: Any) -> tuple[date, date]:
        latest_raw = status.get("latest_trading_day")
        latest = date.fromisoformat(latest_raw) if latest_raw else None
        if latest is None:
            raise BacktestJobError("RESEARCH_UNAVAILABLE", "工作区日线数据尚未就绪")
        earliest_raw = status.get("earliest_trading_day")
        earliest = date.fromisoformat(earliest_raw) if earliest_raw else None

        def parse(value: Any, label: str) -> date | None:
            if value is None or value == "":
                return None
            if isinstance(value, date):
                return value
            try:
                return date.fromisoformat(str(value))
            except ValueError as exc:
                raise ValueError(f"{label}格式错误: {value}") from exc

        explicit_start = parse(start, "开始日期")
        end_date = parse(end, "结束日期") or latest
        guard = status.get("range_guard_max_days")
        days = min(DEFAULT_RANKING_DAYS, int(guard)) if guard else DEFAULT_RANKING_DAYS
        start_date = explicit_start or (end_date - timedelta(days=days - 1))
        if explicit_start is None and earliest is not None and start_date < earliest:
            start_date = earliest
        if start_date > end_date:
            raise ValueError("开始日期不能晚于结束日期")
        if earliest is not None and start_date < earliest:
            raise ValueError(f"开始日期 {start_date.isoformat()} 早于最早可用交易日 {earliest.isoformat()}")
        if end_date > latest:
            raise ValueError(f"结束日期 {end_date.isoformat()} 晚于最新可用交易日 {latest.isoformat()}")
        if guard and (end_date - start_date).days + 1 > int(guard):
            raise ValueError(f"排名区间最多支持 {int(guard)} 天")
        return start_date, end_date

    def _record_baseline_from_job(self, job: dict[str, Any]) -> bool:
        from app.services.research_strategy_baselines import metrics_from_stats, record_baseline

        cfg = job.get("config") or {}
        request = cfg.get("request") or {}
        if not isinstance(request, dict) or request.get("symbols") is not None:
            return False
        start, end = request.get("start"), request.get("end")
        if not start or not end:
            return False
        result = self.store.read_result(job["id"])
        if not isinstance(result, dict):
            return False
        if cfg.get("batch"):
            entry_has_baseline = any(
                entry.get("is_baseline") for entry in (cfg.get("batch") or {}).get("entries") or []
            )
            if not entry_has_baseline:
                return False
            row = next((
                item for item in result.get("candidates") or []
                if item.get("is_baseline") and item.get("status") == "succeeded"
            ), None)
            if not row:
                return False
            metrics = row.get("metrics") or {}
            params = row.get("params") or {}
        else:
            if request.get("params"):
                return False
            metrics = metrics_from_stats(result.get("stats"))
            if not metrics:
                return False
            params = {}
        record_baseline(
            self.data_dir, strategy_id=cfg.get("strategy_id"), start=str(start), end=str(end),
            metrics=metrics, params=params, job_id=job["id"],
            data_revisions=job.get("data_revisions") or {},
            strategy_digest=cfg.get("strategy_digest"),
        )
        return True

    def _ensure_baseline_job(
        self, *, subject: str, strategy_id: str, start: date, end: date,
    ) -> dict[str, Any]:
        seed = f"{subject}|{strategy_id}|{start.isoformat()}|{end.isoformat()}|all"
        stable = "baseline-" + sha256(seed.encode("utf-8")).hexdigest()[:40]

        def lookup(idempotency_key: str):
            return self.store.find_request(self.store.research_request_key(subject, idempotency_key))

        def inspect(job: dict[str, Any]) -> dict[str, Any] | None:
            if job.get("kind") != MCP_RESEARCH_KIND:
                return None
            if job.get("state") == "succeeded":
                if self._record_baseline_from_job(job):
                    return {"strategy_id": strategy_id, "recorded": True}
                return None
            if job.get("state") in {"queued", "running", "cancelling"}:
                return {"strategy_id": strategy_id, "job_id": job["id"], "state": job["state"]}
            return {"strategy_id": strategy_id, "job_id": job["id"], "state": job["state"]}

        existing = lookup(stable)
        idempotency_key = stable
        if existing is not None:
            inspected = inspect(existing)
            if inspected is not None and inspected.get("recorded"):
                return inspected
            if inspected is not None and inspected.get("state") in {"queued", "running", "cancelling"}:
                return inspected
            idempotency_key = stable + "-" + sha256(str(existing["id"]).encode("utf-8")).hexdigest()[:12]
            retry_existing = lookup(idempotency_key)
            if retry_existing is not None:
                retry_inspected = inspect(retry_existing)
                if retry_inspected is not None:
                    return retry_inspected
        plan_id, _plan = self.preflight(
            subject=subject,
            request={"strategy_id": strategy_id, "start": start.isoformat(), "end": end.isoformat()},
        )
        job = self.submit(subject=subject, plan_id=plan_id, idempotency_key=idempotency_key)
        return {"strategy_id": strategy_id, "job_id": job["id"], "state": job["state"]}

    def ranking(
        self, *, subject: str, start: Any = None, end: Any = None,
        limit: int = 20, ensure: bool = False, objective: str = DEFAULT_OBJECTIVE,
    ) -> dict[str, Any]:
        if not subject.strip():
            raise ValueError("A research subject is required")
        if objective not in OBJECTIVE_METRICS:
            raise ValueError(f"无效的排序指标: {objective}")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit 须为 1 至 100")
        if self.list_strategies is None:
            raise BacktestJobError("RESEARCH_UNAVAILABLE", "策略排名尚未启用")
        status = self._data_status()
        start_date, end_date = self._resolve_ranking_window(status, start, end)
        revisions = self._revisions()
        try:
            raw_strategies = list(self.list_strategies())
        except BacktestJobError:
            raise
        except Exception as exc:  # noqa: BLE001 — discovery failure is an availability error
            raise BacktestJobError("RESEARCH_UNAVAILABLE", "策略清单不可用") from exc
        strategies = []
        for item in raw_strategies:
            if isinstance(item, dict) and item.get("id"):
                strategies.append({"id": str(item["id"]), "label": str(item.get("label") or item["id"])})
        strategies.sort(key=lambda row: row["id"])
        start_s, end_s = start_date.isoformat(), end_date.isoformat()
        baselines = load_baselines(self.data_dir)

        def is_valid(record: Any, digest: str | None) -> bool:
            if not isinstance(record, dict):
                return False
            if record.get("data_revisions") != revisions:
                return False
            if digest:
                if record.get("strategy_digest") != digest:
                    return False
            return bool(record.get("metrics"))

        metas: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        for strat in strategies:
            sid = strat["id"]
            digest, params_count = None, None
            try:
                info = self.describe_strategy(sid)
                digest = info.get("strategy_version")
                params = (info.get("parameter_domain") or {}).get("parameters") or {}
                params_count = len(params)
            except Exception:  # noqa: BLE001 — keep the strategy listed without metadata
                pass
            metas[sid] = {"label": strat["label"], "digest": digest, "params": params_count}
            if not is_valid(baselines.get(baseline_key(sid, start_s, end_s)), digest):
                missing.append(sid)

        pending: list[dict[str, Any]] = []
        if ensure:
            adopted = False
            for sid in missing:
                try:
                    outcome = self._ensure_baseline_job(
                        subject=subject, strategy_id=sid, start=start_date, end=end_date,
                    )
                except (ValueError, BacktestJobError) as exc:
                    pending.append({"strategy_id": sid, "error": str(exc)})
                    continue
                if outcome.get("recorded"):
                    adopted = True
                else:
                    pending.append(outcome)
            if adopted:
                baselines = load_baselines(self.data_dir)

        pending_by_sid = {row["strategy_id"]: row for row in pending if row.get("job_id")}
        ranked: list[tuple[float, dict[str, Any]]] = []
        unranked: list[dict[str, Any]] = []
        missing_now: list[str] = []
        for strat in strategies:
            sid = strat["id"]
            meta = metas[sid]
            record = baselines.get(baseline_key(sid, start_s, end_s))
            base_item: dict[str, Any] = {
                "strategy_id": sid, "name": meta["label"], "parameter_count": meta["params"],
            }
            if is_valid(record, meta["digest"]):
                metrics = dict(record.get("metrics") or {})
                score = metrics.get(objective)
                numeric = isinstance(score, (int, float)) and not isinstance(score, bool)
                n_trades = metrics.get("n_trades")
                item = {
                    **base_item, "metrics": metrics, "rank": None, "stale": False,
                    "sample_sufficient": isinstance(n_trades, (int, float)) and n_trades >= MIN_SAMPLE_TRADES,
                    "baseline_job_id": record.get("job_id"), "updated_at": record.get("updated_at"),
                }
                if numeric:
                    ranked.append((float(score), item))
                else:
                    unranked.append(item)
            else:
                missing_now.append(sid)
                stale = isinstance(record, dict)
                reason = None
                if stale and record.get("data_revisions") != revisions:
                    reason = "data_revisions_changed"
                elif stale and meta["digest"] and record.get("strategy_digest") != meta["digest"]:
                    reason = "strategy_changed"
                item = {
                    **base_item, "metrics": None, "rank": None, "stale": stale,
                    "stale_reason": reason, "sample_sufficient": None,
                    "baseline_job_id": None, "updated_at": None,
                }
                if sid in pending_by_sid:
                    item["pending_job_id"] = pending_by_sid[sid]["job_id"]
                    item["pending_state"] = pending_by_sid[sid].get("state")
                unranked.append(item)

        ranked.sort(key=lambda pair: (-pair[0], pair[1]["strategy_id"]))
        items: list[dict[str, Any]] = []
        for rank, (_score, item) in enumerate(ranked, 1):
            item["rank"] = rank
            items.append(item)
        items.extend(unranked)
        items = items[:limit]
        return {
            "window": {"start": start_s, "end": end_s},
            "universe": "all",
            "symbols_count": status.get("stock_symbols"),
            "objective": objective,
            "data_revisions": revisions,
            "items": items,
            "baseline_missing": missing_now,
            "pending_jobs": pending,
        }
