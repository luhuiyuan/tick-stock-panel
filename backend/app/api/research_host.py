"""Opt-in assembly of the local research routes and the existing queue owner."""
from pathlib import Path
from threading import BoundedSemaphore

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
from app.services.research_discovery import Publication, snapshots
from app.services.research_execution import make_isolated_research_runner
from app.services.research_factor_evidence_files import PinnedFactorEvidence
from app.services.research_native_adapters import NativeResearchAdapters
from app.services.research_plan import ResearchPlanAdmission
from app.services.research_strategy_parameters import describe_strategy_parameters


class ResearchHost:
    def __init__(self, app: FastAPI, *, allowed_origins: tuple[str, ...]):
        self.store = backtest_jobs.get_store()
        self.adapter: NativeResearchAdapters | None = None
        admission_gate = BoundedSemaphore(1)

        def resolve(request):
            if not admission_gate.acquire(blocking=False):
                raise BacktestJobError('RESEARCH_ADMISSION_BUSY', '已有研究输入正在核验，请稍后重试')
            try:
                return self._adapter().resolve(request)
            finally:
                admission_gate.release()

        admission = ResearchPlanAdmission(self.store, resolve)

        def describe(strategy_id):
            adapter = self._adapter()
            return describe_strategy_parameters(adapter.data_dir, adapter.engine, strategy_id)

        def session(request: Request) -> bool:
            return auth.is_valid_session(request.cookies.get(auth_api.COOKIE_NAME, ""))

        def write_allowed(request: Request) -> bool:
            return not auth_api.is_cross_origin_request(request, allowed_origins)

        publications = TypeAdapter(list[Publication]).validate_json(settings.research_snapshot_publications)

        def discover(subject, kind):
            if kind == "snapshot":
                return snapshots(self.store.root.parent, publications, subject)
            return self._adapter().discover_strategies()

        tasks = ResearchTasks(self.store, self.store.root.parent, admission=admission,
                              describe_strategy=describe, describe_factors=lambda probe: self._adapter().describe_factors(probe),
                              discover_inputs=discover, runner_ready=self.ready)
        external = make_research_router(tasks, auth_api._client_ip)
        self.external_routes = tuple(external.routes)
        app.include_router(external)
        app.include_router(make_panel_research_router(
            self.store, valid_session=session, allow_submit=write_allowed, allow_cancel=write_allowed,
            admission=admission, runner_ready=self.ready, describe_strategy=describe,
        ))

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
        runner = make_isolated_research_runner(pins)
        self.adapter = adapter
        return runner
