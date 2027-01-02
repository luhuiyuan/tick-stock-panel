"""Signal jobs backed by a frozen, explicitly released historical-facts input."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from itertools import pairwise
from pathlib import Path

from app.services.backtest_job_store import SIGNAL_JOB_KINDS, SIGNAL_KEY_PREFIX, BacktestJobStore
from app.services.performance_catalog import PerformanceCatalog, collect_signals
from app.services.performance_queue import (
    MAX_ATTEMPTS,
    MAX_CONFIRM,
    ResearchConflictError,
    verify_dependencies,
)
from app.strategy import custom_signals


@dataclass(frozen=True)
class FrozenSignalBaseline:
    # A trusted producer, not an HTTP caller, releases this only after verifying
    # historical coverage and feature/price provenance. No default release exists.
    facts: str
    sha256: str
    provenance: str
    calendar: tuple[str, ...]
    assessment: dict
    scan: dict
    local: bool = False
    local_limit_policy: str | None = None
    local_limit_rights_sha256: str | None = None

    def snapshot(self) -> tuple[str, dict]:
        from app.backtest.signal_assessment import rules_from
        from app.backtest.signal_thresholds import ScanRules

        if (not self.provenance.strip() or not Path(self.facts).suffix == '.parquet'
                or len(self.sha256) != 64 or any(c not in '0123456789abcdef' for c in self.sha256)):
            raise ValueError('缺少可核验的冻结历史基准')
        calendar = [date.fromisoformat(day) for day in self.calendar]
        if not calendar or calendar != sorted(set(calendar)):
            raise ValueError('历史交易日历未冻结或无效')
        for phase in (self.assessment, self.scan):
            train, segments, rules = _phase(phase)
            rules_from(rules)
            if (not segments
                    or any(a not in calendar or b not in calendar or a > b for a, b in segments)
                    or any(a[1] >= b[0] for a, b in pairwise(segments))):
                raise ValueError('初检和扫参窗口必须在冻结日历内')
            if train is None:
                # 初检是整段描述统计：指标预热用窗口外行情，不再从窗口里扣训练段。
                if not self.local:
                    raise ValueError('正式初检基准必须冻结训练段')
            elif train not in calendar or train >= segments[0][0]:
                raise ValueError('初检和扫参的训练段必须早于其后的评估段')
        # 初检现在是描述统计（预热后整段），不再独占数据；扫参只需在自己的训练段与
        # 复核段之间保持隔离，上面的 train < 首个验证段 已覆盖这一点。
        ScanRules(**self.scan['limits'])
        raw = {'facts': self.facts, 'dependencies': {self.facts: self.sha256}, 'provenance': self.provenance,
               'calendar': self.calendar, 'assessment': self.assessment, 'scan': self.scan}
        if self.local:
            raw['local'] = True
        if self.local and self.local_limit_policy:
            raw['local_limit_policy'] = self.local_limit_policy
            if self.local_limit_rights_sha256:
                raw['local_limit_rights_sha256'] = self.local_limit_rights_sha256
        encoded = json.dumps(raw, sort_keys=True, allow_nan=False, ensure_ascii=False).encode()
        digest = hashlib.sha256(encoded).hexdigest()
        if self.local:
            digest = 'local:' + digest
        return digest, json.loads(encoded)


def _phase(data):
    """初检不再切训练段（整段统计），`train_start` 允许为空；扫参仍必须给定起点。"""
    start = data.get('train_start')
    return (date.fromisoformat(start) if start else None,
            [(date.fromisoformat(a), date.fromisoformat(b)) for a, b in data['validation_segments']], data['rules'])


def signal_key(kind, sequence):
    return f'{SIGNAL_KEY_PREFIX}{kind}:{sequence}'


class SignalJobs:
    def __init__(self, store: BacktestJobStore):
        self.store = store

    def reconcile(self, objects, baseline: FrozenSignalBaseline, *, limit: int = 10) -> int:
        """Called by the queue owner when a verified baseline is available."""
        if not 1 <= limit <= MAX_CONFIRM:
            raise ValueError('初检补派数量超限')
        version, locked = baseline.snapshot()
        entries = [entry for entry in objects if entry[0] == "signal"]
        present = {entry[1] for entry in entries}
        PerformanceCatalog(self.store)
        from app.services import preferences

        preferences.set_performance_signal_baseline(version)
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            obsolete = [row[0] for row in db.execute(
                "SELECT object_id FROM performance_versions WHERE kind='signal' AND is_current=1")
                if row[0] not in present]
            for object_id in obsolete:
                db.execute("UPDATE performance_versions SET is_current=0 "
                           "WHERE kind='signal' AND object_id=? AND is_current=1", (object_id,))
            pending = []
            for entry in entries:
                sequence = PerformanceCatalog._record(db, entry, None)
                _, key, name, daily, payload = entry
                if not daily or payload.get('enabled') is False:
                    continue
                pending.append((sequence, key, name, payload))
            dispatched = 0
            active = db.execute("""SELECT COUNT(*) FROM jobs WHERE kind='signal_assessment'
                AND state IN ('queued','running','cancelling')""").fetchone()[0]
            for sequence, key, name, payload in sorted(pending, reverse=True):
                if dispatched + active >= limit:
                    break
                config = {'sequence': sequence, 'signal_id': key, 'name': name, 'baseline_version': version,
                          'baseline': locked, 'signal': {**payload, 'id': key, 'name': name}}
                dispatched += self._enqueue(db, 'signal_assessment', config)
            db.commit()
            return dispatched

    def assess(self, entry, baseline: FrozenSignalBaseline) -> dict:
        """用户在列表上手动发起一次初检; 每次都新建任务, 以保留历史报告。"""
        from uuid import uuid4

        from app.services.backtest_job_store import now

        kind, key, name, daily, payload = entry
        if kind != 'signal':
            raise ResearchConflictError('该对象不是信号')
        if not daily:
            raise ResearchConflictError('分钟信号仅支持手动回测，不运行初检')
        if payload.get('enabled') is False:
            raise ResearchConflictError('该信号已停用，未运行初检')
        version, locked = baseline.snapshot()
        PerformanceCatalog(self.store)
        from app.services import preferences

        preferences.set_performance_signal_baseline(version)
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            sequence = PerformanceCatalog._record(db, entry, None)
            prior = db.execute('SELECT check_job_id FROM performance_versions WHERE sequence=?', (sequence,)).fetchone()
            if prior is not None:
                state = db.execute('SELECT state FROM jobs WHERE id=?', (prior[0],)).fetchone()
                if state is not None and state[0] in ('queued', 'running', 'cancelling'):
                    db.rollback()
                    return {'job_id': prior[0], 'status': state[0], 'reused': True}
            config = {'sequence': sequence, 'signal_id': key, 'name': name, 'baseline_version': version,
                      'baseline': locked, 'signal': {**payload, 'id': key, 'name': name}}
            job_id = uuid4().hex[:20]
            from app.services.remote_dispatch import dispatch_for_job

            db.execute('''INSERT INTO jobs (id,request_key,kind,state,config,created_at,dispatch)
                VALUES (?,?,?,'queued',?,?,?)''',
                (job_id, f"{signal_key('signal_assessment', sequence)}:manual:{uuid4().hex[:12]}",
                 'signal_assessment', json.dumps(config, allow_nan=False, ensure_ascii=False), now(),
                 dispatch_for_job('signal_assessment', config)))
            db.execute('UPDATE performance_versions SET check_job_id=?,check_baseline=?,check_reason=NULL '
                       'WHERE sequence=?', (job_id, version, sequence))
            db.commit()
        return {'job_id': job_id, 'status': 'queued', 'reused': False}

    @staticmethod
    def _enqueue(db, kind, config):
        from uuid import uuid4

        from app.services.backtest_job_store import now

        from app.services.remote_dispatch import dispatch_for_job

        return db.execute('''INSERT OR IGNORE INTO jobs (id,request_key,kind,state,config,created_at,dispatch)
            VALUES (?,?,?,'queued',?,?,?)''', (uuid4().hex[:20], signal_key(kind, config['sequence']), kind,
                                          json.dumps(config, allow_nan=False, ensure_ascii=False), now(),
                                          dispatch_for_job(kind, config))).rowcount

    def retry(self, job_id: str) -> dict:
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            job = db.execute('SELECT kind,state,result_path,error,retry_count FROM jobs WHERE id=?', (job_id,)).fetchone()
            if (not job or job[0] not in SIGNAL_JOB_KINDS or job[1] not in {'failed', 'cancelled', 'interrupted'}
                    or job[2]):
                raise ResearchConflictError('只有未发布结果的失败、取消或中断任务可以重跑')
            attempt = int(job[4] or 0) + 1
            if attempt >= MAX_ATTEMPTS:
                raise ResearchConflictError('已达到任务重跑上限')
            from app.services.remote_dispatch import dispatch_for_job

            db.execute("""UPDATE jobs SET state='queued',progress='[]',started_at=NULL,finished_at=NULL,
                error=NULL,duration_ms=NULL,dispatch=?,worker_id=NULL,worker_lease_until=NULL,
                worker_heartbeat_at=NULL,worker_data_revision=NULL,retry_count=? WHERE id=?""",
                (dispatch_for_job(), attempt, job_id))
            db.commit()
        return {'job_id': job_id, 'status': 'queued', 'reused': True}

    def confirm(self, versions: list[int], baseline: FrozenSignalBaseline | None) -> list[dict]:
        from app.backtest.signal_thresholds import identify_thresholds

        unique = list(dict.fromkeys(versions))
        if not 1 <= len(unique) <= MAX_CONFIRM:
            raise ResearchConflictError('每批请确认 1 至 20 个信号扫参任务')
        PerformanceCatalog(self.store)
        active = baseline.snapshot()[0] if baseline is not None else None
        jobs = []
        live = None
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            for sequence in unique:
                key = signal_key('signal_scan', sequence)
                existing = db.execute('SELECT id,state FROM jobs WHERE request_key=?', (key,)).fetchone()
                if not existing:
                    if live is None:
                        live = {entry[1]: entry for entry in collect_signals(self.store.root.parent)}
                    source = db.execute('''SELECT j.config,j.metrics,v.fingerprint FROM jobs j
                        JOIN performance_versions v ON v.sequence=? AND v.kind='signal' AND v.is_current=1
                        WHERE j.request_key=? AND j.state='succeeded' ''',
                                        (sequence, signal_key('signal_assessment', sequence))).fetchone()
                    if not source:
                        raise ResearchConflictError('信号版本已变化，或初检还未完成')
                    config, metrics = (json.loads(value) for value in source[:2])
                    locked_baseline = config.get('baseline_version')
                    if active is not None and locked_baseline != active:
                        raise ResearchConflictError('信号或基准已换版，请等待当前版本初检')
                    try:
                        verify_dependencies(self.store.root.parent, config['baseline']['dependencies'])
                    except (KeyError, ResearchConflictError) as exc:
                        raise ResearchConflictError('初检锁定的数据已缺失或变化，无法安全扫参') from exc
                    entry = live.get(config['signal_id'])
                    if (not entry or not entry[3] or entry[4].get('enabled') is False
                            or PerformanceCatalog.signal_fingerprint(entry, locked_baseline) != source[2]):
                        raise ResearchConflictError('信号已变更、停用或归档，请等待新版本初检')
                    if (metrics.get('outcome') not in {'ok'} or not identify_thresholds(config['signal'])):
                        raise ResearchConflictError('只有样本充足且存在明确数值门槛的信号可以扫参')
                    self._enqueue(db, 'signal_scan', config)
                    existing = db.execute('SELECT id,state FROM jobs WHERE request_key=?', (key,)).fetchone()
                jobs.append({'version': str(sequence), 'job_id': existing[0], 'status': existing[1]})
            db.commit()
        return jobs


def run_signal_job(kind, config, data_dir, progress, cancel_event, *, detail_path=None):
    import polars as pl

    from app.backtest.signal_assessment import assess_signal, rules_from
    from app.backtest.signal_thresholds import ScanRules, scan_thresholds

    if kind not in SIGNAL_JOB_KINDS:
        raise ValueError('未知信号任务')
    locked = config['baseline']
    if cancel_event.is_set():
        return {'error': 'cancelled'}
    phase = locked['assessment' if kind == 'signal_assessment' else 'scan']
    start, segments, rules = _phase(phase)
    progress({'stage': 'read_frozen_facts'})
    verify_dependencies(data_dir, locked['dependencies'])
    signal = config['signal']
    if signal.get('factors') or any(atom and atom.get('factors') for atom in signal.get('atoms', {}).values()):
        return {'status': 'insufficient_data', 'reason': '基准未校验自定义因子版本'}
    calendar = [date.fromisoformat(d) for d in locked['calendar']]
    args = {'train_start': start, 'validation_segments': segments, 'rules': rules_from(rules)}
    expr = None
    if kind == 'signal_assessment':
        expr = custom_signals.build_expressions([signal], catalog=signal.get('atoms', {})).get(
            custom_signals.resolve_column(signal),
        )
        if expr is None:
            return {'status': 'insufficient_data', 'reason': '冻结基准缺少可复现的信号输入字段'}
    from app.services import local_signal_limits as local_limits
    from app.strategy.strict_signal_data import EVENT_FIELDS, MARKET_FIELDS
    from app.services.xdxr_ref import REL_PATH

    roots = set(expr.meta.root_names()) if expr is not None else local_feature_roots(signal)
    # 限价/严格封板事实都是 base 列, 只看显式引用不够: uf_* 因子的依赖闭包也要算进来。
    needed_roots = _dependency_closure(roots)
    fact_fields = set(local_limits.LIMITS) | EVENT_FIELDS | MARKET_FIELDS
    available = set(pl.read_parquet_schema(data_dir / locked['facts']))
    missing_facts = sorted((needed_roots & fact_fields) - available)
    needs_facts = bool(missing_facts)
    allow_facts = locked.get('local') and locked.get('local_limit_policy') == local_limits.POLICY
    if needs_facts and not allow_facts:
        return {'status': 'insufficient_data',
                'reason': f'冻结基准缺少字段且未声明推算限价口径: {"、".join(missing_facts[:4])}'}
    rights_digest = locked.get('local_limit_rights_sha256') if (allow_facts and needs_facts) else None
    if rights_digest:
        verify_dependencies(data_dir, {REL_PATH: rights_digest})
    fact_frames = None
    inference = None
    if locked.get('local') and needs_facts:
        from app.services import local_limit_facts

        progress({'stage': 'prepare_local_limit_prices'})
        try:
            facts = local_limit_facts.ensure(
                data_dir, locked['facts'], locked['dependencies'][locked['facts']],
                calendar, rights_digest, progress=progress, cancel_event=cancel_event,
            )
        except RuntimeError:
            return {'error': 'cancelled'}
        fact_frames = facts.load(needed_roots)
        inference = facts.diagnostics(calendar, start, segments)
        inference['strict_derived'] = bool(needed_roots & (EVENT_FIELDS | MARKET_FIELDS))
    panel = pl.read_parquet(data_dir / locked['facts']).sort('symbol', 'date')
    if cancel_event.is_set():
        return {'error': 'cancelled'}
    if locked.get('local'):
        panel = extend_panel_with_history(panel, data_dir, calendar, [signal])
        if cancel_event.is_set():
            return {'error': 'cancelled'}
        if fact_frames is not None:
            fact_frame, market_frame = fact_frames
            panel = panel.join(fact_frame, on=['symbol', 'date'], how='left', maintain_order='left')
            panel = panel.join(market_frame, on='date', how='left', maintain_order='left')
        if cancel_event.is_set():
            return {'error': 'cancelled'}
        # 预热行也要有交易日序号, 否则严格契约的窗口完整性会在窗口前段整段变未知;
        # 只补日历之前的日期, 日历之后的异常行仍保持未知 (fail-closed)。
        trading_dates = calendar
        extra = sorted(day for day in set(panel['date'].to_list()) - set(calendar)
                       if day < calendar[0])
        if extra:
            trading_dates = [*extra, *calendar]
        panel = local_signal_features(panel, [signal], trading_dates=trading_dates)
        # 窗口首日的触发边沿要参考窗口前最后一根的信号真值: 否则前一天已经为真的持续信号
        # 会被当成新的触发。只有初检需要 (扫参的评估段不从窗口首日开始)。
        if expr is not None:
            panel = attach_previous_signal(panel, expr, calendar[0])
        # 预热行只参与滚动窗口计算, 评估/扫参只认冻结日历内的交易日;
        # 日历之后的异常行仍原样交给评估器 fail-closed。
        panel = panel.filter(pl.col('date') >= calendar[0])
    if expr is not None and not roots <= set(panel.columns):
        missing = sorted(roots - set(panel.columns))
        return {'status': 'insufficient_data',
                'reason': f'冻结基准缺少可复现的信号输入字段: {"、".join(missing[:4])}'}
    detail_rows = None

    def save_events(events):
        from app.services.fs_utils import atomic_write_parquet

        nonlocal detail_rows
        atomic_write_parquet(events, detail_path)
        detail_rows = events.height

    if detail_path is not None:
        args['on_events'] = save_events
    progress({'stage': kind})
    if kind == 'signal_scan':
        result = scan_thresholds(signal, panel, calendar, limits=ScanRules(**phase['limits']), **args)
    else:
        # 因子/指标列只用于求信号布尔值; 评估阶段仅需事实列, 先裁列以压低峰值内存。
        from app.strategy.strict_signal_data import MARKET_INDEX

        facts = [name for name in ('symbol', 'date', 'eligible', 'entry_open', 'closing_value',
                                   MARKET_INDEX, 'signal_prev')
                 if name in panel.columns]
        panel = panel.with_columns(expr.alias('signal')).select([*facts, 'signal'])
        result = assess_signal(panel, calendar, **args)
        if inference is not None:
            result['limit_inference'] = inference
    if cancel_event.is_set():
        return {'error': 'cancelled'}
    verify_dependencies(data_dir, locked['dependencies'])
    if rights_digest:
        verify_dependencies(data_dir, {REL_PATH: rights_digest})
    if detail_rows is not None:
        result['trigger_detail_rows'] = detail_rows
    return result


def signal_job_summary(kind, config, result):
    from app.backtest.signal_thresholds import identify_thresholds

    if kind == 'signal_scan':
        return {'variants': len(result.get('variants', []))}
    inference = result.get('limit_inference')
    reason = result.get('reason')
    if inference:
        from app.services.local_signal_limits import describe

        reason = ' '.join(filter(None, (reason, describe(inference))))
    return {'outcome': result['status'], 'reason': reason,
            'primary': result.get('validation', {}).get('3'), 'trigger_detail_rows': result.get('trigger_detail_rows'),
            'horizons': result.get('validation'), 'samples': result.get('samples'),
            'segments': result.get('segments'),
            'can_scan': result['status'] == 'ok' and bool(identify_thresholds(config['signal']))}


# 本机研究基准只冻结行情与少量事实列; 其余信号输入按需补算。
# 因子只要注册在案 (built-in / uf_* 自定义 / cf_* 复合) 且依赖闭合到基准列, 就走统一物化管线,
# 不再维护一份手工白名单——白名单会让新因子默认"缺字段"。
_FEATURE_WARMUP_MAX = 200
_FEATURE_WARMUP_MIN = 5


def local_feature_roots(signal: dict) -> set[str]:
    """信号表达式引用的全部根列 (复合信号按内联后的原子展开)。"""
    return {root for expr in custom_signals.build_expressions(
        [signal], catalog=signal.get('atoms', {}),
    ).values() for root in expr.meta.root_names()}


def _dependency_closure(roots: set[str]) -> set[str]:
    """根列 + 注册表因子依赖闭包; 用于判断是否真的需要推算限价/封板事实。"""
    from app.factors.registry import factor_dependencies, get_factor

    factors = {name for name in roots if get_factor(name) is not None}
    return set(roots) | (set(factor_dependencies(factors)) if factors else set())


def local_feature_warmup(roots, extra: int = 0) -> int:
    """该信号在本机基准上需要的预热根数 (行情窗口 + 指标窗口 + 契约窗口)。"""
    from app.factors.registry import factor_warmup_bars
    from app.services.timeframe_data import MTF_ALIGNED_COLUMNS, MTF_DAILY_HISTORY_BARS

    bars = 1
    for name in roots:
        try:
            bars = max(bars, factor_warmup_bars({name}))
        except (ValueError, KeyError):
            continue
    # 跨周期因子 (uf_mtf_*) 依赖周/月线重采样列, 需要先聚合出 60 周/12 月窗口;
    # 预热根数与回测策略共用 MTF_DAILY_HISTORY_BARS, 不受默认预热带宽截断。
    if _dependency_closure(roots) & MTF_ALIGNED_COLUMNS:
        bars = max(bars, MTF_DAILY_HISTORY_BARS)
    limit = max(_FEATURE_WARMUP_MAX, bars)
    return max(_FEATURE_WARMUP_MIN, min(limit, bars + extra))


def extend_panel_with_history(panel, data_dir, calendar, signals):
    """补一段评估窗口之前的历史, 仅供指标/因子预热。

    本机基准只冻结评估区间内的行情, 而 ma20 / ts_mean(amount,60) / 99 日窗口
    等指标需要区间前的历史; 不补则窗口前段整列为空, 信号在那一段无法判定。
    返回的帧包含日历外的日期, 调用方必须在评估前裁回 `calendar`。
    """
    import polars as pl

    from app.parquet import scan_enriched_parquet

    if panel.is_empty() or 'date' not in panel.columns or not calendar:
        return panel
    roots = {root for signal in signals for root in local_feature_roots(signal)}
    bars = local_feature_warmup(roots, extra=2)
    if bars <= 1:
        return panel
    from app.services.local_performance_baseline import available_days

    first = calendar[0]
    prior = [day for day in available_days(data_dir) if date.fromisoformat(day) < first][-bars:]
    if not prior:
        return panel
    root = data_dir / 'kline_daily_enriched'
    files = [root / f'date={day}' / 'part.parquet' for day in prior]
    files = [path for path in files if path.is_file()]
    if not files:
        return panel
    schema = scan_enriched_parquet(files[:1], hive_partitioning=False, parallel='none').collect_schema()
    fields = [name for name in ('symbol', 'date', 'open', 'high', 'low', 'close', 'volume', 'amount',
                                'raw_close', 'raw_high', 'raw_low', 'turnover_rate', 'quote_ts',
                                'consecutive_limit_ups', 'consecutive_limit_downs') if name in schema]
    history = (scan_enriched_parquet(files, hive_partitioning=False, parallel='none')
               .select(fields).collect(engine='streaming'))
    if history.is_empty():
        return panel
    history = history.filter(pl.col('symbol').is_in(panel['symbol'].unique().to_list()))
    history = history.with_columns(
        pl.col('open').alias('entry_open'), pl.col('close').alias('closing_value'),
        pl.all_horizontal([pl.col(c).is_finite() & (pl.col(c) > 0) for c in ('open', 'close')])
        .fill_null(False).alias('eligible'),
    )
    shared = [name for name in panel.columns if name in history.columns]
    return pl.concat([history.select(shared), panel], how='diagonal_relaxed').sort('symbol', 'date')


def attach_previous_signal(panel, expr, first_day: date):
    """把冻结窗口之前最后一根 K 线的信号真值挂到同一条股票上。

    评估器判断"触发"靠信号真值的上升沿，窗口第一根没有前值可比较。若不补，
    一个在窗口之前就已成立的持续信号会在窗口首日被误记成一次新触发。
    """
    import polars as pl

    prior = panel.filter(pl.col('date') < first_day)
    if prior.is_empty():
        return panel
    latest = (prior.sort('date').with_columns(expr.alias('signal'))
              .group_by('symbol', maintain_order=True)
              .agg(pl.col('signal').last().alias('signal_prev')))
    return panel.join(latest, on='symbol', how='left', maintain_order='left')


def local_signal_features(panel, signals, *, trading_dates=None):
    from app.factors.registry import factor_dependencies, get_factor
    from app.indicators.pipeline import INDICATOR_COLUMNS, compute_indicators
    from app.services.timeframe_data import MTF_ALIGNED_COLUMNS
    from app.strategy.scoring import materialize_scoring_columns
    from app.strategy.strict_signal_data import MARKET_FIELDS, MARKET_INDEX, attach_calendar

    if trading_dates is None:
        return panel
    roots = {root for signal in signals for root in local_feature_roots(signal)}
    columns = set(panel.columns)
    # 注册表已知、非 base 列 (base 列必须由基准自带) 且当前缺失 → 需要物化。
    factors = {name for name in roots - columns
               if (spec := get_factor(name)) is not None and spec.kind != 'base'}
    inputs = roots | factor_dependencies(factors)
    # 跨周期因子读取的是由日线重采样并只用已结束周期的 w_/m_ 列, 与回测同源补算;
    # 否则依赖缺口会让因子被判定为不可物化, 后续求信号值时缺列报错。
    if inputs & MTF_ALIGNED_COLUMNS:
        from app.services.timeframe_data import attach_higher_timeframe_features

        panel = attach_higher_timeframe_features(panel)
        if {'symbol', 'date'} <= set(panel.columns):
            panel = panel.sort(['symbol', 'date'])
    if MARKET_INDEX in inputs:
        panel = attach_calendar(panel, trading_dates)
    needed = (inputs & INDICATOR_COLUMNS) - set(panel.columns)
    if needed:
        panel = compute_indicators(panel, needed=needed, assume_sorted=True)
    available = set(panel.columns)
    # 严格市场事实由 prepare_context 在物化内部补齐 (缺失时补空列), 不阻止入列。
    ready = {name for name in factors if (factor_dependencies({name}) - MARKET_FIELDS) <= available}
    return materialize_scoring_columns(panel, ready) if ready else panel
