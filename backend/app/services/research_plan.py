"""Internal research preflight primitives; no execution or queue admission."""
from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, dataclass
from hashlib import sha256
from threading import BoundedSemaphore
from time import monotonic
from typing import Any

from app.services.backtest_job_store import AGENT_RESEARCH_KIND, BacktestJobError, BacktestJobStore

UNVERIFIED_INPUT_CODES = frozenset({
    "RESEARCH_CALENDAR_UNVERIFIED", "RESEARCH_DSL_INVALID", "RESEARCH_MEMBERSHIP_UNVERIFIED", "RESEARCH_DEPENDENCIES_UNVERIFIED",
})


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


@dataclass(frozen=True, slots=True)
class EvaluationBudget:
    """Counts supplied by the domain planner, including diagnostic calls."""

    candidates: int
    calls_per_candidate: int
    baseline: int
    final: int
    stress: int
    limit: int

    def __post_init__(self) -> None:
        counts = (self.candidates, self.calls_per_candidate, self.baseline, self.final, self.stress, self.limit)
        if any(type(n) is not int or n < 0 for n in counts):
            raise ValueError("Evaluation counts must be non-negative integers")
        if not (self.calls_per_candidate and self.limit and (self.candidates or self.baseline)):
            raise ValueError("A candidate or baseline, positive calls per candidate and a positive limit are required")
        if self.total_calls > self.limit:
            raise ValueError("Plan exceeds the evaluation limit")

    @property
    def total_calls(self) -> int:
        return self.candidates * self.calls_per_candidate + self.baseline + self.final + self.stress


@dataclass(frozen=True, slots=True)
class ResolvedResearchInputs:
    versions: dict[str, str]
    budget: EvaluationBudget
    parameter_domain: dict[str, Any] | None = None
    execution_payload: dict[str, Any] | None = None


ResearchResolver = Callable[[dict[str, Any]], ResolvedResearchInputs | tuple[dict[str, str], EvaluationBudget]]


def resolve_research_inputs(resolve: ResearchResolver, request: dict[str, Any]) -> ResolvedResearchInputs:
    result = resolve(request)
    return result if isinstance(result, ResolvedResearchInputs) else ResolvedResearchInputs(*result)


@dataclass(frozen=True, slots=True)
class FrozenResearchPlan:
    """Immutable input projection; callers resolve authoritative refs before freezing."""

    budget: EvaluationBudget
    _inputs: bytes
    _request: bytes
    _parameter_domain: bytes | None = None
    _execution_payload: bytes | None = None

    @classmethod
    def freeze(
        cls, *, request: dict[str, Any], input_versions: dict[str, str], budget: EvaluationBudget,
        parameter_domain: dict[str, Any] | None = None,
        execution_payload: dict[str, Any] | None = None,
    ) -> FrozenResearchPlan:
        if not input_versions or any(
            not isinstance(name, str) or not name.strip() or not isinstance(version, str) or not version.strip()
            for name, version in input_versions.items()
        ):
            raise ValueError("Authoritative input version references are required")
        return cls(budget, _canonical(input_versions), _canonical(request),
                   _canonical(parameter_domain) if parameter_domain is not None else None,
                   _canonical(execution_payload) if execution_payload is not None else None)

    @property
    def fingerprint(self) -> str:
        budget = self.budget
        return sha256(_canonical({
            "version": 1,
            "request": self.request(),
            "inputs": json.loads(self._inputs),
            **({"parameter_domain": json.loads(self._parameter_domain)} if self._parameter_domain else {}),
            **({"execution_payload_hash": sha256(self._execution_payload).hexdigest()}
               if self._execution_payload is not None else {}),
            "budget": [budget.candidates, budget.calls_per_candidate, budget.baseline,
                       budget.final, budget.stress, budget.limit],
        })).hexdigest()

    def request(self) -> dict[str, Any]:
        return json.loads(self._request)

    def execution_payload(self) -> dict[str, Any] | None:
        return json.loads(self._execution_payload) if self._execution_payload is not None else None

    def verify_input_versions(self, resolved: dict[str, str]) -> None:
        if _canonical(resolved) != self._inputs:
            raise ValueError("Frozen research inputs are missing or have changed")

    def verify_resolution(self, result: ResolvedResearchInputs) -> None:
        self.verify_input_versions(result.versions)
        resolved_domain = _canonical(result.parameter_domain) if result.parameter_domain is not None else None
        if self.budget != result.budget or self._parameter_domain != resolved_domain:
            raise ValueError("Evaluation budget or parameter domain has changed")

        payload = _canonical(result.execution_payload) if result.execution_payload is not None else None
        if self._execution_payload != payload:
            raise ValueError("Frozen execution payload has changed")

    @classmethod
    def restore(cls, snapshot: dict[str, Any]) -> FrozenResearchPlan:
        return cls.freeze(request=snapshot["request"], input_versions=snapshot["input_versions"],
                          budget=EvaluationBudget(**snapshot["budget"]),
                          parameter_domain=snapshot.get("parameter_domain"),
                          execution_payload=snapshot.get("execution_payload"))

    def snapshot(self, *, include_execution_payload: bool = False) -> dict[str, Any]:
        payload = self.execution_payload()
        public = {key: payload[key] for key in ("strategy_windows", "factor_exploration_plan")
                  if payload and key in payload}
        if payload and "search" in payload and "strategy_windows" in public and not include_execution_payload:
            from app.services.research_strategy_windows import recommendation_budget

            public["recommendation_budget"] = recommendation_budget(payload["search"], payload["strategy_windows"])
            if self._parameter_domain is not None:
                from app.services.research_strategy_parameters import inferred_parameter_sources

                public["inferred_parameter_sources"] = inferred_parameter_sources(
                    json.loads(self._parameter_domain), self.request(),
                )
        if public.get("factor_exploration_plan", {}).get("mode") == "independent_confirmation":
            public["factor_confirmation_plan"] = public.pop("factor_exploration_plan")
        return {"request": self.request(), "input_versions": json.loads(self._inputs),
                **public,
                "budget": asdict(self.budget),
                **({"parameter_domain": json.loads(self._parameter_domain)} if self._parameter_domain else {}),
                **({"execution_payload": payload} if include_execution_payload and payload is not None else {})}


