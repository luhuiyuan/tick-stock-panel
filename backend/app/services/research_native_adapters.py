"""Isolated native research evaluation; not a live runner."""
from __future__ import annotations

import ast
import math
from bisect import bisect_left
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta
from functools import partial
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import polars as pl
from tivelo_backtest.legacy import simulator
from tivelo_data.legacy.frame import filter_halt_days

from app.backtest import factor as factor_backtest
from app.backtest import macd_triple_divergence, swing_rules
from app.backtest.engine import BacktestEngine
from app.backtest.evidence import json_digest, runtime_version
from app.backtest.strategy import (
    BacktestResultPolicy,
    StrategyBacktestConfig,
    StrategyBacktestService,
    StrategyDependencyResolver,
)
from app.backtest.worker import _decode_backtest_config, encode_backtest_config
from app.factors import dsl, registry
from app.factors import store as factor_store
from app.factors.registry import factor_calculation_order, get_factor, isolated_registry
from app.indicators import pipeline
from app.indicators.pipeline import INDICATOR_COLUMNS
from app.price_limits import parse_listing_date
from app.repository import KlineRepository
from app.services import (
    research_account_activity,
    research_qd_factor_stats,
    research_qd_objectives,
    research_qd_search,
    research_strategy_search,
)
from app.services import research_factor_confirmation as confirmation
from app.services import research_factor_evidence as evidence
from app.services import research_factor_exploration as factors
from app.services import (
    research_strategy_windows as windows,
)
from app.services.backtest import _json_safe as json_scalar
from app.services.backtest_job_store import BacktestJobError
from app.services.research_account_activity import project_account_activity
from app.services.research_definition_versions import registered_factor_version
from app.services.research_discovery import MAX_SYMBOLS as _MAX_SYMBOLS
from app.services.research_discovery import SNAPSHOT_SPAN_EXCLUSIVE_DAYS as _MAX_DAYS
from app.services.research_discovery import (
    STRATEGY_WARMUP_BARS,
    STRATEGY_WARMUP_LOOKBACK_DAYS,
    latest_research_end,
)
from app.services.research_input_resolver import (
    FactorPoolProbe,
    ResearchInputs,
    make_research_input_resolver,
)
from app.services.research_plan import EvaluationBudget
from app.services.research_snapshot import open_research_daily_snapshot
from app.services.research_strategy_parameters import (
    inferred_parameter_sources,
    strategy_parameter_domain,
)
from app.services.research_strategy_search import (
    MAX_CANDIDATES,
    SEARCH_KEYS,
    attach_ranking,
    auto_search,
    strategy_search_plan,
)
from app.strategy import config as strategy_config
from app.strategy.engine import StrategyDataContext, StrategyEngine

_CONTRACT = "native-research-inputs:v5"
_BARS = frozenset({"symbol", "date", "open", "high", "low", "close", "volume", "amount",
                   "raw_open", "raw_high", "raw_low", "raw_close"})
# Instrument dimensions are frozen with the plan (`instruments` payload) and
# projected into the panel, so they stay verifiable without becoming quote data.
_DERIVED = frozenset({"ma10", "kdj_j", "consecutive_limit_ups"})
_INSTRUMENT_FIELDS = frozenset({"total_shares", "float_shares"})
_INSTRUMENTS = {"symbol": pl.String, "name": pl.String, "as_of": pl.String, "listing_date": pl.String,
                "limit_up": pl.Float64, "limit_down": pl.Float64,
                "total_shares": pl.Float64, "float_shares": pl.Float64}
_IMPORTS = {"__future__", "datetime", "numpy", "polars", "app.backtest.matrix",
            "app.backtest.swing_rules", "app.backtest.macd_triple_divergence"}


def _runtime_id() -> str:
    # Supplement the native strategy evidence fingerprint with the calculation
    # code for this seam, factor formulas, and the actual account simulator.
    paths = [__file__, factor_backtest.__file__, dsl.__file__, registry.__file__, simulator.__file__,
             research_account_activity.__file__, research_qd_objectives.__file__, research_qd_search.__file__,
             research_strategy_search.__file__, windows.__file__, factors.__file__,
             confirmation.__file__, evidence.__file__, research_qd_factor_stats.__file__,
             swing_rules.__file__, macd_triple_divergence.__file__, pipeline.__file__]
    try:
        extra = [sha256(Path(path).read_bytes()).hexdigest() for path in paths]
    except OSError as exc:
        raise _unverified() from exc
    return json_digest([runtime_version(), extra])


def _unverified(missing=(), reason="此隔离评价路径缺少可核查的冻结执行依赖"):
    return BacktestJobError("RESEARCH_DEPENDENCIES_UNVERIFIED", reason,
                            missing=tuple(missing))


def _strategy_source(path):
    if path is None:
        raise _unverified(("strategy_source",))
    disallowed: set[str] = set()
    try:
        with path.open(encoding="utf-8") as stream:
            source = stream.read(256_001)
        if len(source) > 256_000:
            raise ValueError
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                disallowed.update(alias.name for alias in node.names if alias.name not in _IMPORTS)
            elif isinstance(node, ast.ImportFrom) and (node.level or node.module not in _IMPORTS):
                disallowed.add(node.module or f"relative{node.level}")
        if disallowed:
            raise ValueError
    except (ValueError, OSError, SyntaxError) as exc:
        raise _unverified(tuple(sorted(disallowed)) or ("strategy_source",)) from exc
    return {"filename": path.name, "source": source}


def _reopen_strategy(saved):
    filename = saved["filename"]
    if Path(filename).name != filename or not filename.endswith(".py"):
        raise _unverified()
    with TemporaryDirectory(prefix="tsp-research-strategy-") as directory:
        path = Path(directory) / filename
        path.write_text(saved["source"], encoding="utf-8")
        return StrategyEngine.from_frozen_file(path)


