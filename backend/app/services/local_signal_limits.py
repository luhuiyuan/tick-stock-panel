"""Price-limit estimates for the four ordinary local research assessments only."""
from __future__ import annotations

import polars as pl

from app.price_limits import polars_limit_price, polars_price_limit_pct
from app.services.xdxr_ref import NEED, join_adj_events, xd_limit_price_expr, xd_ref_expr

POLICY = 'local-limit-default-non-st-v1'
SIGNALS = frozenset({'limit_up', 'limit_down', 'broken_limit_up', 'limit_down_recovery'})
LIMITS = frozenset({'limit_up_price', 'limit_down_price'})
BARS = ('symbol', 'date', 'raw_close', 'raw_high', 'raw_low', 'open', 'close', 'volume')
FACTS = ('symbol', 'date', 'eligible', 'entry_open', 'closing_value')
COVERED = ('ordinary', 'ex_rights')


def _positive(expr):
    return (expr.is_finite() & (expr > 0)).fill_null(False)


def infer_limits(frame: pl.DataFrame, rights: pl.DataFrame | None) -> pl.DataFrame:
    """Estimate, never infer historical ST membership from price bars or current names."""
    c = pl.col
    frame = frame.sort('symbol', 'date')
    if rights is not None:
        # Factor-only rows are not dated rights-event evidence. Ambiguous duplicate
        # events are kept as unknown, not silently treated as ordinary days.
        keys = rights.group_by('symbol', 'trade_date').len().rename({'trade_date': 'date', 'len': '_rights_count'})
        frame = frame.join(keys, on=['symbol', 'date'], how='left', maintain_order='left')
    else:
        frame = frame.with_columns(pl.lit(None, pl.UInt32).alias('_rights_count'))
    frame = join_adj_events(frame, rights)
    xd_ref, xd_valid = xd_ref_expr()
    rate = polars_price_limit_pct(c('symbol'), c('date'), pl.lit(False))
    st_rate = polars_price_limit_pct(c('symbol'), c('date'), pl.lit(True))
    good = (pl.all_horizontal(_positive(c(k)) for k in BARS[2:])
            & (c('raw_high') >= c('raw_close')) & (c('raw_low') <= c('raw_close')))
    def previous(expr):
        return pl.when(good).then(expr).forward_fill().shift().over('symbol')

    ratio = c('close') / c('raw_close')
    prev_ratio = previous(ratio)
    frame = frame.with_columns(
        good.alias('_good'), previous(c('raw_close')).alias('_previous'),
        prev_ratio.alias('_prev_ratio'), ((ratio - prev_ratio).abs() > 1e-6).alias('_ratio_change'),
        good.cast(pl.UInt32).cum_sum().shift().over('symbol').fill_null(0).alias('_age'),
        rate.alias('_rate'), (rate != st_rate).alias('_default_non_st'),
        xd_ref.alias('_xd_ref'),
        (xd_valid & (c('_rights_count') == 1)).fill_null(False).alias('_xd_valid'),
    )

    def limit(up):
        return (pl.when(c('_xd_valid')).then(xd_limit_price_expr(c('_xd_ref'), c('_rate'), up=up))
                .otherwise(polars_limit_price(c('_previous'), c('_rate'), up=up)))

    frame = frame.with_columns(limit(True).alias('_up'), limit(False).alias('_down'))
    reason = (
        pl.when(~c('_good')).then(pl.lit('bad_bar'))
        .when(c('_age') < 20).then(pl.lit('not_20_prior_bars'))
        .when(~_positive(c('_previous')) | ~_positive(c('_prev_ratio'))).then(pl.lit('missing_previous'))
        .when((c('_ratio_change').fill_null(False) | c('_rights_count').is_not_null()) & ~c('_xd_valid'))
        .then(pl.lit('missing_rights_reference'))
        .when((c('raw_high') > c('_up') + 0.005) | (c('raw_low') < c('_down') - 0.005))
        .then(pl.lit('outside_inferred_range'))
        .when(c('_xd_valid')).then(pl.lit('ex_rights')).otherwise(pl.lit('ordinary'))
    )
    frame = frame.with_columns(reason.alias('_limit_reason'))
    known = c('_limit_reason').is_in(COVERED)
    return frame.select(
        *(k for k in dict.fromkeys((*BARS, *FACTS)) if k in frame.columns), '_limit_reason', '_default_non_st',
        pl.when(known).then(c('_up') - 0.005).alias('limit_up_price'),
        pl.when(known).then(c('_down') + 0.005).alias('limit_down_price'),
    )


