"""Opt-in assembly of the local research routes and the existing queue owner."""
from pathlib import Path

from fastapi import FastAPI, Request
from pydantic import TypeAdapter
from starlette.routing import Match

from app.api import auth as auth_api
from app.api import backtest_jobs
from app.api.research_tasks import make_panel_research_router, make_research_router
from app.config import settings
from app.services import auth
from app.services.backtest_job_store import BacktestJobError
from app.services.research_access import ResearchTasks
from app.services.research_backtest_admission import StrategyBacktestAdmission
from app.services.research_discovery import Publication, snapshots
from app.services.research_execution import make_isolated_research_runner
from app.services.research_factor_evidence_files import PinnedFactorEvidence
from app.services.research_native_adapters import NativeResearchAdapters
from app.services.research_plan import ResearchInputGate, ResearchPlanAdmission
from app.services.research_publications import entries as publication_entries
from app.services.research_strategy_parameters import describe_strategy_parameters


class ResearchHost:
    def __init__(self, app: FastAPI, *, allowed_origins: tuple[str, ...]):
        self.store = backtest_jobs.get_store()
        self.adapter: NativeResearchAdapters | None = None
        input_gate = ResearchInputGate()
        admission = ResearchPlanAdmission(
            self.store, lambda request: self._adapter().resolve(request), input_gate=input_gate.acquire,
        )

        def describe(strategy_id):
            adapter = self._adapter()
            return describe_strategy_parameters(adapter.data_dir, adapter.engine, strategy_id)

        def session(request: Request) -> bool:
            return auth.is_valid_session(request.cookies.get(auth_api.COOKIE_NAME, ""))

        def write_allowed(request: Request) -> bool:
            return not auth_api.is_cross_origin_request(request, allowed_origins)

        def discover(subject, kind):
            if kind == "snapshot":
                merged = TypeAdapter(list[Publication]).validate_python(
                    publication_entries(self.store.root.parent, settings.research_snapshot_publications))
                return snapshots(self.store.root.parent, merged, subject)
            return self._adapter().discover_strategies()

        backtest_admission = StrategyBacktestAdmission(
            self.store, self.store.root.parent, describe_strategy=describe,
            list_strategies=lambda: list(self._adapter().discover_strategies()),
        )
        tasks = ResearchTasks(self.store, self.store.root.parent, admission=admission,
                              describe_strategy=describe, describe_factors=lambda probe: self._adapter().describe_factors(probe),
                              discover_inputs=discover, runner_ready=self.ready,
                              backtest_admission=backtest_admission)
        external = make_research_router(tasks, auth_api._client_ip)
        self.external_routes = tuple(external.routes)
        app.include_router(external)
        app.include_router(make_panel_research_router(
            self.store, valid_session=session, allow_submit=write_allowed, allow_cancel=write_allowed,
            admission=admission, runner_ready=self.ready, describe_strategy=describe,
        ))
        if settings.research_mcp_gateway:
            self._mount_mcp_gateway(app, tasks)

    @staticmethod
    def _mount_mcp_gateway(app: FastAPI, tasks: ResearchTasks) -> None:
        """Serve the research tools over Streamable HTTP on the panel's own port."""
        from starlette.routing import Route

        from app.api.research_mcp_gateway import PATH, ResearchMCPGateway

        app.router.routes.append(
            Route(PATH, endpoint=ResearchMCPGateway(tasks), methods=None, include_in_schema=False),
        )

    def owns_external_request(self, request: Request) -> bool:
        return request.url.path.startswith('/api/research/v1/') and any(
            route.matches(request.scope)[0] is Match.FULL for route in self.external_routes
        )

    def _adapter(self) -> NativeResearchAdapters:
        if self.adapter is None:
            raise BacktestJobError('RESEARCH_UNAVAILABLE', '研究执行依赖未就绪')
        return self.adapter

    def ready(self) -> bool:
        return self.adapter is not None and backtest_jobs.research_owner_ready()

    def make_runner(self, engine, repo):
        path = Path(settings.research_membership_file)
        pins = dict(
            calendar_version=settings.research_calendar_version,
            calendar_sha256=settings.research_calendar_sha256,
            membership_file=path if path.is_absolute() else None,
            membership_sha256=settings.research_membership_sha256,
        ) if settings.research_calendar_version else None
        evidence = PinnedFactorEvidence(**pins) if pins else None
        adapter = NativeResearchAdapters(self.store.root.parent, engine, repo, factor_evidence=evidence)
        runner = make_isolated_research_runner(
            pins, timeout_seconds=settings.research_timeout_seconds,
            slot_wait_seconds=settings.research_slot_wait_seconds,
        )
        self.adapter = adapter
        return runner