def _matrix_candidate(strategy):
    from app.backtest.strategy import unsupported_backtest_reason
    from app.services.research_strategy_parameters import research_default_overrides

    return not (strategy.execution_backend != "matrix_native" or strategy.meta.get("research_only")
            or strategy.meta.get("performance_research") or strategy.meta.get("backtest_exploratory_param")
            or strategy.meta.get("scaled_execution")
            or strategy.meta.get("backtest_block_reason")
            or unsupported_backtest_reason(strategy, research_default_overrides(strategy))
            or strategy.regime_phases
            or strategy.meta["id"] in {"overnight_tail_hold", "chan_center_range"})


def _require_matrix_dependencies(strategy, config):
    from app.backtest.strategy import unsupported_backtest_reason

    if reason := unsupported_backtest_reason(strategy, config.overrides):
        raise _unverified(("strategy_admission",), reason)
    if not _matrix_candidate(strategy):
        raise _unverified(("strategy_admission",))
    StrategyEngine.validate_context(strategy, StrategyDataContext("stock", "1d", config.end))
    overrides = config.overrides or {}
    if StrategyEngine._effective_overlay(overrides) or StrategyBacktestService._has_matrix_signal_override(strategy, overrides):
        raise _unverified(("signal_override",))
    plan = StrategyDependencyResolver().resolve(
        strategy, params=StrategyBacktestService._normalize_params(config.params or {}, strategy),
        basic_filter=StrategyBacktestService._effective_basic_filter(strategy, overrides),
        entry_signals=strategy.entry_signals, exit_signals=strategy.exit_signals, overrides=overrides,
    )
    allowed = _BARS | _DERIVED | _INSTRUMENT_FIELDS | {"name", "signal_limit_up", "signal_limit_down"}
    unresolved = (set(plan.fundamental_columns)
                  | (set(plan.instrument_columns) - {"name"} - _INSTRUMENT_FIELDS)
                  | (set(plan.matrix_columns) - allowed))
    # The native resolver can expand fields or omit unknown fields. Neither may
    # let a missing explicitly declared dependency through this price-only path.
    needed = set(strategy.required_features) | set(strategy.matrix_strategy.required_fields())
    parameter_fields = getattr(strategy.matrix_strategy, "required_fields_for_params", None)
    if callable(parameter_fields):
        needed.update(parameter_fields(StrategyBacktestService._normalize_params(config.params or {}, strategy)))
    unresolved |= needed - allowed
    if unresolved:
        raise _unverified(sorted(unresolved))
    return needed | set(plan.matrix_columns)


def _strategy_panel(source, inputs):
    symbols = inputs.symbols or None  # None = every symbol the snapshot carries
    # 全市场口径下，区间内必然有停牌、新上市、退市整理的标的没有日K。那是市场事实，
    # 不是调用方选错了票；若逐只报错，整份 5225 只的读取会因 4 只停牌股而失败。
    # 调用方显式点了名（≤10 只）时仍保持严格——缺数据必须让它看见。
    allow_missing = not inputs.symbols
    if source.scope.evaluation_start is None:
        lookback = min(STRATEGY_WARMUP_LOOKBACK_DAYS, (inputs.start - source.scope.start).days)
        start = inputs.start - timedelta(days=lookback)
        return filter_halt_days(source.read_panel(
            None, symbols, start, inputs.end, set(), allow_missing_symbols=allow_missing))
    panel = filter_halt_days(source.read_panel(
        None, symbols, source.scope.start, inputs.end, set(), allow_missing_symbols=allow_missing))
    # A later evaluation start can add bars from the original evaluation interval.
    prefix = (panel.filter(pl.col("date") < inputs.start).sort("date")
              .group_by("symbol", maintain_order=True).tail(STRATEGY_WARMUP_BARS))
    return pl.concat([prefix.select(panel.columns), panel.filter(pl.col("date") >= inputs.start)]).sort("symbol", "date")


def _available_warmup(panel, inputs):
    counts = dict(panel.filter(
        (pl.col("date") < inputs.start) &
        pl.all_horizontal(pl.col(c).is_finite() & (pl.col(c) > 0) for c in ("open", "high", "low", "close"))
    ).group_by("symbol").agg(pl.col("date").n_unique()).iter_rows())
    if not inputs.symbols:
        return min(counts.values()) if counts else 0
    return min(counts.get(symbol, 0) for symbol in inputs.symbols)


def _warmup_counts(panel, start):
    return dict(panel.filter(
        (pl.col("date") < start) &
        pl.all_horizontal(pl.col(c).is_finite() & (pl.col(c) > 0) for c in ("open", "high", "low", "close"))
    ).group_by("symbol").agg(pl.col("date").n_unique().alias("bars")).iter_rows())


def _eligible_symbols(panel, start, end, required_warmup):
    """Names usable for one research window: complete series and enough warmup.

    The rule is data-driven on purpose — no liquidity ranking, no hand-picked pool.
    """
    if panel.is_empty():
        return []
    span = panel.filter(pl.col("date").is_between(start, end))
    sessions = span["date"].n_unique()
    if not sessions:
        return []
    complete = set(
        span.group_by("symbol").agg(pl.col("date").n_unique().alias("sessions"))
        .filter(pl.col("sessions") == sessions)["symbol"].to_list()
    )
    if not complete:
        return []
    warm = _warmup_counts(panel, start)
    return sorted(symbol for symbol in complete if warm.get(symbol, 0) >= required_warmup)


