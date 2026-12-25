"""核心路由注册、后端二开路由挂载与 OpenAPI Tier A 契约视图。"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

import logging

from app.bootstrap.middleware import _CORS_ALLOW_ORIGINS
from app.config import settings

from app.api import (
    backtest_jobs,
    workers,
    performance_research,
    limit_up_research,
    daban_research,
    rise_research,
    surge_research,
    signal_forward_performance,
    filter_review,
    limit_price,
    auction,
    data_backup,
    strategy_review,
    strategy_combo,
    phase_lab,
    turning_point_review,
    stock_emotion,
    strategy_profile,
    abnormal,
    alerts,
    analysis,
    backtest,
    chart_indicators,
    config_backup,
    data,
    definitions,
    engine_jobs,
    events,
    ext_data,
    ext_pages,
    factors,
    financials,
    guardian,
    import_center,
    indices,
    intraday,
    kline,
    lab,
    lots,
    market_recap,
    mining,
    monitor_rules,
    overview,
    pages_admin,
    paper,
    pipeline,
    position_policies,
    regime,
    rps,
    rulebook as rulebook_api,
    screener,
    sector_rotation,
    signals,
    stock_analysis,
    strategy,
    strategy_pool,
    task_registry,
    watchlist,
)
from app.api import auth as auth_api
from app.api import settings as settings_api
from app.api import upgrade_guard as upgrade_guard_api
from app.api.routes import router as core_router
from app.extensions.loader import configure_backend_extensions

CORE_ROUTERS = (
    # 核心与认证
    core_router,
    auth_api.router,
    # 行情、图表与自选
    kline.router,
    chart_indicators.router,
    watchlist.router,
    intraday.router,
    indices.router,
    overview.router,
    # 选股、回测、因子与挖掘
    screener.router,
    backtest.router,
    backtest_jobs.router,
    workers.worker_router,
    workers.manage_router,
    workers.local_tasks_router,
    performance_research.router,
    limit_up_research.router,
    daban_research.router,
    rise_research.router,
    surge_research.router,
    signal_forward_performance.router,
    filter_review.router,
    limit_price.router,
    auction.router,
    data_backup.router,
    strategy_review.router,
    strategy_combo.router,
    phase_lab.router,
    turning_point_review.router,
    stock_emotion.router,
    strategy_profile.router,
    factors.router,
    definitions.router,
    mining.router,
    guardian.router,
    lab.router,
    # 市场分析与监控
    pages_admin.router,
    paper.router,
    abnormal.router,
    regime.router,
    analysis.router,
    rps.router,
    sector_rotation.router,
    stock_analysis.router,
    market_recap.router,
    # 数据管道、扩展数据与引擎任务
    pipeline.router,
    position_policies.router,
    data.router,
    ext_data.router,
    ext_pages.router,
    task_registry.router,
    engine_jobs.router,
    financials.router,
    # 策略、信号、告警与系统设置
    settings_api.router,
    upgrade_guard_api.router,
    strategy.router,
    strategy_pool.router,
    signals.router,
    rulebook_api.router,
    monitor_rules.router,
    config_backup.router,
    import_center.router,
    lots.router,
    alerts.router,
    events.router,
)


def register_routers(app: FastAPI) -> None:
    """挂载全部核心路由、源码二开路由以及 /api/openapi.json 契约视图。"""
    for router in CORE_ROUTERS:
        app.include_router(router)

    if settings.research_enabled:
        from app.api.research_host import ResearchHost

        try:
            app.state.research_host = ResearchHost(app, allowed_origins=_CORS_ALLOW_ORIGINS)
        except Exception:  # noqa: BLE001 — optional research must not prevent the host from starting
            logging.getLogger(__name__).exception("研究路由初始化失败")

    # 二次开发路由与小粒度策略在所有核心路由后注册, 禁止覆盖核心路径。
    extension_registry, extension_load_errors = configure_backend_extensions(app)
    app.state.extension_registry = extension_registry
    app.state.extension_load_errors = extension_load_errors

    @app.get("/api/openapi.json", include_in_schema=False)
    async def openapi_contract_view(tier: str = "a"):
        """Tier A 契约视图: 只保留对外开放 (Token 可达) 的端点 = 稳定承诺面。

        开放清单的权威来源是 api_gateway 的规则表 — 规则表即契约, 单源维护。
        二开方以此生成客户端; 未出现在此视图的端点属内部实现, 随时变化。
        """
        # 浅拷贝顶层 dict 避免原地篡改 app.openapi() 缓存, 否则 /docs 和 ?tier=all 会永久丢失非 Tier A 端点。
        spec = dict(app.openapi())
        if tier == "a":
            from app.services import api_gateway

            kept_paths: dict = {}
            for path, ops in spec.get("paths", {}).items():
                kept_ops = {}
                for method, op in ops.items():
                    if method in ("get", "post", "put", "delete", "patch") and api_gateway.required_scope(
                        method.upper(),
                        path,
                    ):
                        kept_ops[method] = op
                if kept_ops:
                    kept_paths[path] = kept_ops
            spec["paths"] = kept_paths
            spec["x-tier"] = "a"
        return JSONResponse(spec)