def prepare(facts_path, rights_path, expr, calendar, start, segments, cancel_event):
    """Project needed columns, computing whole symbol histories in bounded batches."""
    c = pl.col
    fields = list(dict.fromkeys((*BARS, *FACTS)))
    facts = pl.scan_parquet(facts_path)
    if not set(fields) <= set(facts.collect_schema()):
        return None, None
    lo, hi = calendar[0], segments[-1][1]
    facts = facts.select(fields).filter(c('date').is_between(lo, hi))
    rights = None
    if rights_path is not None:
        rights = pl.scan_parquet(rights_path)
        if set(NEED) <= set(rights.collect_schema()):
            rights = rights.select(NEED).filter(
                c('trade_date').is_between(lo, hi) & (c('dividend').is_not_null() | c('prev_close').is_not_null()),
            )
        else:
            rights = None
    # Each bucket contains full per-symbol history; do not split by date.
    train_end = calendar[calendar.index(segments[0][0]) - 1]
    groups = [('train', start, train_end), *[(f'validation_{i}', a, b) for i, (a, b) in enumerate(segments, 1)]]
    parts, diagnostics = [], []
    for bucket in range(8):
        if cancel_event.is_set():
            return None, None
        take = c('symbol').hash(seed=42) % 8 == bucket
        rows = facts.filter(take).collect(engine='streaming')
        if rows.is_empty():
            continue
        events = rights.filter(take).collect(engine='streaming') if rights is not None else None
        panel = infer_limits(rows, events)
        known = c('_limit_reason').is_in(COVERED)
        for scope, a, b in groups:
            diagnostics.extend(panel.filter(c('date').is_between(a, b)).group_by('_limit_reason').agg(
                pl.len().alias('rows'), (known & c('_default_non_st')).sum().alias('default_non_st'),
            ).with_columns(pl.lit(scope).alias('scope')).to_dicts())
        # Retain warm-up states before train start: the existing evaluator uses
        # the previous known signal, even if intervening rows were unknown.
        parts.append(panel.select(*FACTS, pl.when(known).then(expr).alias('signal')))
    if not parts:
        return None, None
    windows = {}
    for scope, _, _ in groups:
        reasons = {}
        total = covered = default = 0
        for row in diagnostics:
            if row['scope'] != scope:
                continue
            count, reason = row['rows'], row['_limit_reason']
            total += count
            default += row['default_non_st']
            if reason in COVERED:
                covered += count
            else:
                reasons[reason] = reasons.get(reason, 0) + count
        windows[scope] = {'rows': total, 'covered': covered, 'coverage': covered / total if total else None,
                          'default_non_st': default, 'default_non_st_share': default / covered if covered else None,
                          'unknown': reasons}
    return pl.concat(parts, rechunk=False), {'policy': POLICY, 'windows': windows}


def describe(inference):
    labels = {'bad_bar': '行情无效', 'not_20_prior_bars': '历史日线不足20根',
              'missing_previous': '缺昨收', 'missing_rights_reference': '疑似除权、缺可靠参考价',
              'outside_inferred_range': '行情越过推算限价'}
    def percent(value):
        return '—' if value is None else f'{value:.2%}'

    sections = []
    for scope, data in inference['windows'].items():
        name = '训练' if scope == 'train' else f'验证{scope.rsplit("_", 1)[-1]}'
        missing = '、'.join(f'{labels[key]} {count:,}' for key, count in sorted(data['unknown'].items())) or '无'
        sections.append(f'{name}限价覆盖 {percent(data["coverage"])}，已覆盖中默认非ST '
                        f'{percent(data["default_non_st_share"])}；未覆盖：{missing}')
    return '本机研究，使用推算限价，非正式初检。' + '。'.join(sections) + '。'
