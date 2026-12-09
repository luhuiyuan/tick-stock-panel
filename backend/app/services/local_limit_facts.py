"""本机研究基准的推算限价 / 派生封板事实（按基准内容寻址缓存）。

口径与 ``local_signal_limits.infer_limits`` 完全一致，只多做三件事：

1. 把逐日推算限价按基准内容寻址落盘 — 同一基准下所有信号任务共用一次计算，
   而不是每个任务各自重算 8 桶全历史；
2. 由推算限价派生严格封板事实（``strict_close_limit`` / ``strict_broken_limit``
   / ``strict_limit_streak``），让引用严格事实的原子信号、``uf_*`` 因子和带
   严格契约的复合模板都能在本机基准上复现；
3. 由全基准横截面派生市场宽度事实（涨停/炸板家数、封板率）。

这些都是**本机研究近似**，不是权威逐日快照：限价由前收与板块涨跌幅推算，
市场冷热/强弱沿用本机 regime 历史的 ``state`` / ``phase``。正式初检仍必须
走带来源证据（``source_complete`` / ``available_date``）的严格数据通道。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import polars as pl

from app.services.local_signal_limits import (
    BARS,
    COVERED,
    FACTS,
    LIMITS,
    POLICY,
    infer_limits,
)
from app.services.xdxr_ref import NEED, REL_PATH

# 事实结构版本：列语义变化时递增，令旧缓存自动失效。
FACTS_VERSION = 3
# 评估窗口之前额外读取的行情天数：20 根前收（限价）+ 连板链锚点。
WARMUP_DAYS = 25
# 分桶按 symbol 哈希，单桶内存可控；与 local_signal_limits.prepare 同思路。
_BUCKETS = 8
# 单日事实覆盖率低于该值时市场宽度记未知（不把缺失当成"没有涨停"）。
_MIN_MARKET_COVERAGE = 0.9
_MARKET_COLUMNS = (
    'strict_market_limits',
    'strict_market_broken',
    'strict_market_seal',
    'strict_market_weak',
    'strict_market_cold',
)
_EVENT_COLUMNS = ('strict_close_limit', 'strict_broken_limit', 'strict_limit_streak')
_FACT_COLUMNS = ('symbol', 'date', 'limit_up_price', 'limit_down_price',
                 *_EVENT_COLUMNS, '_limit_reason', '_default_non_st')


def _digest(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:32]


def cache_key(baseline_sha256: str, rights_sha256: str | None) -> str:
    """基准 + 权息表 + 口袋口径共同决定事实内容。"""
    return _digest({'version': FACTS_VERSION, 'policy': POLICY,
                    'baseline': baseline_sha256, 'rights': rights_sha256 or ''})


def _paths(data_dir: Path, key: str) -> tuple[Path, Path, Path]:
    root = Path(data_dir) / 'backtest_jobs' / 'research_baselines'
    return (root / f'limitfacts-{key}.parquet',
            root / f'limitfacts-{key}.market.parquet',
            root / f'limitfacts-{key}.dates.parquet')


def _read_columns(path: Path) -> set[str]:
    return set(pl.read_parquet_schema(path))


def _load_frame(data_dir: Path, baseline_rel: str, calendar: list[date], prior: list[str]) -> pl.DataFrame:
    """基准窗口 + 窗口前预热行情；列裁剪到限价推断所需的最小集合。"""
    base = pl.read_parquet(Path(data_dir) / baseline_rel)
    fields = [name for name in dict.fromkeys((*BARS, *FACTS)) if name in base.columns]
    base = base.select(fields)
    symbols = base['symbol'].unique()
    if prior:
        root = Path(data_dir) / 'kline_daily_enriched'
        files = [root / f'date={day}' / 'part.parquet' for day in prior]
        files = [path for path in files if path.is_file()]
        if files:
            history = pl.read_parquet(files)
            keep = [name for name in fields if name in history.columns]
            history = history.select(keep).filter(pl.col('symbol').is_in(symbols.to_list()))
            extra = []
            if 'entry_open' not in history.columns and 'open' in history.columns:
                extra.append(pl.col('open').alias('entry_open'))
            if 'closing_value' not in history.columns and 'close' in history.columns:
                extra.append(pl.col('close').alias('closing_value'))
            if 'eligible' not in history.columns and {'open', 'close'} <= set(history.columns):
                extra.append(pl.all_horizontal([pl.col(c).is_finite() & (pl.col(c) > 0)
                                                for c in ('open', 'close')])
                             .fill_null(False).alias('eligible'))
            if extra:
                history = history.with_columns(extra)
            for name in fields:
                if name not in history.columns:
                    history = history.with_columns(pl.lit(None, dtype=base.schema[name]).alias(name))
            base = pl.concat([history.select(fields), base.select(fields)], how='diagonal_relaxed')
    return base.sort('symbol', 'date')


def _rights_frame(data_dir: Path, rights_sha256: str | None, lo: date, hi: date) -> pl.DataFrame | None:
    if not rights_sha256:
        return None
    path = Path(data_dir) / REL_PATH
    if not path.is_file() or not set(NEED) <= _read_columns(path):
        return None
    return (pl.scan_parquet(path).select(NEED)
            .filter(pl.col('trade_date').is_between(lo, hi)).collect(engine='streaming'))


def _attach_strict(panel: pl.DataFrame, index: pl.DataFrame) -> pl.DataFrame:
    """由推算限价派生严格封板事实；证据链断裂处一律未知，不补零。"""
    known = pl.col('_limit_reason').is_in(COVERED)
    up = pl.col('limit_up_price')
    sealed = pl.when(known).then((pl.col('raw_close') >= up).cast(pl.Float64)).otherwise(None)
    broken = pl.when(known).then(
        ((pl.col('raw_high') >= up) & (pl.col('raw_close') < up)).cast(pl.Float64)
    ).otherwise(None)
    panel = panel.with_columns([
        sealed.alias('strict_close_limit'), broken.alias('strict_broken_limit'),
    ]).join(index, on='date', how='left', maintain_order='left')
    idx, seal = pl.col('_day_index'), pl.col('strict_close_limit')
    # 缺事实证明、日期跳空与重复行都切断证据链；只有已知非板日能锚定连续板数。
    broken_chain = (seal.is_null() | idx.is_null() | (idx.diff().over('symbol') != 1)).fill_null(True)
    panel = panel.with_columns(broken_chain.cast(pl.Int64).alias('_epoch'))
    panel = panel.with_columns(pl.col('_epoch').cum_sum().over('symbol'))
    panel = panel.with_columns(
        pl.when(seal == 0).then(idx).otherwise(None).forward_fill()
        .over(['symbol', '_epoch']).alias('_anchor')
    )
    panel = panel.with_columns(
        pl.when(seal == 0).then(0.0)
        .when((seal == 1) & idx.is_not_null()).then(idx - pl.col('_anchor'))
        .otherwise(None).cast(pl.Float64).alias('strict_limit_streak')
    )
    return panel.drop('_day_index', '_epoch', '_anchor')


def _regime(data_dir: Path, lo: date, hi: date) -> pl.DataFrame | None:
    from app.services.regime_builder import load_regime_history

    history = load_regime_history(Path(data_dir))
    if history.is_empty() or not {'date', 'state', 'phase'} <= set(history.columns):
        return None
    return (history.select('date', 'state', 'phase')
            .filter(pl.col('date').cast(pl.Date, strict=False).is_between(lo, hi))
            .unique('date', keep='first'))


def _market_facts(window: pl.DataFrame, data_dir: Path, lo: date, hi: date) -> pl.DataFrame:
    """全基准横截面 → 市场宽度；覆盖率不足的日子记未知。"""
    count = window.group_by('date').agg(
        (pl.col('strict_close_limit') == 1).sum().alias('_limits'),
        (pl.col('strict_broken_limit') == 1).sum().alias('_broken'),
        pl.col('strict_close_limit').is_not_null().sum().alias('_known'),
        pl.len().alias('_rows'),
    ).sort('date')
    enough = pl.col('_known') / pl.col('_rows') >= _MIN_MARKET_COVERAGE
    pool = pl.col('_limits') + pl.col('_broken')
    out = count.with_columns([
        pl.when(enough).then(pl.col('_limits')).otherwise(None).cast(pl.Float64).alias('strict_market_limits'),
        pl.when(enough).then(pl.col('_broken')).otherwise(None).cast(pl.Float64).alias('strict_market_broken'),
        pl.when(enough & (pool > 0)).then(pl.col('_limits') / pool).otherwise(None)
        .cast(pl.Float64).alias('strict_market_seal'),
    ])
    regime = _regime(data_dir, lo, hi)
    if regime is None:
        return out.with_columns([
            pl.lit(None, dtype=pl.Float64).alias('strict_market_weak'),
            pl.lit(None, dtype=pl.Float64).alias('strict_market_cold'),
        ]).select('date', *_MARKET_COLUMNS)
    out = out.join(regime, on='date', how='left', maintain_order='left')
    # 状态/相位已知即给出 0/1：null 只表示"该日无本机 regime 记录"（未知）。
    # 若把"不弱势"写成 null，信号列会与未知混同，边缘判定会把一次弱势永久顺延。
    return out.with_columns([
        pl.when(pl.col('state').is_not_null())
        .then(pl.col('state').is_in(['weak', 'lean_weak']).cast(pl.Float64)).otherwise(None)
        .alias('strict_market_weak'),
        pl.when(pl.col('phase').is_not_null())
        .then(pl.col('phase').is_in(['ice', 'ebb']).cast(pl.Float64)).otherwise(None)
        .alias('strict_market_cold'),
    ]).select('date', *_MARKET_COLUMNS)


def build(data_dir: Path, baseline_rel: str, baseline_sha256: str, calendar: list[date],
          rights_sha256: str | None, *, progress=None, cancel_event=None) -> str:
    """计算并落盘事实集；返回缓存 key。幂等，已存在则直接复用。"""
    key = cache_key(baseline_sha256, rights_sha256)
    facts_path, market_path, dates_path = _paths(data_dir, key)
    if facts_path.is_file() and market_path.is_file() and dates_path.is_file():
        return key
    if not calendar:
        raise ValueError('基准日历为空，无法推算限价事实')
    prior: list[str] = []
    try:
        from app.services.local_performance_baseline import available_days

        prior = [day for day in available_days(Path(data_dir))
                 if date.fromisoformat(day) < calendar[0]][-WARMUP_DAYS:]
    except Exception:  # 预热只是改善窗口前段覆盖，缺分区不应让任务失败
        prior = []
    if progress:
        progress({'stage': 'prepare_local_limit_prices'})
    frame = _load_frame(data_dir, baseline_rel, calendar, prior)
    if frame.is_empty():
        raise ValueError('基准为空，无法推算限价')
    lo, hi = frame['date'].min(), frame['date'].max()
    rights = _rights_frame(data_dir, rights_sha256, lo, hi)
    dates = frame['date'].unique().sort()
    index = pl.DataFrame({'date': dates, '_day_index': list(range(dates.len()))},
                         schema={'date': pl.Date, '_day_index': pl.Int64})
    parts = []
    for bucket in range(_BUCKETS):
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError('cancelled')
        take = pl.col('symbol').hash(seed=42) % _BUCKETS == bucket
        rows = frame.filter(take)
        if rows.is_empty():
            continue
        events = rights.filter(take) if rights is not None else None
        panel = _attach_strict(infer_limits(rows, events), index)
        parts.append(panel.select(_FACT_COLUMNS))
    del frame
    facts = pl.concat(parts, rechunk=False).sort('symbol', 'date')
    del parts
    window = facts.filter(pl.col('date') >= calendar[0])
    dates_rows = window.group_by('date', '_limit_reason').agg(
        pl.len().alias('rows'),
        pl.col('_default_non_st').sum().alias('default_non_st'),
    ).sort('date')
    market = _market_facts(window, data_dir, calendar[0], calendar[-1])
    from app.services.fs_utils import atomic_write_parquet

    facts_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_parquet(facts, facts_path)
    atomic_write_parquet(market, market_path)
    atomic_write_parquet(dates_rows, dates_path)
    meta = {'key': key, 'policy': POLICY, 'version': FACTS_VERSION,
            'baseline': baseline_rel, 'baseline_sha256': baseline_sha256,
            'rights_sha256': rights_sha256 or '', 'warmup_days': prior,
            'window': [calendar[0].isoformat(), calendar[-1].isoformat()], 'rows': facts.height}
    facts_path.with_suffix('.json').write_text(json.dumps(meta, ensure_ascii=False))
    _prune(facts_path.parent, keep=key)
    return key


def _prune(root: Path, keep: str, *, days: int = 7) -> None:
    """清理过期事实文件; 每日重建基准会带来一份新缓存, 不清理会无限增长。"""
    import time

    cutoff = time.time() - days * 86400
    for path in root.glob('limitfacts-*'):
        if keep in path.name:
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
        except OSError:
            continue


@dataclass(frozen=True)
class LimitFacts:
    key: str
    facts: Path
    market: Path
    dates: Path

    def select(self, needed: set[str]) -> tuple[list[str], list[str]]:
        """按信号实际引用裁剪读取列，避免把整份事实塞进内存。"""
        columns = ['symbol', 'date']
        if needed & set(LIMITS):
            columns += ['limit_up_price', 'limit_down_price']
        if needed & set(_EVENT_COLUMNS):
            columns += list(_EVENT_COLUMNS)
        return columns

    def load(self, needed: set[str]) -> tuple[pl.DataFrame, pl.DataFrame]:
        columns = self.select(needed)
        facts = pl.read_parquet(self.facts, columns=columns)
        market = pl.read_parquet(self.market)
        return facts, market

    def diagnostics(self, calendar: list[date], start: date | None, segments: list[tuple[date, date]]) -> dict:
        """按初检/验证窗口汇总限价覆盖，供 UI 显示"多少行是推算的"。

        初检现在是整段统计（`start` 为空），只有扫描保留独立训练段；缺省不编造训练窗口。
        """
        counts = pl.read_parquet(self.dates)
        scopes = []
        if start is not None and segments:
            index = calendar.index(segments[0][0])
            if index > 0 and start < segments[0][0]:
                scopes.append(('train', start, calendar[index - 1]))
        for position, (a, b) in enumerate(segments, 1):
            name = 'assess' if len(segments) == 1 else f'assess_{position}'
            scopes.append((name, a, b))
        windows = {}
        for scope, a, b in scopes:
            rows = counts.filter(pl.col('date').is_between(a, b))
            total = int(rows['rows'].sum())
            default = int(rows['default_non_st'].sum())
            covered = int(rows.filter(pl.col('_limit_reason').is_in(COVERED))['rows'].sum())
            unknown = {row['_limit_reason']: int(row['rows'])
                       for row in rows.filter(~pl.col('_limit_reason').is_in(COVERED))
                       .group_by('_limit_reason').agg(pl.col('rows').sum()).to_dicts()}
            windows[scope] = {'rows': total, 'covered': covered,
                              'coverage': covered / total if total else None,
                              'default_non_st': default,
                              'default_non_st_share': default / covered if covered else None,
                              'unknown': unknown}
        return {'policy': POLICY, 'windows': windows}


def ensure(data_dir: Path, baseline_rel: str, baseline_sha256: str, calendar: list[date],
           rights_sha256: str | None, *, progress=None, cancel_event=None) -> LimitFacts:
    key = build(data_dir, baseline_rel, baseline_sha256, calendar, rights_sha256,
                progress=progress, cancel_event=cancel_event)
    facts, market, dates = _paths(data_dir, key)
    return LimitFacts(key=key, facts=facts, market=market, dates=dates)