def _universe_gap(panel, start, end, required_warmup, strategy_id, *, has_warmup=None):
    """Concrete reason `_eligible_symbols` kept nothing, for preflight callers."""
    if panel.is_empty():
        return "快照在该区间没有可用日线行情"
    span = panel.filter(pl.col("date").is_between(start, end))
    sessions = span["date"].n_unique()
    if not sessions:
        return f"所选区间 {start} 至 {end} 内没有交易日行情"
    complete = set(
        span.group_by("symbol").agg(pl.col("date").n_unique().alias("sessions"))
        .filter(pl.col("sessions") == sessions)["symbol"].to_list()
    )
    if not complete:
        return f"所选区间 {start} 至 {end} 共 {sessions} 个交易日，没有每个交易日都有行情的标的"
    warm = _warmup_counts(panel, start)
    best = max((warm.get(symbol, 0) for symbol in complete), default=0)
    hint = "（快照未勾选「用于策略研究」，没有冻结预热区）" if has_warmup is False else ""
    return (
        f"策略 {strategy_id} 需要至少 {required_warmup} 根预热日线，所选起点 {start} 前最多只有 {best} 根{hint}；"
        "请改用预热需求更小的策略、把研究起点后移，或重建快照并勾选「用于策略研究」"
    )


def _require_warmup(strategy, config, available, *, has_warmup=None):
    required = int(strategy.matrix_strategy.required_warmup_bars(config.params))
    if available < required:
        start = getattr(config, "start", None)
        where = f"所选起点 {start} 前" if start else "起点前"
        hint = (
            "快照未勾选「用于策略研究」，没有冻结预热区；请重建快照并勾选该选项，或改用预热需求更小的策略"
            if has_warmup is False else
            "请把研究起点后移、改用预热需求更小的策略，或重建带预热区的快照"
        )
        raise _unverified(
            ("warmup",),
            f"策略需要至少 {required} 根预热日线，{where}只有 {available} 根；{hint}",
        )
    return required


def _require_derived_inputs(fields, instruments):
    if "consecutive_limit_ups" in fields and (not instruments or any(
            parse_listing_date(row.get("listing_date")) is None for row in instruments)):
        raise _unverified(("listing_date",))


def _instrument_rows(repo, symbols):
    # A short-lived repository view avoids using stale process-cached dimensions.
    instruments = KlineRepository(repo.store).get_instruments_asset("stock")
    if not {"symbol", "name"} <= set(instruments.columns):
        raise _unverified()
    try:
        rows = (instruments.filter(pl.col("symbol").is_in(symbols)).select(
            *(pl.col(col).cast(dtype) if col in instruments.columns else pl.lit(None, dtype=dtype).alias(col)
              for col, dtype in _INSTRUMENTS.items())
        ).sort("symbol").to_dicts())
    except pl.exceptions.PolarsError as exc:
        raise _unverified() from exc
    if len(rows) != len(symbols) or any(not row["name"] for row in rows):
        raise _unverified(("instruments",))
    if any(value is not None and not math.isfinite(value)
           for row in rows for value in row.values() if isinstance(value, float)):
        raise _unverified(("instruments",))
    return rows


def _freeze_share_history(repo, symbols, fields, panel, start, end):
    """Freeze and validate PIT share evidence required by this research plan."""
    required_fields = sorted(set(fields) & _INSTRUMENT_FIELDS)
    if not required_fields:
        return {"records": [], "sha256": json_digest([])}
    try:
        history = repo.get_historical_shares()
        required = {"symbol", "period_end", "announce_date", "total_shares", "float_shares"}
        if history.is_empty() or not required <= set(history.columns):
            raise _unverified([f"historical_{field}" for field in required_fields])
        provenance = [name for name in (
            "source", "source_url", "source_sha256", "source_md5", "catalog_sha256", "source_share_unit",
        )
                      if name in history.columns]
        records = history.filter(pl.col("symbol").cast(pl.String).is_in(symbols)).select(
            "symbol", "period_end", "announce_date", "total_shares", "float_shares", *provenance,
        ).to_dicts()
    except BacktestJobError:
        raise
    except Exception as exc:
        raise _unverified([f"historical_{field}" for field in required_fields]) from exc

    normalized = []
    by_effective_day = {}
    for raw in records:
        symbol = str(raw["symbol"])
        announce = raw["announce_date"]
        period_end = raw["period_end"]
        if isinstance(announce, str):
            announce = date.fromisoformat(announce[:10])
        if isinstance(period_end, str):
            period_end = date.fromisoformat(period_end[:10])
        if not isinstance(announce, date) or not isinstance(period_end, date) or announce > end:
            continue
        try:
            total = float(raw["total_shares"])
            floating = float(raw["float_shares"])
        except (TypeError, ValueError) as exc:
            raise _unverified([f"historical_{field}" for field in required_fields]) from exc
        if not math.isfinite(total) or not math.isfinite(floating) or total <= 0 or floating <= 0 or total < floating:
            raise _unverified([f"historical_{field}" for field in required_fields])
        item = {"symbol": symbol, "period_end": period_end.isoformat(),
                "announce_date": announce.isoformat(), "total_shares": total, "float_shares": floating}
        item.update({key: raw[key] for key in provenance})
        key = (symbol, announce)
        prior = by_effective_day.get(key)
        if prior is None:
            by_effective_day[key] = item
        elif prior["period_end"] == item["period_end"]:
            # 同一报告期重复披露必须给出相同股本，否则视为数据冲突。
            if any(prior[name] != item[name] for name in ("total_shares", "float_shares")):
                raise _unverified([f"historical_{field}" for field in required_fields])
        elif period_end.isoformat() > prior["period_end"]:
            # 同一公告日可能同时披露多个报告期（年报+一季报），取最新报告期口径。
            by_effective_day[key] = item
    normalized = [by_effective_day[key] for key in sorted(by_effective_day)]

    # An announcement becomes usable on the next observed trading day, never
    # on its announcement date (which could be after the market close).
    valid_days = (panel.filter(
        pl.col("date").is_between(start, end)
        & pl.all_horizontal(pl.col(name).cast(pl.Float64, strict=False).is_finite()
                            for name in ("open", "high", "low", "close"))
    ).select("symbol", "date").unique().to_dicts())
    announcements = {}
    for item in normalized:
        announcements.setdefault(item["symbol"], []).append(date.fromisoformat(item["announce_date"]))
    for days in announcements.values():
        days.sort()
    missing = set()
    for row in valid_days:
        symbol = str(row["symbol"])
        trade_day = row["date"]
        if isinstance(trade_day, str):
            trade_day = date.fromisoformat(trade_day[:10])
        if bisect_left(announcements.get(symbol, []), trade_day) == 0:
            missing.update(required_fields)
    if missing:
        raise _unverified([f"historical_{field}" for field in sorted(missing)])
    return {"records": normalized, "sha256": json_digest(normalized)}


