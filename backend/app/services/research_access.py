"""Internal credential and ownership checks for the research boundary."""
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from app.services import api_gateway, api_tokens
from app.services.backtest_job_store import (
    AGENT_RESEARCH_KIND,
    MCP_RESEARCH_KIND,
    BacktestJobError,
    BacktestJobStore,
)
from app.services.research_backtest_admission import STRATEGY_PLAN_MODE, strategy_data_status
from app.services.research_discovery import contract
from app.services.research_discovery import evolution_guide as build_evolution_guide
from app.services.research_plan import ResearchPlanAdmission
from app.services.research_results import (
    public_failure_detail,
    read_research_result_page,
    read_strategy_research_result,
    strategy_failure_stop_reason,
)


def _research_identity(data_dir: Path, plaintext: str, *, client_ip: str | None, scope: str | None, charge: bool = True) -> tuple[str, list[str]]:
    # A future transport must supply the verified client IP, not a request field.
    if not api_gateway.is_local_network(client_ip):
        raise BacktestJobError("RESEARCH_NETWORK_DENIED", "研究凭据仅接受本机或内网请求")
    record = api_tokens.verify_token(data_dir, plaintext)
    return research_record_identity(record, scope=scope, charge=charge)


def research_record_identity(record: dict | None, *, scope: str | None, charge: bool) -> tuple[str, list[str]]:
    if not record:
        raise BacktestJobError("INVALID_CREDENTIAL", "凭据无效或已吊销")
    subject = record.get("research_subject")
    scopes = api_tokens.RESEARCH_SCOPES.intersection(record["scopes"])
    if not subject or not scopes or (scope is not None and scope not in scopes):
        raise BacktestJobError("RESEARCH_FORBIDDEN", "凭据缺少研究权限")
    if charge and not api_gateway.consume_rate_limit(subject, api_gateway.rate_limit_per_min())[0]:
        raise BacktestJobError("RESEARCH_RATE_LIMIT", "研究请求超过每分钟限额")
    return subject, sorted(scopes)


def authorize_research(data_dir: Path, plaintext: str, *, client_ip: str | None, scope: str) -> str:
    return _research_identity(data_dir, plaintext, client_ip=client_ip, scope=scope)[0]