class ResearchInputGate:
    """Process-local admission for expensive input resolution across transports."""

    def __init__(self, *, per_subject: int = 6, total: int = 20) -> None:
        self._per_subject = per_subject
        self._total = total
        self._gate = BoundedSemaphore(1)
        self._recent: deque[tuple[float, str]] = deque()

    @contextmanager
    def acquire(self, subject: str) -> Iterator[None]:
        if not self._gate.acquire(blocking=False):
            raise BacktestJobError('RESEARCH_ADMISSION_BUSY', '已有研究输入正在核验，请稍后重试')
        try:
            now = monotonic()
            while self._recent and now - self._recent[0][0] >= 60:
                self._recent.popleft()
            if len(self._recent) >= self._total or sum(s == subject for _, s in self._recent) >= self._per_subject:
                raise BacktestJobError('RESEARCH_INPUT_RATE_LIMIT', '研究输入核验过于频繁，请稍后重试')
            self._recent.append((now, subject))
            yield
        finally:
            self._gate.release()


class ResearchPlanAdmission:
    """Internal plan/submit boundary. The domain supplies a trusted resolver.

    Never register an executor without rechecking the frozen inputs against
    authoritative versions at claim, and reading those exact versions.
    """

    def __init__(
        self, store: BacktestJobStore,
        resolve: ResearchResolver,
        *, input_gate: Callable[[str], AbstractContextManager[None]] | None = None,
    ) -> None:
        self.store = store
        self.resolve = resolve
        self.input_gate = input_gate

    def _resolve(self, subject: str, request: dict[str, Any]) -> ResolvedResearchInputs:
        with self.input_gate(subject) if self.input_gate is not None else nullcontext():
            return resolve_research_inputs(self.resolve, request)

    def preflight(self, *, subject: str, request: dict[str, Any]) -> tuple[str, FrozenResearchPlan]:
        if not subject.strip():
            raise ValueError("A research subject is required")
        payload = _canonical(request)
        resolved = self._resolve(subject, json.loads(payload))
        plan = FrozenResearchPlan.freeze(request=json.loads(payload), input_versions=resolved.versions,
                                         budget=resolved.budget, parameter_domain=resolved.parameter_domain,
                                         execution_payload=resolved.execution_payload)
        return self.store.save_research_plan(subject, plan.snapshot(include_execution_payload=True)), plan

    def submit(self, *, subject: str, plan_id: str, idempotency_key: str) -> dict[str, Any]:
        if not subject.strip() or not idempotency_key.strip():
            raise ValueError("Research subject and idempotency key are required")
        key = self.store.research_request_key(subject, idempotency_key)

        def replay() -> dict[str, Any] | None:
            row = self.store.find_request(key)
            if row is None and self.store.research_key_expired(key):
                raise BacktestJobError("RESEARCH_TASK_EXPIRED", "该幂等键对应的研究任务已过保留期")
            if row is not None and (
                row["kind"] != AGENT_RESEARCH_KIND or row["config"]["subject"] != subject
                or row["config"]["request"].get("plan_id") != plan_id
            ):
                raise BacktestJobError("IDEMPOTENCY_CONFLICT", "幂等键已用于不同的研究计划")
            return row

        existing = replay()
        if existing is not None:
            return existing
        snapshot = self.store.get_research_plan(subject, plan_id)
        if snapshot is None:
            raise BacktestJobError("PLAN_NOT_FOUND", "研究计划不存在")
        plan = FrozenResearchPlan.restore(snapshot)
        try:
            plan.verify_resolution(self._resolve(subject, plan.request()))
        except (ValueError, BacktestJobError) as exc:
            if isinstance(exc, BacktestJobError) and exc.code not in UNVERIFIED_INPUT_CODES:
                raise
            existing = replay()
            if existing is not None:
                return existing
            raise BacktestJobError("PLAN_INPUT_DRIFT", "无法验证已冻结的研究输入或预算") from exc
        return self.store.submit_research(
            subject=subject, idempotency_key=idempotency_key, plan_fingerprint=plan.fingerprint,
            config={"plan_id": plan_id, **plan.snapshot(include_execution_payload=True)},
        )