def _apply_frozen_share_history(panel, records):
    """Add date-varying PIT share fields using only the plan's frozen records."""
    if not records:
        return panel
    by_symbol = {}
    for row in records:
        by_symbol.setdefault(row["symbol"], []).append(row)
    for rows in by_symbol.values():
        rows.sort(key=lambda item: (item["announce_date"], item["period_end"]))
    announce_days = {
        symbol: [date.fromisoformat(item["announce_date"]) for item in rows]
        for symbol, rows in by_symbol.items()
    }
    resolved = []
    for row in panel.select("symbol", "date").to_dicts():
        symbol, trade_day = str(row["symbol"]), row["date"]
        if isinstance(trade_day, str):
            trade_day = date.fromisoformat(trade_day[:10])
        rows = by_symbol.get(symbol, [])
        index = bisect_left(announce_days.get(symbol, []), trade_day) - 1
        selected = rows[index] if index >= 0 else None
        resolved.append({"symbol": symbol, "date": trade_day,
                         "total_shares": selected["total_shares"] if selected else None,
                         "float_shares": selected["float_shares"] if selected else None})
    dynamic = pl.DataFrame(resolved, schema={"symbol": pl.String, "date": pl.Date,
                                             "total_shares": pl.Float64, "float_shares": pl.Float64})
    base = panel.drop([name for name in ("total_shares", "float_shares") if name in panel.columns])
    return base.join(dynamic, on=["symbol", "date"], how="left", maintain_order="left")


class _FrozenInstruments:
    """Only the strategy matrix reader's stock dimension; no mutable repo fallback."""

    def __init__(self, data_dir, rows):
        self.store = SimpleNamespace(data_dir=data_dir)
        self._frame = pl.DataFrame(rows, schema=_INSTRUMENTS)

    def get_instruments_asset(self, asset_type):
        if asset_type != "stock":
            raise _unverified()
        return self._frame


def _factor_definitions(data_dir, factor_ids):
    definitions = []
    for name in factor_calculation_order(factor_ids):
        spec = get_factor(name)
        if name.startswith("uf_"):
            definition = factor_store.load_one(data_dir, name)
            if not isinstance(definition, dict) or definition.get("id") != name:
                raise _unverified()
            definitions.append(definition)
        elif name not in _BARS | INDICATOR_COLUMNS or (spec is not None and spec.kind != "base"):
            raise _unverified()
    return definitions


@contextmanager
def _reopen_factors(factor_ids, definitions):
    with isolated_registry() as registry:
        # Do not allow a missing persisted custom factor to resolve through a live entry.
        for key in [key for key in registry if key.startswith(("uf_", "cf_"))]:
            del registry[key]
        for definition in definitions:
            if (definition.get("lang", "dsl") != "dsl" or definition.get("data_contract") is not None
                    or definition.get("kind", "custom") != "custom"):
                raise _unverified()
            spec = factor_store.register_definition(definition)
            # Group keys are implicit runtime reads, not regular DSL column dependencies.
            if dsl.compile_formula(spec.formula_text).group_keys:
                raise _unverified()
        saved_ids = {item["id"] for item in definitions}
        for name in factor_calculation_order(factor_ids):
            spec = get_factor(name)
            if name in _BARS | INDICATOR_COLUMNS and (spec is None or (spec.kind == "base" and not spec.pit)):
                continue
            if spec is None or name not in saved_ids or "stock" not in spec.asset_types:
                raise _unverified()
        yield


