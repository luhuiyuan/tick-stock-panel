"""应用生命周期引导：分阶段启动与逆序优雅关闭。"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from functools import partial

from fastapi import FastAPI

from app import __version__
from app.config import settings
from app.enriched_generation import EnrichedGenerationUnavailableError
from app.extensions.loader import current_extension_context, start_backend_extensions
from app.jobs import daily_pipeline
from app.services.matrix_prewarm_owner import MatrixCachePrewarmOwner
from app.startup_diagnostics import startup_phase
from app.tickflow import client as tf_client
from app.tickflow.policy import detect_capabilities


def _bootstrap_storage_and_seeds(
    app: FastAPI,
    *,
    data_store_cls,
    repository_cls,
    log: logging.Logger,
):
    """阶段 1：线程池、访问引导、数据层、信号/因子种子、挖掘/守护管理器及后台预热。"""
    log.info(
        "Tick Stock Panel v%s starting (mode=%s)",
        __version__,
        tf_client.current_mode(),
    )

    # 同步路由线程池容量: Starlette 默认 40, 本地多标签页/自动刷新与长计算
    # 路由并存时容易排队。调大只影响空闲线程上限 (按需创建), 无常驻代价。
    try:
        import anyio.to_thread

        anyio.to_thread.current_default_thread_limiter().total_tokens = (
            settings.api_sync_thread_pool
        )
        log.info("sync route thread pool: %d", settings.api_sync_thread_pool)
    except Exception as e:  # noqa: BLE001
        log.warning("thread pool resize failed (ignored): %s", e)

    # 首次启动: 若配置了 AUTH_PASSWORD 环境变量且未设过密码, 用它初始化。
    # 公网部署免 SSH 端口转发; 已设过密码则不覆盖 (改密码走 UI)。
    try:
        with startup_phase(log, "auth bootstrap"):
            from app.services import auth as auth_service

            auth_service.bootstrap_from_env()
    except Exception as e:  # noqa: BLE001
        log.warning("auth bootstrap failed: %s", e)

    # 数据层
    with startup_phase(log, "data store initialization"):
        store = data_store_cls()
    with startup_phase(log, "repository initialization"):
        repo = repository_cls(store)
    app.state.datastore = store
    app.state.repo = repo
    # gpcw 历史股本按报告期落盘缓存: 上游只有"按期打包的全市场文件", 没有按股票
    # 查询的接口。不缓存时每次 enrich 批次都要重下 1988 年以来的全部归档。
    try:
        from app.plugins.qatdx.archive_cache import configure_cache

        configure_cache(store.data_dir / "cache" / "gpcw")
    except Exception as exc:  # noqa: BLE001
        log.warning("share archive cache 初始化失败 (回退为直读远端): %s", exc)
    app.state.verified_signal_baseline = None
    app.state.formal_baseline_rejected = False
    # 研究页只读已落盘结果。没有文件时不扫描，等用户点重新计算。
    try:
        from app.services.limit_up_research import load_saved_limit_up_research
        from app.services.rise_research import load_saved_rise_research

        load_saved_limit_up_research(repo)
        load_saved_rise_research(repo)
    except Exception as exc:  # noqa: BLE001
        log.warning("research result load failed (ignored): %s", exc)
    # Persist the shared trading calendar for offline/cold-start holiday gating.
    from app.services import trading_day
    trading_day.set_calendar_store(store.data_dir / "trading_calendar.json")

    # 去内置化种子迁移必须赶在下方 refresh_cache 之前: enriched 缓存构建时
    # 编译自定义信号表达式, 晚种会让本次启动的看板/梯队引用的 signal_limit_*
    # 列缺失 (跌停恒 0、连板梯队无数据), 直到下一次缓存刷新才自愈。
    from app.services.worker_runtime import is_worker_mode

    worker_mode = is_worker_mode(store.data_dir)
    seeded_signals = 0
    if not worker_mode:
        try:
            with startup_phase(log, "signal seeding"):
                from app.strategy import custom_signals as _cs_seed

                seeded_signals = _cs_seed.seed_if_empty(store.data_dir)
        except Exception as e:  # noqa: BLE001
            log.warning("signal seeding failed (ignored): %s", e)

    # 自定义/复合因子载入注册表 (P3); 单个失败只跳过该因子 (fail-隔离)
    with startup_phase(log, "custom factor module import"):
        from app.factors.store import load_runtime_registry

    try:
        with startup_phase(log, "custom factor registration"):
            loaded_factors = load_runtime_registry(store.data_dir)
        if loaded_factors:
            log.info("custom factors loaded: %s", len(loaded_factors))
    except Exception as exc:  # noqa: BLE001
        log.warning("custom factors load failed: %s", exc)

    with startup_phase(log, "mining manager initialization"):
        from app.services.mining_jobs import MiningRunStore
        from app.services.mining_manager import MiningJobManager

        mining_manager = MiningJobManager(store.data_dir)
    # A degraded instance must never rewrite another owner's live run manifests.
    with startup_phase(log, "mining run recovery"):
        recovered_mining_runs = (
            mining_manager.recover_interrupted() if (app.state.mining_lock_acquired and not worker_mode) else 0
        )
    app.state.mining_manager = mining_manager
    if recovered_mining_runs:
        log.warning("recovered %d interrupted mining runs", recovered_mining_runs)

    # 策略守护复验: 复用挖掘的任务编排 (线程 + spawn 子进程 + 持久 run store),
    # 独立 namespace 存 run 记录; 与挖掘共用 heavy 槽 (避免双份全市场矩阵)。
    with startup_phase(log, "guardian manager initialization"):
        guardian_manager = MiningJobManager(
            store.data_dir,
            kind="guardian",
            store=MiningRunStore(store.data_dir, namespace="guardian"),
        )
    with startup_phase(log, "guardian run recovery"):
        recovered_guardian_runs = 0 if worker_mode else guardian_manager.recover_interrupted()
    app.state.guardian_manager = guardian_manager
    if recovered_guardian_runs:
        log.warning("recovered %d interrupted guardian runs", recovered_guardian_runs)

    # 在接受回测请求前固定 managed generation，避免首批并发 worker 各自创建版本。
    if settings.backtest_matrix_disk_cache_enabled and not worker_mode:
        try:
            with startup_phase(log, "enriched generation initialization"):
                repo.get_matrix_data_generation("stock")
        except EnrichedGenerationUnavailableError as exc:
            log.warning("enriched generation requires a full rebuild: %s", exc)

    # 指标异步预热标志: enriched 缓存在后台线程构建, 完成后置 True
    app.state.indicators_ready = False
    repo._on_warmup_done = lambda: setattr(app.state, "indicators_ready", True)

    # Polars 缓存预热 — enriched 的重计算 (107万行 compute_indicators) 推后台,
    # instruments/index/ETF 仍同步 (毫秒级)。应用立即 ready, 指标算完后自动替换。
    # worker 模式同样走后台预热：同步计算会超过桌面端 60 秒启动等待并误报启动超时。
    repo.refresh_cache(
        background=True,
        warm_enriched=settings.startup_heavy_warmup,
    )
    return store, repo, seeded_signals


def _bootstrap_providers_and_extensions(
    app: FastAPI,
    store,
    repo,
    *,
    log: logging.Logger,
):
    """阶段 2：自定义数据源、能力探测、托管扩展启动与升级保护。"""
    # 自定义数据源配置(可选): 失败只记录错误, 不影响 TickFlow 基准路径。
    try:
        from app.data_providers import custom as custom_sources

        custom_sources.load_all()
        log.info("custom data sources loaded: %d", len(custom_sources.list_sources()))
    except Exception as e:  # noqa: BLE001
        log.warning("custom data sources init failed: %s", e)

    # 自定义源必须先注册, 能力探测才能补充其数据集能力。
    capset = detect_capabilities()
    app.state.capabilities = capset
    log.info("ready; %d capabilities active", len(capset.all()))

    # 各能力的生效源与可用性: 切换数据源后一眼看出路由落点, 无需回设置页对照
    try:
        from app.data_providers.capabilities import resolve_capability_sources
        from app.tickflow import policy

        for row in resolve_capability_sources(policy.base_tier_name()):
            log.info(
                "  能力路由 | %-8s ← %-12s %s",
                row["label"],
                row["source_display"],
                "可用" if row["usable"] else "不可用",
            )
    except Exception as e:  # noqa: BLE001 — 仅日志, 失败不影响启动
        log.warning("能力路由日志输出失败: %s", e)

    from app.services.worker_runtime import is_worker_mode

    if not is_worker_mode(store.data_dir):
        # 发布完整冻结快照后再启动行情与监控线程，避免首批事件使用未完成的注册表。
        from app.extensions.packages import start_managed_extensions

        start_managed_extensions(
            app,
            current_extension_context(data_dir=store.data_dir, repository=repo),
        )

        # 二次开发升级保护: 后台常备备份用户修改的程序文件 (无清单时自动停用)
        from app.services.upgrade_guard import UpgradeGuard

        upgrade_guard = UpgradeGuard(store.data_dir)
        app.state.upgrade_guard = upgrade_guard
        upgrade_guard.start_background_scan()
    else:
        app.state.upgrade_guard = None
    return capset


async def _bootstrap_market_and_schedulers(
    app: FastAPI,
    store,
    repo,
    capset,
    *,
    quote_service_cls,
    log: logging.Logger,
):
    """阶段 3：行情、盘口、调度器、分钟刷新、自检自愈、扩展拉取与看门狗。"""
    from app.services.worker_runtime import is_worker_mode

    worker_mode = is_worker_mode(store.data_dir)
    # 全局行情服务
    qs = quote_service_cls()
    app.state.quote_service = qs
    qs.set_repo(repo)
    if not worker_mode:
        qs.boot_check()

    # QuoteService 需要访问 strategy_monitor 等单例
    # 先创建 strategy_monitor，再注入 app.state
    from app.strategy.monitor import StrategyMonitorService

    strategy_monitor = StrategyMonitorService()
    app.state.strategy_monitor = strategy_monitor
    qs.set_app_state(app.state)

    # 五档盘口 sealed 服务(真假涨停/跌停, 独立旁路线)
    # 集合竞价独立旁路服务(按日落盘, 09:26/15:01 扫描)
    from app.services.auction_service import AuctionService
    auction_service = AuctionService()
    auction_service.set_repo(repo)
    auction_service.set_app_state(app.state)
    app.state.auction_service = auction_service

    # 竞价强弱与开盘量能旁路服务：只负责快照/比值历史，不改变 auction 标准数据服务。
    from app.services.auction_strength_service import auction_strength_service
    from app.services.opening_surge_service import opening_surge_service
    auction_strength_service.set_repo(repo)
    opening_surge_service.set_repo(repo)
    app.state.auction_strength_service = auction_strength_service
    app.state.opening_surge_service = opening_surge_service

    # 竞价路径原始采集：只保存前瞻五档/累计量，不写回 auction、depth5 或 enriched。
    from app.services.auction_path_service import auction_path_service
    auction_path_service.set_repo(repo)
    auction_path_service.set_app_state(app.state)
    app.state.auction_path_service = auction_path_service

    from app.services.depth_service import DepthService

    depth_service = DepthService()
    depth_service.set_repo(repo)
    depth_service.set_app_state(app.state)
    app.state.depth_service = depth_service

    # 启动调度器(若 enriched 数据为空, 首次启动可手动 POST /api/pipeline/run)
    app.state.scheduler = None
    if not worker_mode:
        try:
            daily_pipeline.set_app_state(app.state)  # 供 depth_finalize job 访问 depth_service
            scheduler = daily_pipeline.start_scheduler(repo, capset)
            app.state.scheduler = scheduler
        except Exception as e:  # noqa: BLE001
            log.warning("scheduler not started: %s", e)

        try:
            depth_service.boot_check(allow_startup_finalize=settings.startup_heavy_warmup)
            depth_service.start_polling()
        except Exception as e:  # noqa: BLE001
            log.warning("depth_service init failed: %s", e)

        try:
            auction_service.boot_check()
        except Exception as e:  # noqa: BLE001
            log.warning("auction_service init failed: %s", e)

        try:
            from app.services.minute_refresh import MinuteRefreshService

            minute_refresh = MinuteRefreshService(repo)
            minute_refresh.set_app_state(app.state)
            app.state.minute_refresh = minute_refresh
            minute_refresh.start()
        except Exception as e:  # noqa: BLE001
            log.warning("minute_refresh init failed: %s", e)

        try:
            import threading

            from app.services.data_integrity import boot_integrity_check

            timer = threading.Timer(30.0, boot_integrity_check, args=(app.state,))
            timer.daemon = True  # 不阻塞进程退出
            timer.start()
        except Exception as e:  # noqa: BLE001
            log.warning("integrity boot check scheduling failed: %s", e)

        try:
            from app.enriched_generation import recover_stale_publications

            recovered_publications = recover_stale_publications(store.data_dir)
            if recovered_publications:
                log.warning(
                    "已恢复上次中断的 enriched 发布标记: %s",
                    ", ".join(recovered_publications),
                )
        except Exception as e:  # noqa: BLE001
            log.warning("enriched 发布标记自愈失败 (不影响启动): %s", e)

        try:
            from app.services.wecom_bot_service import WecomBotService

            wecom_bot_service = WecomBotService()
            wecom_bot_service.set_app_state(app.state)
            app.state.wecom_bot_service = wecom_bot_service
            wecom_bot_service.boot_check()
        except Exception as e:  # noqa: BLE001
            log.warning("wecom_bot_service init failed: %s", e)

        try:
            from app.services.ext_presets import ensure_builtin_presets

            await ensure_builtin_presets(store.data_dir)
        except Exception as e:  # noqa: BLE001
            log.warning("内置扩展表初始化失败 (不影响启动): %s", e)
    else:
        app.state.minute_refresh = None
        app.state.wecom_bot_service = None

    from app.services.ext_pull import pull_scheduler

    pull_scheduler.set_app_state(app.state)
    app.state.pull_scheduler = pull_scheduler
    if not worker_mode:
        pull_scheduler.start(store.data_dir)
        pull_scheduler.refresh(store.data_dir)

    from app.services.financial_sync import financial_scheduler

    app.state.financial_scheduler = financial_scheduler
    if not worker_mode:
        financial_scheduler.start(store.data_dir, capset)

    if not worker_mode:
        from app.watchdog import start_watchdog

        app.state.watchdog = start_watchdog(app.state, repo)
    else:
        app.state.watchdog = None
    return pull_scheduler


def _bootstrap_strategies_and_monitors(
    app: FastAPI,
    store,
    repo,
    pull_scheduler,
    seeded_signals: int,
    *,
    log: logging.Logger,
) -> MatrixCachePrewarmOwner:
    """阶段 4：策略引擎、矩阵预热钩子、监控规则引擎、模拟盘绑定、二开启动钩子与引擎任务。"""
    from app.services import preferences
    from app.services.screener import ScreenerService
    from app.services.sector_monitor import SectorMonitorService
    from app.strategy import config as strategy_config
    from app.strategy import monitor_rules as mr_store
    from app.strategy.engine import StrategyEngine
    from app.strategy.monitor import MonitorRuleEngine

    from app.services.worker_runtime import is_worker_mode

    worker_mode = is_worker_mode(store.data_dir)
    _screener_svc = ScreenerService(repo)
    _etf_screener_svc = ScreenerService(repo, asset_type="etf")

    seeded_strategies = 0
    if not worker_mode:
        try:
            from app.strategy.strategy_seeds import seed_missing_builtins

            seeded_strategies = seed_missing_builtins(store.data_dir)
        except Exception as e:  # noqa: BLE001
            log.warning("strategy seeding failed (ignored): %s", e)

    from app.strategy_library import strategy_dirs

    strategy_engine = StrategyEngine(
        strategy_dirs=strategy_dirs(store.data_dir),
        override_loader=lambda sid: strategy_config.load_override(store.data_dir, sid),
    )

    legacy_migration: dict = {}
    try:
        if worker_mode:
            raise RuntimeError("worker mode skips local strategy migration")
        from app.strategy.legacy_migrate import archive_unloadable_strategies

        if seeded_signals:
            legacy_migration["seeded_signals"] = seeded_signals
            log.info("legacy migrate: seeded %d default signals", seeded_signals)
        if seeded_strategies:
            legacy_migration["seeded_strategies"] = seeded_strategies
            log.info("legacy migrate: seeded %d builtin strategies", seeded_strategies)
        archived = archive_unloadable_strategies(strategy_engine.load_errors())
        if archived:
            strategy_engine.reload()
            legacy_migration["archived_files"] = archived
            log.info("legacy migrate: archived %d unloadable files", len(archived))
        if legacy_migration:
            app.state.legacy_migration = legacy_migration
    except Exception as e:  # noqa: BLE001
        if "worker mode skips" not in str(e):
            log.warning("legacy migrate failed (ignored): %s", e)

    app.state.strategy_engine = strategy_engine
    log.info("strategy engine loaded: %d strategies", len(strategy_engine.list_strategies()))

    matrix_prewarm_owner = MatrixCachePrewarmOwner()

    def _schedule_matrix_cache_prewarm() -> None:
        if (
            not settings.startup_heavy_warmup
            or not settings.backtest_matrix_disk_cache_enabled
            or not settings.backtest_matrix_cache_prewarm
        ):
            return

        def _prewarm() -> None:
            from app.backtest.engine import BacktestEngine
            from app.backtest.matrix import MatrixPrewarmCancelledError
            from app.backtest.strategy import prewarm_matrix_cache
            from app.services.heavy_job_limiter import (
                HeavyJobCancelledError,
                shared_heavy_job_limiter,
            )

            try:
                latest = repo.latest_enriched_date("stock")
                if latest is None:
                    log.info("matrix cache prewarm skipped: no stock enriched data")
                    return

                with shared_heavy_job_limiter.slot(
                    "exclusive",
                    cancel_event=matrix_prewarm_owner.cancel_event,
                ):
                    result = prewarm_matrix_cache(
                        BacktestEngine(repo),
                        strategy_engine,
                        asset_type="stock",
                        latest_date=latest,
                        years=settings.backtest_matrix_cache_prewarm_years,
                        cancel_event=matrix_prewarm_owner.cancel_event,
                    )
                log.info("matrix cache prewarm done: %s", result)
            except (HeavyJobCancelledError, MatrixPrewarmCancelledError):
                log.info("matrix cache prewarm cancelled")
            except Exception:
                log.exception("matrix cache prewarm failed")

        if not matrix_prewarm_owner.schedule(_prewarm):
            log.info("matrix cache prewarm already running or shutting down, skip")

    repo._on_refresh_done = None if worker_mode else _schedule_matrix_cache_prewarm
    if not worker_mode and repo.enriched_ready:
        _schedule_matrix_cache_prewarm()

    # 通用监控规则引擎: 启动时 reload 规则到内存态
    monitor_engine = MonitorRuleEngine()
    sector_monitor_service = SectorMonitorService(repo)
    monitor_engine.set_strategy_engine(strategy_engine)
    monitor_engine.set_data_dir(store.data_dir)
    monitor_engine.set_sector_monitor_service(sector_monitor_service)
    monitor_engine.set_history_loader(partial(_screener_svc._load_enriched_history, include_target=False))
    monitor_engine.set_history_loader_etf(partial(_etf_screener_svc._load_enriched_history, include_target=False))
    monitor_engine.set_minute_loader(
        lambda as_of, symbols: _screener_svc.repo.get_minute_by_dates(list(symbols), [as_of], "stock")
    )

    # 自动迁移: 把旧 strategy_monitor_ids 同步为 type=strategy 规则 (统一到监控页)

    if not worker_mode:
        try:
            if preferences.get_strategy_monitor_enabled():
                ids = preferences.get_strategy_monitor_ids()
                if ids:
                    names = {s["id"]: s["name"] for s in strategy_engine.list_strategies()}
                    mr_store.migrate_strategy_monitors(store.data_dir, ids, names)
                    log.info("strategy monitor migrated: %d strategies", len(ids))
        except Exception as e:  # noqa: BLE001
            log.warning("strategy monitor migration failed: %s", e)

        try:
            # 板块监控目标 key 迁移: 旧 key 含数据源 id/字段, 切源后会失效 → 统一为数据源无关 key
            from app.services.sector_monitor import migrate_saved_rules

            rules, migrated_count = migrate_saved_rules(store.data_dir)
            if migrated_count:
                log.info("sector monitor target keys migrated: %d rules", migrated_count)
            monitor_engine.set_rules(rules)
            log.info("monitor engine loaded: %d rules", monitor_engine.rule_count)
        except Exception as e:  # noqa: BLE001
            log.warning("monitor engine load failed: %s", e)

        try:
            from app.strategy import paper_watch

            synced = paper_watch.sync(store.data_dir, monitor_engine, strategy_engine)
            log.info("paper watch synced at startup: %d strategies", len(synced["watching"]))
        except Exception as e:  # noqa: BLE001
            log.warning("paper watch sync failed (ignored): %s", e)
    else:
        monitor_engine.set_rules([])

    app.state.monitor_engine = monitor_engine
    app.state.sector_monitor_service = sector_monitor_service
    if worker_mode:
        app.state.engine_job_manager = None
        app.state.performance_baseline = None
        app.state.performance_baseline_report = {"reason": "worker_mode"}
        app.state.verified_signal_baseline = None
        app.state.strategy_plan_generation = {"status": "disabled", "reason": "worker 模式不执行本地自动回测"}
        log.info("worker mode: skip local extensions, engine jobs and backtest owner")
        return matrix_prewarm_owner

    # 源码内二次开发启动钩子: 仅暴露稳定只读上下文, 单个扩展失败不影响核心启动。
    extension_registry = app.state.extension_registry
    start_backend_extensions(
        current_extension_context(data_dir=store.data_dir, repository=repo),
        extension_registry,
    )
    pull_scheduler.refresh(store.data_dir)

    from app.services.engine_jobs.manager import EngineJobManager

    try:
        app.state.engine_job_manager = EngineJobManager(store.data_dir)
    except Exception:  # noqa: BLE001 — optional engine service failure must not disable the host
        app.state.engine_job_manager = None
        log.error("独立引擎任务服务启动失败，已有功能继续运行", exc_info=False)

    # 统一异步回测队列: 单 owner 线程驱动 (flock 保证多实例只有一个调度者)
    from app.api.backtest_jobs import start_owner as _start_backtest_owner
    try:
        from app.services.formal_performance_baseline import FormalBaselineRelease
        from app.services.local_performance_baseline import build_local_baseline_with_report
        from app.services.performance_catalog import PerformanceCatalog, collect_objects

        formal_release = FormalBaselineRelease(store.data_dir)
        app.state.performance_baseline = None
        app.state.performance_baseline_key = None
        app.state.performance_baseline_report = {'reason': 'not_built'}

        def reconcile_performance_checks(job_store):
            from app.services import preferences

            baseline = formal_release.refresh()
            app.state.formal_baseline_rejected = formal_release.rejected
            if baseline is None:
                start, end = preferences.get_performance_baseline_range()
                key = (start, end, str(repo.latest_daily_date()))
                if app.state.performance_baseline_key != key:
                    from app.services.heavy_job_limiter import HeavyJobLimitTimeoutError, shared_heavy_job_limiter

                    try:
                        with shared_heavy_job_limiter.slot("normal", timeout=1):
                            built, report = build_local_baseline_with_report(
                                store.data_dir, start=start, end=end)
                    except HeavyJobLimitTimeoutError:
                        report = {**app.state.performance_baseline_report, 'reason': 'busy'}
                    except Exception as exc:  # noqa: BLE001 — 数据变化时下轮重试，不拖垮队列
                        log.warning("本机研究基准构建失败: %s", exc)
                        report = {**app.state.performance_baseline_report, 'reason': 'build_failed'}
                    else:
                        app.state.performance_baseline = built
                        app.state.performance_baseline_key = key
                        app.state.performance_baseline_report = report
                        if built is not None:
                            log.info("本机研究基准就绪: %s ~ %s, %s 个交易日, 有价覆盖 %s",
                                        report.get('start'), report.get('end'), report.get('days'),
                                        report.get('coverage'))
                        else:
                            log.warning("本机研究基准不可用: %s (%s ~ %s)",
                                           report.get('reason'), start, end)
                baseline = app.state.performance_baseline
            app.state.verified_signal_baseline = baseline
            objects = list(collect_objects(store.data_dir, strategy_engine))
            # 只同步对象目录, 不自动派发初检回测。
            # 自动派发会让每次进程启动都重新提交全部登记策略的全量回测, 占满唯一的
            # owner 线程, 使手动提交与研究工作长时间排队; 初检改为页面按需触发。
            PerformanceCatalog(job_store).reconcile(objects, kind="signal")
            PerformanceCatalog(job_store).reconcile(objects, kind="strategy")
            if baseline is not None:
                app.state.strategy_plan_generation = {
                    "status": "manual",
                    "reason": "启动阶段不再自动派发初检，请在业绩页面手动运行。",
                }
            else:
                app.state.strategy_plan_generation = {
                    "status": "data_insufficient",
                    "reason": "缺少通过校验的正式信号历史基准。",
                }

        research_host = getattr(app.state, "research_host", None)
        research_runner = None
        if research_host is not None:
            try:
                research_runner = research_host.make_runner(strategy_engine, repo)
            except Exception:  # noqa: BLE001 — optional research must not disable the existing queue
                log.exception("研究执行器初始化失败")
        _start_backtest_owner(reconcile_performance_checks, research_runner=research_runner)
    except Exception:  # noqa: BLE001 — queue failure must not disable the host
        log.error("回测任务队列启动失败，已有功能继续运行", exc_info=True)
    return matrix_prewarm_owner


async def _shutdown_runtime(
    app: FastAPI,
    repo,
    matrix_prewarm_owner: MatrixCachePrewarmOwner,
    *,
    log: logging.Logger,
) -> None:
    """阶段 5：逆序优雅关闭全部后台任务、调度器与投递线程池。"""
    from app.api.backtest_jobs import shutdown_owner
    from app.services.resource_history import stop_resource_history
    from app.services.worker_runtime import stop_worker_background

    stop_worker_background()
    stop_resource_history()
    shutdown_owner()
    engine_manager = getattr(app.state, "engine_job_manager", None)
    if engine_manager and not engine_manager.shutdown():
        log.warning("独立引擎任务进程尚未退出，保留执行锁")
    repo._on_refresh_done = None
    wd = getattr(app.state, "watchdog", None)
    if wd:
        await wd.stop()
    if not matrix_prewarm_owner.shutdown(timeout=5.0):
        log.warning("matrix cache prewarm did not stop within 5 seconds")
    mmanager = getattr(app.state, "mining_manager", None)
    if mmanager:
        mmanager.shutdown()
    gmanager = getattr(app.state, "guardian_manager", None)
    if gmanager:
        gmanager.shutdown()
    if app.state.scheduler:
        app.state.scheduler.shutdown(wait=False)
    ps = getattr(app.state, "pull_scheduler", None)
    if ps:
        ps.stop()
    fsc = getattr(app.state, "financial_scheduler", None)
    if fsc:
        fsc.stop()
    qs = getattr(app.state, "quote_service", None)
    if qs:
        qs.stop()
    dsvc = getattr(app.state, "depth_service", None)
    if dsvc:
        dsvc.stop_polling()
    wbot = getattr(app.state, "wecom_bot_service", None)
    if wbot:
        wbot.stop()
    mrs = getattr(app.state, "minute_refresh", None)
    if mrs:
        mrs.stop()
    from app.services.quote_service import shutdown_delivery_executors

    shutdown_delivery_executors()
    log.info("shutdown")


@asynccontextmanager
async def run_application_lifespan(
    app: FastAPI,
    *,
    data_store_cls,
    repository_cls,
    quote_service_cls,
    log: logging.Logger,
):
    store, repo, seeded_signals = _bootstrap_storage_and_seeds(
        app,
        data_store_cls=data_store_cls,
        repository_cls=repository_cls,
        log=log,
    )
    capset = _bootstrap_providers_and_extensions(app, store, repo, log=log)
    pull_scheduler = await _bootstrap_market_and_schedulers(
        app,
        store,
        repo,
        capset,
        quote_service_cls=quote_service_cls,
        log=log,
    )
    matrix_prewarm_owner = _bootstrap_strategies_and_monitors(
        app,
        store,
        repo,
        pull_scheduler,
        seeded_signals,
        log=log,
    )
    from app.services.worker_runtime import is_worker_mode, start_worker_background

    if is_worker_mode(store.data_dir):
        start_worker_background(store.data_dir)
    else:
        # 运行状态卡片的历史曲线采样 (每 5s, 环形缓冲 30 分钟), 与业务互不阻塞。
        from app.services.resource_history import start_resource_history

        start_resource_history()
        # 后台预热 manifest 摘要缓存，避免首个 worker 请求触发全量哈希。
        try:
            import threading

            from app.services.worker_data_sync import build_manifest

            threading.Thread(
                target=build_manifest, args=(store.data_dir,), name="worker-manifest-warm", daemon=True,
            ).start()
        except Exception:  # noqa: BLE001
            log.debug("worker manifest warmup skipped", exc_info=True)
    try:
        yield
    finally:
        await _shutdown_runtime(app, repo, matrix_prewarm_owner, log=log)
