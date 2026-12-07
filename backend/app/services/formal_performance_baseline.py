"""Load an operator-published point-in-time signal baseline; never infer one."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import polars as pl

from app.services.performance_queue import verify_dependencies
from app.services.performance_signals import FrozenSignalBaseline

MANIFEST = Path('backtest_jobs/research_baselines/formal-v1.json')
FORMAT = 'tsp.performance.point-in-time.v1'
_FIELDS = {'format', 'facts', 'sha256', 'sources', 'calendar', 'universe_counts', 'assessment', 'scan'}
_SOURCES = {'universe', 'listing', 'risk_warning', 'suspension', 'delisting', 'valuation', 'prices_factors', 'calendar'}
_SCHEMA = {
    'symbol': pl.String, 'date': pl.Date, 'listed_sessions': pl.Int32,
    'is_st': pl.Boolean, 'suspended': pl.Boolean, 'delisted': pl.Boolean, 'eligible': pl.Boolean,
    'entry_open': pl.Float64, 'closing_value': pl.Float64, 'value_source': pl.String,
}


def _check_facts(path: Path, counts: dict[date, int]) -> None:
    facts = pl.scan_parquet(path, hive_partitioning=False, parallel='none', glob=False)
    schema = facts.collect_schema()
    if any(schema.get(k) != v for k, v in _SCHEMA.items()):
        raise ValueError('正式基准缺少必需历史字段或字段类型不匹配')
    day, symbol = pl.col('date'), pl.col('symbol')
    age, st, halted, delisted = (pl.col(k) for k in ('listed_sessions', 'is_st', 'suspended', 'delisted'))
    eligible, entry, close, source = (pl.col(k) for k in ('eligible', 'entry_open', 'closing_value', 'value_source'))
    valid_facts = (
        (symbol.str.len_chars() > 0) & (age >= 0)
        & (eligible == ((age >= 20) & ~st & ~halted & ~delisted))
        & (entry.is_null() | (entry.is_finite() & (entry > 0) & ~halted & ~delisted))
        & (
            ((source == 'unavailable') & close.is_null())
            | (close.is_finite() & (
                ((source == 'market_close') & ~halted & ~delisted & (close > 0))
                | ((source == 'last_observed_close') & halted & ~delisted & (close > 0))
                | ((source == 'verified_exit_value') & delisted & (close >= 0))
            )).fill_null(False)
        )
    ).fill_null(False)
    # Nullable statuses must stay unknown even if another flag would exclude the row.
    complete = pl.all_horizontal([pl.col(k).is_not_null() for k in
                                 ('listed_sessions', 'is_st', 'suspended', 'delisted', 'eligible', 'value_source')])
    rows = facts.group_by(day).agg(pl.len().alias('rows'), symbol.n_unique().alias('symbols'),
                                   (valid_facts & complete).all().alias('valid')).collect(engine='streaming')
    if any(not valid or row_count != distinct for _, row_count, distinct, valid in rows.iter_rows()):
        raise ValueError('正式基准存在重复证券、未知资格或与停牌/退出事实冲突的价格')
    if dict(rows.select('date', 'rows').iter_rows()) != counts:
        raise ValueError('正式基准实际逐日覆盖与发布方股票池清单不一致')


def load_formal_baseline(data_dir: Path) -> FrozenSignalBaseline | None:
    """Read-only. The publisher, not this reader, proves the source and coverage counts."""
    root = data_dir.resolve()
    path = root / MANIFEST
    try:
        if not path.resolve().is_relative_to(root):
            raise ValueError('正式基准清单必须位于数据目录内')
        try:
            raw = json.loads(path.read_bytes())
        except FileNotFoundError:
            return None
        if not isinstance(raw, dict) or set(raw) != _FIELDS or raw['format'] != FORMAT:
            raise ValueError('正式基准清单格式无效')
        sources, days, counts = raw['sources'], raw['calendar'], raw['universe_counts']
        if not isinstance(sources, dict) or set(sources) != _SOURCES or not all(
            isinstance(value, str) and value.strip() for value in sources.values()
        ):
            raise ValueError('正式基准缺少可追溯的历史数据来源')
        if (not isinstance(days, list) or not isinstance(counts, dict) or set(days) != set(counts)
                or any(type(value) is not int or value <= 0 for value in counts.values())):
            raise ValueError('正式基准缺少冻结日历或逐日股票池覆盖')
        relative = Path(raw['facts'])
        if relative.is_absolute() or not (root / relative).resolve().is_relative_to((root / MANIFEST.parent).resolve()):
            raise ValueError('正式历史事实必须位于基准目录内')
        counts = {date.fromisoformat(day): count for day, count in counts.items()}
        provenance = json.dumps({'sources': sources, 'universe_counts': raw['universe_counts']},
                                ensure_ascii=False, sort_keys=True)
        baseline = FrozenSignalBaseline(relative.as_posix(), raw['sha256'], provenance, tuple(days),
                                        raw['assessment'], raw['scan'])
        _, locked = baseline.snapshot()
        verify_dependencies(root, locked['dependencies'])
        _check_facts(root / relative, counts)
        verify_dependencies(root, locked['dependencies'])
        return baseline
    except (OSError, ValueError, TypeError, KeyError, OverflowError, pl.exceptions.PolarsError) as exc:
        raise ValueError('正式历史基准校验失败') from exc


class FormalBaselineRelease:
    """Queue-owner cache: hash and scan facts only on a new manifest publication."""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self._seen = None
        self.baseline: FrozenSignalBaseline | None = None
        self.rejected = False

    def _identity(self) -> tuple | None:
        try:
            stat = (self.data_dir / MANIFEST).stat()
        except FileNotFoundError:
            return None
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def refresh(self) -> FrozenSignalBaseline | None:
        from app.services.heavy_job_limiter import shared_heavy_job_limiter

        try:
            identity = self._identity()
        except OSError:
            self._seen, self.baseline, self.rejected = None, None, True
            return None
        if identity is None:
            self._seen, self.baseline, self.rejected = None, None, False
            return None
        if identity == self._seen:
            return self.baseline
        self.baseline = None
        with shared_heavy_job_limiter.slot("normal", timeout=1):
            try:
                candidate = load_formal_baseline(self.data_dir)
            except ValueError:
                self._seen, self.rejected = identity, True
                return None
            # A publisher may replace the manifest while its facts are being checked.
            try:
                unchanged = self._identity() == identity
            except OSError:
                unchanged = False
            if unchanged:
                self._seen, self.baseline, self.rejected = identity, candidate, False
        return self.baseline