class NativeResearchAdapters:
    """Bounded TSP-native execution over frozen research inputs."""

    def __init__(self, data_dir: Path, engine: StrategyEngine, repo: KlineRepository,
                 *, factor_evidence: evidence.FactorEvidenceSource | None = None):
        self.data_dir = data_dir
        self.engine = engine
        self.repo = repo
        self.factor_evidence = factor_evidence

    def discover_strategies(self):
        for strategy in sorted(self.engine.strategy_definitions(), key=lambda s: s.meta['id']):
            if _matrix_candidate(strategy):
                yield {'id': strategy.meta['id'], 'label': strategy.meta.get('name', strategy.meta['id']),
                       'preflight_required': True}

    def describe_factors(self, pool_probe):
        """Discover reopenable definitions, never infer pool history from snapshot symbols."""
        pool = None
        if pool_probe:
            probe = FactorPoolProbe.model_validate(pool_probe)
            if not 0 <= (probe.end - probe.start).days <= _MAX_DAYS or len(set(probe.symbols)) != len(probe.symbols):
                raise ValueError("Invalid pool window or symbols")
            open_research_daily_snapshot(self.data_dir, snapshot_ref=probe.snapshot_ref.model_dump(), symbols=probe.symbols,
                                         start=probe.start, end=probe.end)
            axis, calendar_ref = evidence.calendar(self.factor_evidence, probe.start, probe.end)
            signals = [d.isoformat() for d in probe.signal_dates]
            if sorted(set(signals)) != signals or not set(signals) <= set(axis):
                raise ValueError("Signal dates must be distinct ordered trading sessions")
            _, membership_ref = evidence.membership(self.factor_evidence, probe.research_series, signals, probe.symbols)
            pool = {"research_series": probe.research_series, "snapshot_ref": probe.snapshot_ref.model_dump(mode="json"),
                    "signal_dates": signals, "calendar": calendar_ref, "historical_membership": membership_ref}
        items = []
        for spec in registry.all_factors(asset_type="stock"):
            try:
                definitions = _factor_definitions(self.data_dir, [spec.id])
                version = registered_factor_version([spec.id])
                with _reopen_factors([spec.id], definitions):
                    if registered_factor_version([spec.id]) != version:
                        continue
            except (BacktestJobError, ValueError):
                continue
            items.append({"id": spec.id, "label": spec.label, "definition_version": version})
        return {"items": items, "verified_pool": pool, "pool_verification_available": self.factor_evidence is not None}

    def resolve(self, request):
        strict_plan = None

        def dependencies(inputs):
            nonlocal strict_plan
            versions = {"execution_inputs": _CONTRACT}
            if inputs.factor_mode == "independent_confirmation":
                axis, calendar_ref = evidence.calendar(self.factor_evidence, inputs.start, inputs.end)
                if inputs.factor_exploration is None or inputs.research_series is None:
                    raise ValueError("独立确认须显式提交研究系列及因子候选设置")
                strict_plan = factors.prepare(inputs.factor_exploration, inputs.factor_ids or [], inputs.symbols, axis)
                eligible, membership_ref = evidence.membership(
                    self.factor_evidence, inputs.research_series,
                    [label["signal"] for label in strict_plan["labels"]], inputs.symbols,
                )
                strict_plan = confirmation.freeze(strict_plan, inputs.research_series, eligible, calendar_ref, membership_ref)
                versions.update(calendar=calendar_ref["content_version"], historical_membership=membership_ref["content_version"])
            return versions

        def capture(inputs, snapshot):
            return self._capture(request, inputs, snapshot, strict_plan)

        def budget(payload):
            if "factor_exploration_plan" in payload:
                return EvaluationBudget(len(payload["factor_exploration_plan"]["candidates"]), 1, 0, 0, 0,
                                        factors.MAX_CANDIDATES)
            if "search" not in payload:
                return EvaluationBudget(1, 1, 0, 0, 0, 2)
            final = 2 if payload["strategy_windows"]["blind"] else 0
            return EvaluationBudget(payload["search"]["trials"], 1, 1, final, 3, MAX_CANDIDATES + 6)

        return make_research_input_resolver(
            self.data_dir, self.engine, plan_payload_budget=budget, resolve_dependencies=dependencies,
            capture_execution_payload=capture,
        )(request)

    def _capture(self, request, inputs, snapshot, strict_plan):
        if ((inputs.symbols and (len(inputs.symbols) > _MAX_SYMBOLS
                                 or len(set(inputs.symbols)) != len(inputs.symbols)))
                or inputs.end > latest_research_end(
                    snapshot, strategy_start=inputs.start if inputs.strategy_id is not None else None)):
            raise ValueError("隔离评价超出样本范围")
        payload = {"inputs": inputs.model_dump(mode="json"), "contract": _CONTRACT, "runtime": _runtime_id()}
        if inputs.strategy_id is None:
            if inputs.research_series is not None:
                payload["factor_series_window"] = {
                    "series": inputs.research_series,
                    "start": inputs.start.isoformat(), "end": inputs.end.isoformat(),
                    "holdout_start": strict_plan["holdout"]["start"] if strict_plan is not None else None,
                    "holdout_end": strict_plan["holdout"]["end"] if strict_plan is not None else None,
                }
            if inputs.factor_exploration is not None:
                if set(request) - set(ResearchInputs.model_fields):
                    raise ValueError("探索不支持搜索或未知因子设置")
                return self._capture_exploration(inputs, snapshot, payload, strict_plan)
            if set(request) - set(ResearchInputs.model_fields) or len(inputs.factor_ids) != 1:
                raise ValueError("隔离评价仅支持显式提交一个已有因子")
            definitions = _factor_definitions(self.data_dir, inputs.factor_ids)
            version = registered_factor_version(inputs.factor_ids)
            with _reopen_factors(inputs.factor_ids, definitions):
                if registered_factor_version(inputs.factor_ids) != version:
                    raise _unverified()
            return {**payload, "factor_definitions": definitions, "factor_version": version}

        if set(request) - (set(ResearchInputs.model_fields) | SEARCH_KEYS | windows.WINDOW_KEYS):
            raise ValueError("包含未知的策略研究设置")
        saved = _strategy_source(self.engine.get(inputs.strategy_id).file_path)
        strategy = _reopen_strategy(saved).get(inputs.strategy_id)
        domain = strategy_parameter_domain(self.data_dir, strategy)
        if domain != strategy_parameter_domain(self.data_dir, self.engine.get(inputs.strategy_id)):
            raise _unverified()
        search = strategy_search_plan(request, domain)
        settings = windows.evaluation_settings(request)
        if search["objective"] == "balanced" or settings["mode"] != "full":
            raise BacktestJobError(
                "RESEARCH_DEPENDENCIES_UNVERIFIED",
                "上游回测引擎尚不提供账户事件证据；仅支持整段收益或回撤研究",
                missing=["account_activity"],
            )
        search["rules_version"] = research_qd_objectives.EQUITY_RULES_VERSION
        overrides = strategy_config.load_override(self.data_dir, inputs.strategy_id)
        baseline = StrategyBacktestService._normalize_params(
            StrategyEngine.resolve_params(strategy, overrides=overrides), strategy,
        )
        configs = []
        broad = None
        if not inputs.symbols:
            # No symbol list means the frozen snapshot's whole universe; keep only the
            # names that pass the data checks so the plan stays reproducible.
            broad = _strategy_panel(snapshot, inputs)
            required = int(strategy.matrix_strategy.required_warmup_bars(baseline))
            kept = _eligible_symbols(broad, inputs.start, inputs.end, required)
            if not kept:
                raise ValueError(_universe_gap(
                    broad, inputs.start, inputs.end, required, inputs.strategy_id,
                    has_warmup=snapshot.scope.evaluation_start is not None,
                ))
            inputs = inputs.model_copy(update={"symbols": kept})
            payload["inputs"] = inputs.model_dump(mode="json")
        panel = (
            broad.filter(pl.col("symbol").is_in(inputs.symbols))
            if broad is not None else _strategy_panel(snapshot, inputs)
        )
        available = _available_warmup(panel, inputs)
        needed = set()
        warmup = 0
        accepted: set[str] = set()
        for index, candidate in enumerate(({}, *request.get("candidates", []))):
            parameters = _effective_candidate(strategy, baseline, candidate)
            key = json_digest(parameters)
            if key in accepted or (index and parameters == baseline):
                raise ValueError("显式候选经原生参数归一化后与基线相同或重复")
            accepted.add(key)
            config = StrategyBacktestConfig(
                strategy_id=inputs.strategy_id, symbols=inputs.symbols, start=inputs.start, end=inputs.end,
                mode="position", snapshot=inputs.snapshot_ref, params=parameters, overrides=overrides,
            )
            needed.update(_require_matrix_dependencies(strategy, config))
            warmup = max(warmup, _require_warmup(
                strategy, config, available,
                has_warmup=snapshot.scope.evaluation_start is not None,
            ))
            configs.append(encode_backtest_config(config))
        formal = panel.filter(pl.col("date") >= inputs.start)
        if set(formal["symbol"].unique()) != set(inputs.symbols):
            raise ValueError("研究区间缺少所选标的行情")
        instruments = _instrument_rows(self.repo, inputs.symbols)
        _require_derived_inputs(needed, instruments)
        share_history = _freeze_share_history(
            self.repo, inputs.symbols, needed, panel, inputs.start, inputs.end,
        )
        axis = sorted(map(str, formal["date"].unique()))
        window_plan = windows.freeze_windows(settings, axis, warmup)
        config = _decode_backtest_config(configs[0])
        window_plan["stress"]["fees"] = [windows.cost_schedule(config, m) for m in windows.MULTIPLIERS]
        return {**payload, "strategy": saved, "configs": configs, "search": search, "domain": domain,
                "strategy_windows": window_plan,
                "instruments": instruments, "share_history": share_history}

    def _capture_exploration(self, inputs, snapshot, payload, plan):
        settings = inputs.factor_exploration
        roots = inputs.factor_ids or []
        if plan is None:
            panel = snapshot.read_panel(None, inputs.symbols, inputs.start, inputs.end, set())
            axis = sorted(map(str, panel["date"].unique()))
            plan = factors.prepare(settings, roots, inputs.symbols, axis)
        drafts = settings.model_dump(mode="json")["drafts"]
        if any(get_factor(name) is not None for name in drafts):
            raise ValueError("草稿不得覆盖已登记因子")
        compiled, dependencies = factors.compile_drafts(drafts, _BARS | INDICATOR_COLUMNS)
        names = sorted(set(roots) | dependencies)
        definitions = _factor_definitions(self.data_dir, names)
        if plan["mode"] == "independent_confirmation" and (
            any(item.cross_sectional for item in compiled.values())
            or any(dsl.compile_formula(item["formula"]).cross_sectional for item in definitions)
        ):
            # Native cross-sectional DSL materializes across all loaded symbols,
            # not point-in-time eligible sets. Fixed combination ranks below do
            # use those sets. Do not silently admit a different DSL population.
            raise BacktestJobError("RESEARCH_DEPENDENCIES_UNVERIFIED", "严格确认暂不支持无法按历史资格计算的截面 DSL")
        version = _factor_exploration_version(names, drafts)
        with _reopen_factors(names, definitions):
            if _factor_exploration_version(names, drafts) != version:
                raise _unverified()
        plan["definition_version"] = version
        return {**payload, "factor_definitions": definitions, "factor_materialization": names,
                "factor_exploration_plan": plan, "factor_exploration_version": version}

    def _run_exploration(self, payload, panel, formal, snapshot_id, guard):
        plan = payload["factor_exploration_plan"]
        names, settings = payload["factor_materialization"], payload["inputs"]["factor_exploration"]
        drafts = settings["drafts"]
        strict = plan["mode"] == "independent_confirmation"
        if not strict and sorted(map(str, formal["date"].unique())) != plan["observation_axis"]:
            raise BacktestJobError("PLAN_INPUT_DRIFT", "冻结因子观测轴已变化")
        values = None
        with _reopen_factors(names, payload["factor_definitions"]):
            if _factor_exploration_version(names, drafts) != payload["factor_exploration_version"]:
                raise BacktestJobError("PLAN_INPUT_DRIFT", "无法重开已冻结的因子版本")
            compiled, required = factors.compile_drafts(drafts, _BARS | INDICATOR_COLUMNS)
            if not required <= set(names):
                raise _unverified()

            def evaluate(candidate):
                nonlocal values
                if values is None and panel.is_empty():
                    values = {}
                if values is None:
                    frame = factor_backtest.FactorBacktestService._compute_missing_factors(
                        panel.sort(["symbol", "date"]), set(names), assume_sorted=True,
                    )
                    if set(names) - set(frame.columns):
                        raise BacktestJobError("RESEARCH_EXECUTION_FAILED", "冻结因子值未物化")
                    frame = factors.open_values(frame, compiled)
                    selected = sorted({row["factor_id"] for row in plan["candidates"] if row["kind"] == "single"})
                    start, end = map(date.fromisoformat, (plan["observation_axis"][0], plan["observation_axis"][-1]))
                    values = factors.prepare_rows(frame.filter(pl.col("date").is_between(start, end))
                                                  .select("symbol", "date", *sorted({"open", *selected})))
                evaluator = confirmation.evaluate if strict else factors.evaluate
                return evaluator(candidate, plan, values)

            items = [guard.evaluate(partial(evaluate, row)) for row in plan["candidates"]]
        if strict:
            return [{"kind": "factor_confirmation_plan", "snapshot_id": snapshot_id, "plan": plan,
                     "confirmation_summary": confirmation.adjust(items)}, *items]
        return [{"kind": "factor_exploration_plan", "snapshot_id": snapshot_id, "plan": plan}, *items]

    def run(self, plan, guard):
        payload = plan.execution_payload()
        if (not payload or payload.get("contract") != _CONTRACT
                or payload.get("runtime") != _runtime_id()):
            raise BacktestJobError("PLAN_INPUT_DRIFT", "无法重开冻结执行版本")
        inputs = ResearchInputs.model_validate(payload["inputs"])
        try:
            source = open_research_daily_snapshot(
                self.data_dir, snapshot_ref=payload["inputs"]["snapshot_ref"], start=inputs.start,
                end=inputs.end, symbols=inputs.symbols,
            )
            # Read before reserving an evaluation so missing/corrupt snapshot
            # data cannot enter either evaluator. Keep the same frame for execution.
            strict = inputs.factor_mode == "independent_confirmation"
            options = {"allow_missing_symbols": True} if strict else {}
            panel = (_strategy_panel(source, inputs) if inputs.strategy_id is not None else
                     source.read_panel(None, inputs.symbols, source.scope.first_evaluation_day, inputs.end, set(), **options))
            formal = panel.filter(pl.col("date").is_between(inputs.start, inputs.end))
            if strict and set(map(str, formal["date"].unique())) - set(payload["factor_exploration_plan"]["observation_axis"]):
                raise ValueError("冻结行情含有核查日历之外的交易日")
            if not strict and set(formal["symbol"].unique()) != set(inputs.symbols):
                raise ValueError("研究区间缺少所选标的行情")
        except (ValueError, OSError) as exc:
            raise BacktestJobError("PLAN_INPUT_DRIFT", "无法重开已冻结的行情") from exc
        if inputs.strategy_id is None:
            if "factor_exploration_plan" in payload:
                return self._run_exploration(payload, panel, formal, source.ref.snapshot_id, guard)
            with _reopen_factors(inputs.factor_ids, payload["factor_definitions"]):
                if registered_factor_version(inputs.factor_ids) != payload["factor_version"]:
                    raise BacktestJobError("PLAN_INPUT_DRIFT", "无法重开已冻结的因子版本")
                result = guard.evaluate(lambda: factor_backtest.FactorBacktestService._compute_missing_factors(
                    panel, set(inputs.factor_ids), assume_sorted=True,
                ))
            return [{"kind": "native_factor_values", "snapshot_id": source.ref.snapshot_id,
                     "rows": _json_value(result.filter(pl.col("date").is_between(inputs.start, inputs.end))
                     .select("symbol", pl.col("date").cast(pl.String), *inputs.factor_ids).to_dicts())}]

        frozen_repo = _FrozenInstruments(self.data_dir, payload["instruments"])
        engine = _reopen_strategy(payload["strategy"])
        share_history = payload.get("share_history", {"records": [], "sha256": json_digest([])})
        share_records = share_history.get("records", [])
        if json_digest(share_records) != share_history.get("sha256"):
            raise BacktestJobError("PLAN_INPUT_DRIFT", "冻结历史股本证据摘要不匹配")
        if share_records:
            panel = _apply_frozen_share_history(panel, share_records)
        frozen_source = _OpenedPanel(source, panel, frozen_repo.get_instruments_asset("stock"))
        service = StrategyBacktestService(BacktestEngine(frozen_repo, snapshot=frozen_source), engine)
        config_list = [_decode_backtest_config(raw) for raw in payload["configs"]]
        strategy = engine.get(inputs.strategy_id)
        available = _available_warmup(panel, inputs)
        for config in config_list:
            _require_warmup(strategy, config, available,
                            has_warmup=source.scope.evaluation_start is not None)
            _require_derived_inputs(_require_matrix_dependencies(strategy, config), payload["instruments"])
        policy = BacktestResultPolicy(
            include_benchmark=False, include_monte_carlo=False, include_strategy_info=False,
            include_per_symbol_stats=False, include_return_distribution=False,
        )
        expected_dates = tuple(map(str, formal["date"].unique().sort().to_list()))
        search = payload["search"]

        window_plan = payload["strategy_windows"]
        if list(expected_dates) != window_plan["axis"]:
            raise BacktestJobError("PLAN_INPUT_DRIFT", "冻结账户日期轴已变化")

        # Each call has an isolated account; only the two slices of one
        # development call share positions and cash.
        def evaluate(config, kind="candidate", embargo=()):
            result = guard.evaluate(partial(service.run, config, result_policy=policy))
            start, end = str(config.start), str(config.end)
            axis = [day for day in expected_dates if start <= day <= end]
            if result.error or not result.equity_curve:
                raise BacktestJobError("RESEARCH_EXECUTION_FAILED", "上游引擎未返回可核查的完整权益")
            activity = project_account_activity(None, start=start, end=end, expected_dates=expected_dates)
            scoring = research_qd_objectives.score_account(
                search["objective"], result.equity_curve, config.initial_capital, activity, expected_dates=axis,
            )
            if scoring["score"] is None:
                raise BacktestJobError("RESEARCH_EXECUTION_FAILED", "上游权益曲线与冻结评价区间不一致")
            return {"kind": kind, "run_id": result.run_id, "config": result.config, "parameters": config.params,
                    "stats": _json_value(result.stats), "equity_curve": _json_value(result.equity_curve),
                    "trades": _json_value(result.trades), "verified_equity_dates": axis,
                    "account_activity": {**activity, "schema_version": 1, "source": None,
                                         "unavailable_reason": "ACCOUNT_ACTIVITY_UNVERIFIED"},
                    "qd_scoring": scoring}

        segmented = window_plan["train"] is not None
        embargo = window_plan["embargo_dates"]

        def development_config(config):
            # Keep the original start (including a requested non-trading day).
            return replace(config, end=date.fromisoformat(window_plan["development"]["end"])) if segmented else config

        def development(config, kind="candidate"):
            row = evaluate(development_config(config), kind, embargo)
            if segmented:
                windows.score_development(row, window_plan, search["objective"])
            else:
                row["qd_scoring"]["account_path"] = "independent_start"
            return row

        guard.note_diagnostics(windows.pending_stress(window_plan))
        template = config_list[0]
        results = [development(template, "baseline")]
        if search["method"] == "explicit":
            results.extend(development(config) for config in config_list[1:])
            counts = {"attempted": len(config_list) - 1, "duplicate_or_baseline": 0, "rejected": 0}
        else:
            warmup_rejected = 0

            def prepare(overrides):
                nonlocal warmup_rejected
                try:
                    parameters = _effective_candidate(strategy, template.params, overrides)
                except ValueError:
                    return None
                if parameters == template.params:
                    return None
                config = replace(template, params=parameters)
                try:
                    warmup = _require_warmup(
                        strategy, config, available,
                        has_warmup=source.scope.evaluation_start is not None,
                    )
                    if segmented and min(120, warmup) > window_plan["train"]["bars"]:
                        return None
                    fields = _require_matrix_dependencies(strategy, development_config(config))
                    _require_derived_inputs(fields, payload["instruments"])
                except BacktestJobError as exc:
                    if exc.code != "RESEARCH_DEPENDENCIES_UNVERIFIED":
                        raise
                    if "warmup" in exc.missing:
                        warmup_rejected += 1
                    return None
                return config

            candidates, counts = auto_search(search, payload["domain"], development, prepare, guard.checkpoint)
            counts["warmup_rejected"] = warmup_rejected
            results.extend(candidates)
        if segmented:
            ranked = windows.select_development(results, window_plan)
            windows.attach_segmented_summary(results, ranked, search, counts)
        else:
            attach_ranking(results, search, counts)
            ranked = sorted((row for row in results[1:] if row["qd_scoring"]["rank"] is not None),
                            key=lambda row: row["qd_scoring"]["rank"])
        results[0]["inferred_parameter_sources"] = inferred_parameter_sources(payload["domain"], plan.request())
        results[0]["window_report"] = windows.run_diagnostics(
            search, window_plan, ranked, results, development_config(template), evaluate, guard,
        )
        return results