class ResearchTasks:
    """The transport supplies credentials and trusted source, never a subject override."""

    def __init__(
        self, store: BacktestJobStore, data_dir: Path, *, admission: ResearchPlanAdmission | None = None,
        describe_strategy: Callable[[str], dict[str, Any]] | None = None,
        describe_factors: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        discover_inputs: Callable[[str, str], Any] | None = None,
        runner_ready: Callable[[], bool] | None = None,
        backtest_admission: Any | None = None,
    ) -> None:
        self.store = store
        self.data_dir = data_dir
        self.admission = admission
        self.backtest_admission = backtest_admission
        self.describe_strategy = describe_strategy
        self.describe_factors = describe_factors
        self.discover_inputs = discover_inputs
        self.runner_ready = runner_ready

    def _can_submit(self) -> bool:
        return self.admission is not None and (self.runner_ready is None or self.runner_ready())

    def capabilities(self, token: str, *, client_ip: str | None, client: str | None = None) -> dict[str, Any]:
        _, scopes = self._identity(token, client_ip, "read:research")
        may_submit = self._can_submit() and "submit:research" in scopes
        return {
            **contract(),
            "version": 1, "scopes": scopes, "page_limit": 100,
            "submission_enabled": may_submit,
            "data_status": self._data_status(),
            "operations": {
                "list_inputs": self.discover_inputs is not None,
                "strategy_parameters": self.describe_strategy is not None,
                "factor_inputs": self.describe_factors is not None,
                "preflight": may_submit, "submit": may_submit,
                "status": True, "history": True, "result": True,
                "data_status": True,
                "evolution_guide": True,
                "strategy_ranking": self.backtest_admission is not None and callable(
                    getattr(self.backtest_admission, "ranking", None)),
                "cancel": "cancel:research" in scopes,
                "release": may_submit,
                "rulebook_overview": True,
                "rulebook_fields": True,
                "rulebook_signals": True,
                "rulebook_rules": True,
                "rulebook_evaluations": True,
                "rulebook_candidates": True,
                "rulebook_candidate": True,
                "rulebook_daily": True,
                "rulebook_daily_trend": True,
                "rulebook_submit_candidate": "submit:research" in scopes,
            },
            "execution_advertised": self.runner_ready is not None and may_submit,
            "transports": {"local_http": True, "research_stdio": False, "public_mcp": False},
        }

    def list_inputs(self, token: str, *, kind: str, offset: int = 0, limit: int = 50,
                    client_ip: str | None, client: str | None = None) -> dict[str, Any]:
        from itertools import islice

        subject = self._subject(token, client_ip, "read:research")
        if kind not in {"strategy", "snapshot"} or offset < 0 or not 1 <= limit <= 100:
            raise ValueError("Invalid research discovery request")
        if self.discover_inputs is None:
            return {"items": [], "next_offset": None}
        page = list(islice(self.discover_inputs(subject, kind), offset, offset + limit + 1))
        return {"items": page[:limit], "next_offset": offset + limit if len(page) > limit else None}

    def evolution_guide(self, token: str, *, client_ip: str | None, client: str | None = None) -> dict[str, Any]:
        self._subject(token, client_ip, "read:research")
        return build_evolution_guide()

    def strategy_parameters(self, token: str, strategy_id: str, *, client_ip: str | None, client: str | None = None) -> dict[str, Any]:
        self._subject(token, client_ip, "read:research")
        if self.describe_strategy is None:
            raise BacktestJobError("RESEARCH_UNAVAILABLE", "策略参数发现尚未启用")
        return self.describe_strategy(strategy_id)

    def factor_inputs(self, token: str, *, pool_probe: dict[str, Any] | None = None, client_ip: str | None, client: str | None = None) -> dict[str, Any]:
        self._subject(token, client_ip, "read:research")
        if self.describe_factors is None:
            raise BacktestJobError("RESEARCH_UNAVAILABLE", "因子输入发现尚未启用")
        return self.describe_factors(pool_probe or {})

    # ── 过滤规则扩展：只读查询 + 候选提交（不允许启用/停用/删除/修改信号定义） ──
    def _rulebook_service(self):
        from app.rulebook.service import RulebookService

        return RulebookService(self.data_dir)

    @staticmethod
    def _candidate_view(rule: dict) -> dict:
        out = dict(rule)
        out["candidate_id"] = rule.get("rule_id")
        out["candidate_status"] = rule.get("status")
        return out

    def rulebook_overview(self, token: str, *, client_ip: str | None, client: str | None = None) -> dict[str, Any]:
        self._subject(token, client_ip, "read:research")
        return self._rulebook_service().overview()

    def rulebook_fields(self, token: str, *, client_ip: str | None, client: str | None = None) -> dict[str, Any]:
        from app.rulebook.data import FEATURE_FIELDS, UNSUPPORTED_FIELDS
        from app.rulebook.defaults import SOURCES

        self._subject(token, client_ip, "read:research")
        return {
            "fields": sorted(FEATURE_FIELDS),
            "unsupported": UNSUPPORTED_FIELDS,
            "ops": [">", ">=", "<", "<=", "==", "!="],
            "sources": list(SOURCES),
            "schema": {
                "signal_id": "信号库中已存在的日线信号 id；过滤规则不接收条件定义",
                "semantics": "信号命中 = 不可操作 = 剔除；可操作池 = 全市场 − 全部启用规则命中并集",
                "submit": "调用 rulebook_submit_candidate 只需传 signal_id；评估在后台执行，提交不会启用规则",
            },
        }

    def rulebook_signals(self, token: str, *, include_archived: bool = False,
                         client_ip: str | None, client: str | None = None) -> dict[str, Any]:
        from app.strategy import custom_signals

        self._subject(token, client_ip, "read:research")
        signals = []
        for sig in custom_signals.load_all(self.data_dir):
            if not isinstance(sig, dict) or not sig.get("id"):
                continue
            if sig.get("archived") and not include_archived:
                continue
            signals.append({
                "id": sig.get("id"), "name": sig.get("name"), "kind": sig.get("kind"),
                "type": sig.get("type", "atom"), "timeframe": sig.get("timeframe", "daily"),
                "enabled": sig.get("enabled", True), "archived": bool(sig.get("archived")),
                "conditions": sig.get("conditions"), "expr": sig.get("expr"),
            })
        return {"signals": signals}

    def rulebook_rules(self, token: str, *, status: str | None = None,
                       include_legacy: bool = False,
                       client_ip: str | None, client: str | None = None) -> dict[str, Any]:
        self._subject(token, client_ip, "read:research")
        return {"rules": self._rulebook_service().list_rules(status=status, include_legacy=include_legacy)}

    def rulebook_evaluations(self, token: str, rule_id: str, *, client_ip: str | None,
                             client: str | None = None) -> dict[str, Any]:
        self._subject(token, client_ip, "read:research")
        svc = self._rulebook_service()
        if svc.store.get_rule(rule_id) is None:
            raise BacktestJobError("NOT_FOUND", "过滤规则不存在")
        return {"evaluations": svc.evaluations_for(rule_id)}

    def rulebook_candidates(self, token: str, *, status: str | None = None, source: str | None = None,
                            client_ip: str | None, client: str | None = None) -> dict[str, Any]:
        self._subject(token, client_ip, "read:research")
        items = [self._candidate_view(r) for r in self._rulebook_service().list_rules(
            include_legacy=False, source=source) if r.get("status") in ("candidate", "rejected")]
        if status in ("pending", "pending_eval", "evaluating"):
            items = [r for r in items if r.get("evaluation_status") in ("pending", "evaluating")]
        elif status == "pending_confirm":
            items = [r for r in items if r.get("status") == "candidate" and (r.get("validation") or {}).get("passed")]
        elif status:
            items = [r for r in items if r.get("status") == status]
        return {"candidates": items}

    def rulebook_candidate(self, token: str, candidate_id: str, *, client_ip: str | None,
                           client: str | None = None) -> dict[str, Any]:
        self._subject(token, client_ip, "read:research")
        rule = self._rulebook_service().get_rule(candidate_id, include_legacy=False)
        if rule is None:
            raise BacktestJobError("NOT_FOUND", "候选不存在")
        return self._candidate_view(rule)

    def rulebook_daily(self, token: str, *, date: str | None = None, sort_by: str | None = None,
                       reason: str | None = None, symbol: str | None = None,
                       client_ip: str | None, client: str | None = None) -> dict[str, Any]:
        from app.rulebook.daily import get_daily

        self._subject(token, client_ip, "read:research")
        store = self._rulebook_service().store
        data = get_daily(store, day=date, sort_by=sort_by, reason=reason, symbol=symbol)
        if data is None:
            return {"status": "empty", "message": "尚无可操作池结果，请等待每日盘后任务", "pool": [], "rejected": []}
        return data

    def rulebook_daily_trend(self, token: str, *, limit: int = 120, client_ip: str | None,
                             client: str | None = None) -> dict[str, Any]:
        from app.rulebook.daily import pool_trend

        self._subject(token, client_ip, "read:research")
        return pool_trend(self._rulebook_service().store, limit=limit)

    def rulebook_submit_candidate(self, token: str, signal_id: str, *, client_ip: str | None,
                                  client: str | None = None) -> dict[str, Any]:
        subject = self._subject(token, client_ip, "submit:research")
        if isinstance(signal_id, dict):
            signal_id = signal_id.get("signal_id")
        if not isinstance(signal_id, str) or not signal_id:
            raise ValueError("signal_id 必填（只能引用信号库已有信号）")
        svc = self._rulebook_service()
        cand = svc.submit_candidate(signal_id, source="MCP", background=True)
        svc.store.append_audit({
            "ts": datetime.now().isoformat(timespec="seconds"),
            "action": "mcp_submit_candidate", "subject": subject, "client": client,
            "candidate_id": cand.get("rule_id"), "rule_id": cand.get("rule_id"),
            "signal_id": signal_id, "status": cand.get("status"),
            "deduplicated": bool(cand.get("deduplicated")),
        })
        return self._candidate_view(cand)

    def rulebook_forbidden_operation(self, token: str, operation: str, *, client_ip: str | None,
                                     client: str | None = None) -> dict[str, Any]:
        """MCP 侧所有写生命周期操作的统一拒绝出口。"""
        self._subject(token, client_ip, "read:research")
        if operation in ("启用", "停用", "移除", "确认"):
            raise BacktestJobError("RESEARCH_FORBIDDEN", f"MCP 不能{operation}过滤规则，需由用户在面板确认或操作")
        raise BacktestJobError("RESEARCH_FORBIDDEN", "MCP 不能修改信号定义，请用户在信号库页面修改")

    def authenticate_transport(self, token: str, *, client_ip: str | None) -> None:
        _research_identity(self.data_dir, token, client_ip=client_ip, scope=None, charge=False)

    def _identity(self, token: str, client_ip: str | None, scope: str) -> tuple[str, list[str]]:
        return _research_identity(self.data_dir, token, client_ip=client_ip, scope=scope)

    def _subject(self, token: str, client_ip: str | None, scope: str) -> str:
        return self._identity(token, client_ip, scope)[0]

    def _data_status(self) -> dict[str, Any]:
        method = getattr(self.backtest_admission, "data_status", None)
        return method() if callable(method) else strategy_data_status(self.data_dir)

    def data_status(self, token: str, *, client_ip: str | None, client: str | None = None) -> dict[str, Any]:
        self._subject(token, client_ip, "read:research")
        return self._data_status()

    def strategy_ranking(self, token: str, *, start: Any = None, end: Any = None,
                         limit: int = 20, ensure: bool = False,
                         objective: str = "sharpe", exclude_studied: bool = False,
                         client_ip: str | None, client: str | None = None) -> dict[str, Any]:
        subject, scopes = self._identity(token, client_ip, "read:research")
        if ensure:
            if "submit:research" not in scopes:
                raise BacktestJobError("RESEARCH_FORBIDDEN", "凭据缺少研究提交权限")
            if not self._can_submit():
                raise BacktestJobError("RESEARCH_UNAVAILABLE", "研究提交尚未启用")
        ranking = getattr(self.backtest_admission, "ranking", None)
        if self.backtest_admission is None or not callable(ranking):
            raise BacktestJobError("RESEARCH_UNAVAILABLE", "策略排名尚未启用")
        return ranking(subject=subject, start=start, end=end, limit=limit,
                       ensure=ensure, objective=objective, exclude_studied=exclude_studied,
                       client=client)

    def preflight(self, token: str, request: dict[str, Any], *, client_ip: str | None, client: str | None = None):
        subject = self._subject(token, client_ip, "submit:research")
        if not self._can_submit():
            raise BacktestJobError("RESEARCH_UNAVAILABLE", "研究预检尚未启用")
        if (self.backtest_admission is not None and isinstance(request, dict)
                and "strategy_id" in request and "snapshot_ref" not in request):
            return self.backtest_admission.preflight(subject=subject, request=request)
        return self.admission.preflight(subject=subject, request=request)

    def submit(self, token: str, plan_id: str, idempotency_key: str, *, client_ip: str | None,
               client: str | None = None) -> dict[str, Any]:
        subject = self._subject(token, client_ip, "submit:research")
        if not self._can_submit():
            raise BacktestJobError("RESEARCH_UNAVAILABLE", "研究任务提交尚未启用")
        snapshot = self.store.get_research_plan(subject, plan_id)
        if snapshot is not None and snapshot.get("mode") == STRATEGY_PLAN_MODE:
            if self.backtest_admission is None:
                raise BacktestJobError("PLAN_NOT_FOUND", "研究计划不存在")
            return self._status(self.backtest_admission.submit(
                subject=subject, plan_id=plan_id, idempotency_key=idempotency_key, client=client))
        return self._status(self.admission.submit(subject=subject, plan_id=plan_id, idempotency_key=idempotency_key))

    def history(self, token: str, *, client_ip: str | None, offset: int = 0, limit: int = 50,
                strategy_id: str | None = None, client: str | None = None):
        subject = self._subject(token, client_ip, "read:research")
        rows, total = self.store.list_research_page(
            subject=subject, offset=offset, limit=limit, strategy_id=strategy_id)
        return [self._status(row) for row in rows], total

    @staticmethod
    def _status(row):
        if row.get("kind") == MCP_RESEARCH_KIND:
            state = row["state"]
            stop_reason = {"cancelled": "RESEARCH_CANCELLED", "interrupted": "RESEARCH_INTERRUPTED"}.get(state)
            failure_detail = None
            if state == "failed":
                stop_reason = strategy_failure_stop_reason(row.get("error"))
                failure_detail = public_failure_detail(row.get("error"))
            keys = ("id", "state", "created_at", "started_at", "finished_at", "duration_ms")
            calls = (row.get("config") or {}).get("evaluation_calls") if isinstance(row.get("config"), dict) else None
            payload = {
                **{k: row.get(k) for k in keys},
                "progress": row.get("progress") or [],
                "stop_reason": stop_reason,
                "evaluation_calls": calls if isinstance(calls, int) and calls > 0 else 1,
            }
            if failure_detail:
                payload["error"] = failure_detail
            config = row.get("config") if isinstance(row.get("config"), dict) else {}
            request_cfg = config.get("request") if isinstance(config.get("request"), dict) else {}
            strategy_id = config.get("strategy_id") or request_cfg.get("strategy_id")
            if strategy_id:
                params = request_cfg.get("params")
                payload.update({
                    "strategy_id": strategy_id,
                    "start": request_cfg.get("start"),
                    "end": request_cfg.get("end"),
                    "params": params if isinstance(params, dict) and params else None,
                    "is_baseline": not (isinstance(params, dict) and params),
                })
            return payload
        status = {k: row[k] for k in ("id", "state", "created_at", "started_at", "finished_at")}
        error_code = {"cancelled": "RESEARCH_CANCELLED", "interrupted": "RESEARCH_INTERRUPTED"}.get(row["state"])
        if row["state"] == "failed":
            known = {"PLAN_INPUT_DRIFT", "RESEARCH_DEADLINE", "RESEARCH_BUDGET"}
            error_code = row["error"] if row["error"] in known else "RESEARCH_EXECUTION_FAILED"
        metrics = row["metrics"] or {}
        stress = metrics.get("stress_coverage")
        if stress is not None:
            status["stress_coverage"] = [
                {**stage, "reason": error_code if stage["reason"] == "NOT_RUN" and error_code else stage["reason"]}
                for stage in stress
            ]
        return {**status, "stop_reason": error_code, "evaluation_calls": metrics.get("evaluation_calls", 0)}

    def _owned(self, job_id: str, subject: str):
        row = self.store.get(job_id)
        if (not row or row["kind"] not in (AGENT_RESEARCH_KIND, MCP_RESEARCH_KIND)
                or (row.get("config") or {}).get("subject") != subject):
            raise BacktestJobError("NOT_FOUND", "研究任务不存在")
        return row

    def _renew_lease(self, row: dict[str, Any], subject: str, client: str | None) -> None:
        if not client or row.get("kind") != MCP_RESEARCH_KIND:
            return
        config = row.get("config") if isinstance(row.get("config"), dict) else {}
        strategy_id = config.get("strategy_id")
        if isinstance(strategy_id, str) and strategy_id:
            self.store.touch_strategy_lease(strategy_id, subject, " ".join(str(client).split()))

    def status(self, token: str, job_id: str, *, client_ip: str | None, client: str | None = None):
        subject = self._subject(token, client_ip, "read:research")
        row = self._owned(job_id, subject)
        self._renew_lease(row, subject, client)
        return self._status(row)

    def result(self, token: str, job_id: str, *, client_ip: str | None,
               section: str = "summary", offset: int = 0, limit: int = 50,
               client: str | None = None):
        subject = self._subject(token, client_ip, "read:research")
        row = self.store.get(job_id)
        if row is not None and row.get("kind") == MCP_RESEARCH_KIND:
            self._renew_lease(row, subject, client)
            return read_strategy_research_result(
                self.store, subject=subject, job_id=job_id, section=section,
                offset=offset, limit=limit,
            )
        if section not in (None, "summary"):
            raise ValueError("因子研究结果不支持分区读取")
        return read_research_result_page(self.store, subject=subject, job_id=job_id, offset=offset, limit=limit)

    def cancel(self, token: str, job_id: str, *, client_ip: str | None, client: str | None = None) -> bool:
        subject = self._subject(token, client_ip, "cancel:research")
        row = self.store.get(job_id)
        if row is not None and row.get("kind") == MCP_RESEARCH_KIND:
            from app.api import backtest_jobs as backtest_jobs_api

            return backtest_jobs_api.cancel_mcp_research_job(job_id, subject, store=self.store)
        return self.store.cancel_research_as_owner(job_id, subject)

    def release(self, token: str, strategy_id: str, *, client_ip: str | None,
                client: str | None = None) -> dict[str, Any]:
        subject = self._subject(token, client_ip, "submit:research")
        normalized = " ".join(str(client or "").split())
        if not normalized:
            raise BacktestJobError(
                "CLIENT_REQUIRED",
                "释放策略研究锁必须携带本机标识（X-Research-Client 请求头或 client 参数）",
            )
        if not isinstance(strategy_id, str) or not strategy_id.strip():
            raise ValueError("strategy_id 不能为空")
        result = self.store.release_strategy_lease(strategy_id, subject, normalized)
        return {"strategy_id": strategy_id, **result}

    def research_state(self, token: str, strategy_id: str, *, client_ip: str | None,
                       client: str | None = None) -> dict[str, Any]:
        self._subject(token, client_ip, "read:research")
        state = self.store.strategy_research_state(strategy_id)
        lease = state.get("lease")
        if isinstance(lease, dict):
            normalized = " ".join(str(client or "").split())
            lease["owned_by_you"] = bool(
                normalized and lease.get("state") == "active" and lease.get("client") == normalized
            )
        return state
