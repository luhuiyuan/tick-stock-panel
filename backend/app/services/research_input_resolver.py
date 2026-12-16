"""Authoritative input projection shared by preflight and claim-time checks."""
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.backtest.snapshot import SnapshotDailySource
from app.services.backtest_job_store import BacktestJobError
from app.services.engine_jobs.daily_snapshot import DailySnapshotRef
from app.services.research_definition_versions import registered_factor_version
from app.services.research_factor_exploration import Exploration
from app.services.research_plan import EvaluationBudget, ResolvedResearchInputs
from app.services.research_snapshot import open_research_daily_snapshot
from app.services.research_strategy_parameters import (
    describe_strategy_parameters,
    validate_parameter_request,
)


class FactorPoolProbe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    research_series: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    snapshot_ref: DailySnapshotRef
    start: date
    end: date
    symbols: list[str] = Field(min_length=1, max_length=10)
    signal_dates: list[date] = Field(min_length=1, max_length=366)


class ResearchInputs(BaseModel):
    snapshot_ref: DailySnapshotRef
    start: date
    end: date
    # Empty means "every symbol the frozen snapshot carries"; preflight narrows it
    # to the names that actually have a complete, warm-enough series.
    symbols: list[str] = Field(default_factory=list)
    strategy_id: str | None = None
    expected_strategy_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    factor_ids: list[str] | None = Field(default=None, min_length=1)
    factor_mode: Literal["exploration", "independent_confirmation"] | None = None

    factor_exploration: Exploration | None = None
    research_series: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

    @model_validator(mode="after")
    def require_one_definition_kind(self):
        has_factor = self.factor_ids is not None or self.factor_exploration is not None
        if (self.strategy_id is not None) == has_factor:
            raise ValueError("须指定一种研究定义：策略或已登记因子")
        if has_factor != (self.factor_mode is not None):
            raise ValueError("已有因子研究须显式指定探索或独立确认")
        if self.expected_strategy_version is not None and self.strategy_id is None:
            raise ValueError("策略版本预期只适用于策略研究")
        if self.research_series is not None and not has_factor:
            raise ValueError("研究系列只适用于因子研究")
        if self.factor_exploration is not None and not (self.factor_ids or self.factor_exploration.drafts):
            raise ValueError("探索须提交因子或 DSL 草稿")
        return self


def make_research_input_resolver(
    data_dir: Path, engine: Any, *,
    plan_budget: Callable[[dict[str, Any], ResearchInputs], EvaluationBudget] | None = None,
    resolve_dependencies: Callable[[ResearchInputs], dict[str, str]],
    plan_payload_budget: Callable[[dict[str, Any]], EvaluationBudget] | None = None,
    capture_execution_payload: Callable[[ResearchInputs, SnapshotDailySource], dict[str, Any]] | None = None,
) -> Callable[[dict[str, Any]], ResolvedResearchInputs]:
    """Bind the available version sources, not a substitute for domain planning.

    The trusted domain adapter returns references it can open by version, not
    fingerprints of mutable files. A dependency-free domain still supplies
    its immutable execution-input contract as an execution_inputs reference.
    """
    if (plan_budget is None) == (plan_payload_budget is None) or (plan_payload_budget and not capture_execution_payload):
        raise ValueError("Exactly one compatible research budget planner is required")

    def resolve(request: dict[str, Any]) -> ResolvedResearchInputs:
        if {"subject", "input_versions", "budget", "plan_fingerprint", "parameter_domain", "execution_payload"}.intersection(request):
            raise ValueError("研究主体、冻结版本及预算由服务端确定")
        inputs = ResearchInputs.model_validate(request)
        snapshot = open_research_daily_snapshot(
            data_dir, snapshot_ref=inputs.snapshot_ref.model_dump(mode="json"),
            start=inputs.start, end=inputs.end, symbols=inputs.symbols,
        )
        versions = {"daily_snapshot": str(snapshot.ref.snapshot_id)}
        domain = None
        if inputs.strategy_id is not None:
            strategy = describe_strategy_parameters(data_dir, engine, inputs.strategy_id)
            versions["strategy"] = strategy["strategy_version"]
            if inputs.expected_strategy_version is not None and versions["strategy"] != inputs.expected_strategy_version:
                raise BacktestJobError("PLAN_INPUT_DRIFT", "策略定义已变化，请重新发现参数并预检")
            domain = strategy["parameter_domain"]
            validate_parameter_request(domain, request)
        elif inputs.factor_ids:
            versions["factors"] = registered_factor_version(inputs.factor_ids)
        dependencies = resolve_dependencies(inputs)
        if inputs.factor_mode == "independent_confirmation":
            for key, code, message in (
                ("calendar", "RESEARCH_CALENDAR_UNVERIFIED", "独立确认缺少可核查的交易日历"),
                ("historical_membership", "RESEARCH_MEMBERSHIP_UNVERIFIED", "独立确认缺少可核查的历史股票池资格"),
            ):
                if not dependencies.get(key):
                    raise BacktestJobError(code, message, missing=(key,))
        if not dependencies.get("execution_inputs") or versions.keys() & dependencies.keys():
            raise BacktestJobError("RESEARCH_DEPENDENCIES_UNVERIFIED", "无法核查研究执行依赖",
                                   missing=("execution_inputs",))
        payload = capture_execution_payload(inputs, snapshot) if capture_execution_payload is not None else None
        if inputs.factor_exploration is not None and payload and "factor_exploration_version" in payload:
            versions["factor_exploration"] = payload["factor_exploration_version"]
        budget = plan_payload_budget(payload) if plan_payload_budget is not None else plan_budget(request, inputs)
        if domain is not None and "candidates" in request and budget.candidates != len(request["candidates"]):
            raise ValueError("候选批次与评价预算不一致")
        return ResolvedResearchInputs({**versions, **dependencies}, budget, domain, payload)

    return resolve