def _factor_exploration_version(names, drafts):
    registered = [name for name in names if get_factor(name) is not None]
    return json_digest({"registered": registered_factor_version(registered) if registered else None,
                        "materialization": names, "drafts": drafts})


def _effective_candidate(strategy, baseline, overrides):
    params = StrategyBacktestService._normalize_params({**baseline, **overrides}, strategy)
    if any(params[name] != value for name, value in overrides.items()):
        raise ValueError("候选值无法按提交口径传入原生评价器")
    return params


def _json_value(value):
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return json_scalar(value)


class _OpenedPanel:
    """Pin materialized daily inputs across all calls in one claim."""

    def __init__(self, source, panel, instruments=None):
        self.ref = source.ref
        self.scope = source.scope
        self.validate_config = source.validate_config
        self._panel = panel
        self._instruments = instruments
        self._derived = {}

    def read_panel(self, _repo, symbols, start, end, fields):
        wanted = set(fields)
        # Daily PIT columns in the frozen panel take precedence over today's
        # instrument snapshot; only static dimensions are projected from it.
        projected = (wanted & _INSTRUMENT_FIELDS) - set(self._panel.columns)
        supported = set(self._panel.columns) | {"name", "signal_limit_up", "signal_limit_down"}
        # Turnover must not be admitted even if a future panel carries that column.
        missing = (wanted - supported - _INSTRUMENT_FIELDS - _DERIVED) | (wanted & {"turnover_rate"})
        if self._instruments is None:
            missing |= projected
        if missing:
            raise _unverified(sorted(missing))
        frame = self._panel
        # Cache only causal columns computed over the bounded frozen prefix.
        for column in sorted(wanted & _DERIVED):
            if column not in self._derived:
                if column == "consecutive_limit_ups":
                    rows = self._instruments.to_dicts() if self._instruments is not None else []
                    _require_derived_inputs({column}, rows)
                    derived = pipeline.compute_limit_signals(
                        self._panel, self._instruments, needed={column}, include_custom_signals=False,
                    )
                    # Join by key: the instrument join need not preserve frame order.
                    self._derived[column] = derived.select("symbol", "date", column)
                else:
                    derived = pipeline.compute_indicators(self._panel, {column}, assume_sorted=True)
                    self._derived[column] = derived.select("symbol", "date", column)
            if column in frame.columns:
                frame = frame.drop(column)
            frame = frame.join(self._derived[column], on=["symbol", "date"], how="left", maintain_order="left")
        if projected:
            # Instrument dimensions come from the frozen plan, never the live repo.
            frame = frame.join(self._instruments.select("symbol", *sorted(projected)), on="symbol", how="left")
        return frame.filter(pl.col("symbol").is_in(symbols), pl.col("date").is_between(start, end))
