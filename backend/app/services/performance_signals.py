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
        from app.backtest.signal_assessment import SignalAssessmentRules
        from app.backtest.signal_thresholds import ScanRules

        if (not self.provenance.strip() or not Path(self.facts).suffix == '.parquet'
                or len(self.sha256) != 64 or any(c not in '0123456789abcdef' for c in self.sha256)):
            raise ValueError('缺少可核验的冻结历史基准')
        calendar = [date.fromisoformat(day) for day in self.calendar]
        if not calendar or calendar != sorted(set(calendar)):
            raise ValueError('历史交易日历未冻结或无效')
        ranges = []
        for phase in (self.assessment, self.scan):
            train, segments, rules = _phase(phase)
            if (train not in calendar or not segments or train >= segments[0][0]
                    or any(a not in calendar or b not in calendar or a > b for a, b in segments)
                    or any(a[1] >= b[0] for a, b in pairwise(segments))
                    or SignalAssessmentRules(**rules).min_supporting_segments > len(segments)):
                raise ValueError('初检和扫参窗口必须在冻结日历内')
            ranges.append((train, segments[-1][1]))
        if ranges[0][1] >= ranges[1][0]:
            raise ValueError('扫参研究窗口必须独立于基础初检')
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
    return (date.fromisoformat(data['train_start']),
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
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT OR REPLACE INTO performance_signal_baseline VALUES (1,?)', (version,))
            obsolete = [(row[0],) for row in db.execute("SELECT object_id FROM performance_current WHERE kind='signal'")
                        if row[0] not in present]
            db.executemany("DELETE FROM performance_current WHERE kind='signal' AND object_id=?", obsolete)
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

    @staticmethod
    def _enqueue(db, kind, config):
        from uuid import uuid4

        from app.services.backtest_job_store import now

        return db.execute('''INSERT OR IGNORE INTO jobs (id,request_key,kind,state,config,created_at)
            VALUES (?,?,?,'queued',?,?)''', (uuid4().hex[:20], signal_key(kind, config['sequence']), kind,
                                          json.dumps(config, allow_nan=False, ensure_ascii=False), now())).rowcount

    def retry(self, job_id: str) -> dict:
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("""CREATE TABLE IF NOT EXISTS performance_signal_retries (
                job_id TEXT NOT NULL, attempt INTEGER NOT NULL, state TEXT NOT NULL,
                error TEXT, PRIMARY KEY(job_id,attempt))""")
            job = db.execute('SELECT kind,state,result_path,error FROM jobs WHERE id=?', (job_id,)).fetchone()
            if (not job or job[0] not in SIGNAL_JOB_KINDS or job[1] not in {'failed', 'cancelled', 'interrupted'}
                    or job[2]):
                raise ResearchConflictError('只有未发布结果的失败、取消或中断任务可以重跑')
            attempt = db.execute('SELECT COUNT(*)+1 FROM performance_signal_retries WHERE job_id=?', (job_id,)).fetchone()[0]
            if attempt >= MAX_ATTEMPTS:
                raise ResearchConflictError('已达到任务重跑上限')
            db.execute('INSERT INTO performance_signal_retries VALUES (?,?,?,?)', (job_id, attempt, job[1], job[3]))
            db.execute("""UPDATE jobs SET state='queued',progress='[]',started_at=NULL,finished_at=NULL,
                error=NULL,duration_ms=NULL WHERE id=?""", (job_id,))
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
                        JOIN performance_current c ON c.sequence=? AND c.kind='signal'
                        JOIN performance_versions v ON v.sequence=c.sequence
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
                    if metrics.get('outcome') != 'passed' or not identify_thresholds(config['signal']):
                        raise ResearchConflictError('只有初检达标且存在明确数值门槛的信号可以扫参')
                    self._enqueue(db, 'signal_scan', {**config, 'initial_direction': metrics['direction']})
                    existing = db.execute('SELECT id,state FROM jobs WHERE request_key=?', (key,)).fetchone()
                jobs.append({'version': str(sequence), 'job_id': existing[0], 'status': existing[1]})
            db.commit()
        return jobs


def run_signal_job(kind, config, data_dir, progress, cancel_event, *, detail_path=None):
    import polars as pl

    from app.backtest.signal_assessment import SignalAssessmentRules, assess_signal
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
    args = {'train_start': start, 'validation_segments': segments, 'rules': SignalAssessmentRules(**rules)}
    expr = None
    diagnostics = None
    if kind == 'signal_assessment':
        expr = custom_signals.build_expressions([signal], catalog=signal.get('atoms', {})).get(
            custom_signals.resolve_column(signal),
        )
        if expr is None:
            return {'status': 'insufficient_data', 'reason': '冻结基准缺少可复现的信号输入字段'}
    from app.services import local_signal_limits as local_limits
    from app.services.xdxr_ref import REL_PATH

    roots = set(expr.meta.root_names()) if expr is not None else set()
    use_limits = (locked.get('local') and locked.get('local_limit_policy') == local_limits.POLICY
                  and signal.get('id') in local_limits.SIGNALS and bool(roots & local_limits.LIMITS)
                  and roots <= (set(local_limits.BARS) | local_limits.LIMITS)
                  and all(not cond.get('leftDays') and not cond.get('rightDays')
                          for cond in signal.get('conditions', ()))
                  and not signal.get('expr') and not signal.get('data_contract'))
    rights_digest = locked.get('local_limit_rights_sha256') if use_limits else None
    if use_limits:
        if rights_digest:
            verify_dependencies(data_dir, {REL_PATH: rights_digest})
        progress({'stage': 'prepare_local_limit_prices'})
        panel, diagnostics = local_limits.prepare(
            data_dir / locked['facts'], data_dir / REL_PATH if rights_digest else None,
            expr, calendar, start, segments, cancel_event,
        )
        if cancel_event.is_set():
            return {'error': 'cancelled'}
        if panel is None:
            return {'status': 'insufficient_data', 'reason': '冻结日线缺少限价推算所需的行情字段'}
    else:
        panel = pl.read_parquet(data_dir / locked['facts']).sort('symbol', 'date')
        if cancel_event.is_set():
            return {'error': 'cancelled'}
        if locked.get('local'):
            panel = local_signal_features(panel, [signal], trading_dates=calendar)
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
        result = scan_thresholds(signal, panel, calendar, limits=ScanRules(**phase['limits']),
                                 initial_direction=config['initial_direction'], **args)
    elif diagnostics is not None:
        result = assess_signal(panel, calendar, **args)
        result['limit_inference'] = diagnostics
    else:
        if not roots <= set(panel.columns):
            return {'status': 'insufficient_data', 'reason': '冻结基准缺少可复现的信号输入字段'}
        result = assess_signal(panel.with_columns(expr.alias('signal')), calendar, **args)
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
    return {'outcome': result['status'], 'reason': reason, 'direction': result.get('direction'),
            'primary': result.get('validation', {}).get('3'), 'trigger_detail_rows': result.get('trigger_detail_rows'),
            'horizons': result.get('validation'),
            'can_scan': result['status'] == 'passed' and bool(identify_thresholds(config['signal']))}


# Only reviewed built-ins whose dependencies can be derived from locked local bars.
_LOCAL_BAR_FACTORS = frozenset({
    'amount_ratio_5d', 'distance_to_high_60d', 'a158_kmid', 'a158_min_60',
    'history_gap_support_count19', 'history_double_amount_support_count19',
    'history_peak_amount_support_count19',
})


def local_signal_features(panel, signals, *, trading_dates=None):
    from app.factors.registry import factor_dependencies
    from app.indicators.pipeline import INDICATOR_COLUMNS, compute_indicators
    from app.strategy.scoring import materialize_scoring_columns
    from app.strategy.strict_signal_data import MARKET_INDEX, attach_calendar

    roots = {root for signal in signals for expr in custom_signals.build_expressions(
        [signal], catalog=signal.get('atoms', {}),
    ).values() for root in expr.meta.root_names()}
    factors = (roots & _LOCAL_BAR_FACTORS) - set(panel.columns) if trading_dates is not None else set()
    inputs = roots | factor_dependencies(factors)
    if trading_dates is not None and MARKET_INDEX in inputs:
        panel = attach_calendar(panel, trading_dates)
    needed = (inputs & INDICATOR_COLUMNS) - set(panel.columns)
    if needed:
        panel = compute_indicators(panel, needed=needed, assume_sorted=True)
    available = set(panel.columns)
    ready = {name for name in factors if factor_dependencies({name}) <= available}
    return materialize_scoring_columns(panel, ready) if ready else panel
