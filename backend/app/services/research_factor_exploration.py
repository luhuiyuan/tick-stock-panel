# SPDX-FileCopyrightText: 2025-2026 Open Byte Inc. and QuantDinger contributors
# SPDX-License-Identifier: Apache-2.0
"""QD factor_research.run / _weight_turnover and factor_portfolio.combine_rank_panels
adapted from 0b88f90c to the bounded TSP exploratory snapshot contract.
"""
import re
from fractions import Fraction
from math import ceil, isfinite
from statistics import mean, median
from typing import Annotated, Literal

import numpy as np
import polars as pl
from pydantic import BaseModel, ConfigDict, Field

from app.backtest.evidence import json_digest
from app.factors import dsl
from app.services.backtest_job_store import BacktestJobError

MAX_CANDIDATES = 8
FactorID = Annotated[str, Field(pattern=r'^[a-zA-Z_][a-zA-Z_0-9]{0,63}$')]
Direction = Literal['positive', 'negative']
Weight = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Rate = Annotated[float, Field(ge=0, le=.05, allow_inf_nan=False)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Draft(_Strict):
    formula: str = Field(min_length=1, max_length=4096)
    parameters: dict[FactorID, Annotated[float, Field(allow_inf_nan=False, ge=-1e9, le=1e9)]] = Field(
        default_factory=dict, max_length=16,
    )


class Exploration(_Strict):
    drafts: dict[FactorID, Draft] = Field(default_factory=dict, max_length=MAX_CANDIDATES)
    directions: dict[FactorID, Direction] = Field(min_length=1, max_length=MAX_CANDIDATES)
    combinations: list[dict[FactorID, Weight]] = Field(default_factory=list, max_length=MAX_CANDIDATES)
    holding_period: int = Field(default=5, ge=1, le=60)
    groups: int = Field(default=5, ge=2, le=10)
    train_ratio: float = Field(default=.6, ge=.2, le=.8, allow_inf_nan=False)
    commission_pct: Rate = .0002
    slippage_bps: float = Field(default=5, ge=0, le=500, allow_inf_nan=False)
    stamp_tax_pct: Rate | None = None
    stamp_tax_symbols: list[str] | None = Field(default=None, max_length=10)


def prepare(settings, factor_ids, symbols, axis):
    roots = set(factor_ids) | settings.drafts.keys()
    if len(factor_ids) != len(set(factor_ids)) or set(factor_ids) & settings.drafts.keys() or roots != settings.directions.keys():
        raise ValueError('每个显式因子须指定唯一方向，草稿不得覆盖已有因子')
    if any(not name.startswith('draft_') for name in settings.drafts):
        raise ValueError('研究草稿须使用 draft_ 前缀')
    taxable = settings.stamp_tax_symbols
    if taxable is not None and (settings.stamp_tax_pct is None or set(taxable) - set(symbols) or len(set(taxable)) != len(taxable)):
        raise ValueError('印花税适用标的须是已选标的，并显式设置税率')
    candidates = [{'kind': 'single', 'factor_id': name, 'direction': settings.directions[name]} for name in sorted(roots)]
    seen = set()
    for mapping in settings.combinations:
        if len(mapping) < 2 or mapping.keys() - roots:
            raise ValueError('固定组合至少包含两个已显式提交的成分')
        exact = {name: Fraction(str(weight)) for name, weight in sorted(mapping.items())}
        total = sum(exact.values())
        shares = tuple((name, weight / total) for name, weight in exact.items())
        if shares in seen:
            continue
        seen.add(shares)
        members = [{'factor_id': name, 'direction': settings.directions[name], 'weight': float(weight),
                    'weight_fraction': str(weight)} for name, weight in shares]
        if any(item['weight'] <= 0 for item in members):
            raise ValueError('归一后的权重不可表达')
        candidates.append({'kind': 'combination', 'members': members})
    if len(candidates) > MAX_CANDIDATES or not axis:
        raise ValueError('探索候选或冻结观测轴超出允许范围')
    split = int(len(axis) * Fraction(str(settings.train_ratio)))
    holding = settings.holding_period
    labels = [{'signal': axis[i], 'entry': axis[i+1] if i+1 < len(axis) else None,
               'exit': axis[i+holding+1] if i+holding+1 < len(axis) else None,
               'segment': 'training' if i < split else 'later',
               'training_boundary_excluded': i < split <= i+holding+1} for i in range(0, len(axis), holding)]
    return {'rules_version': 'qd-0b88f90c-tsp-factor-exploration-v1', 'mode': 'exploration',
            'historical_eligibility_verified': False, 'observation_axis': axis, 'symbols': sorted(symbols),
            'axis_source': 'available_snapshot_observations_not_trading_calendar',
            'candidates': [{**row, 'candidate_id': json_digest(row)} for row in candidates],
            'duplicate_combinations': len(settings.combinations) - len(seen), 'labels': labels,
            'training_end': axis[split-1] if split else None, 'holding_period': holding, 'groups': settings.groups,
            'costs': {'commission_pct': settings.commission_pct, 'slippage_bps': settings.slippage_bps,
                      'stamp_tax_pct': settings.stamp_tax_pct, 'stamp_tax_symbols': sorted(symbols if taxable is None else taxable)
                      if settings.stamp_tax_pct is not None else [], 'tax_basis': 'eligible_sell_weight_reduction'},
            'draft_ids': sorted(settings.drafts)}


def compile_drafts(drafts, allowed_base):
    """Compile with bound numeric parameters, without registering draft names."""
    compiled = {}
    roots = set()
    for name, draft in drafts.items():
        # DSL binds named constants in the AST (never interpolate source).
        # Require a namespace reserved to bindings, not an implicit data override.
        if any(not key.startswith('p_') or not re.search(rf'\b{re.escape(key)}\b', draft['formula'])
               for key in draft['parameters']):
            raise BacktestJobError('RESEARCH_DSL_INVALID', '草稿数值参数须使用 p_ 前缀并在公式内引用')
        result = dsl.compile_formula(draft['formula'], parameters=draft['parameters'])
        if not result.ok:
            raise BacktestJobError('RESEARCH_DSL_INVALID', f'草稿 DSL 校验失败 [{result.errors[0].code}]')
        if result.group_keys or result.dependencies - allowed_base or result.warmup_bars > 366:
            raise BacktestJobError('RESEARCH_DEPENDENCIES_UNVERIFIED', '草稿依赖或预热超出冻结日线能力')
        compiled[name] = result
        roots.update(result.referenced_factors | result.dependencies)
    return compiled, roots


def open_values(frame, compiled):
    columns = {}
    for name, formula in compiled.items():
        result = formula.frame_transform(frame)
        if result is None:
            raise BacktestJobError('RESEARCH_EXECUTION_FAILED', '草稿依赖列未物化')
        columns[name] = result[dsl.FACTOR_COLUMN].alias(name)
    return frame.with_columns(list(columns.values()))


def _finite(value):
    return value is not None and isfinite(value)


def _ranks(values):
    return dict(zip(values, pl.Series(list(values.values()), dtype=pl.Float64).rank(method='average').to_list(), strict=True))


def _ic(values, returns):
    if len(values) < 3:
        return None
    x = list(_ranks(values).values())
    y = list(_ranks({sym: returns[sym] for sym in values}).values())
    return float(np.corrcoef(x, y)[0, 1]) if min(x) != max(x) and min(y) != max(y) else None


def _values(candidate, rows):
    def directed(member):
        name = member['factor_id']
        sign = -1 if member['direction'] == 'negative' else 1
        return {sym: sign * vals[name] for sym, vals in rows.items() if _finite(vals.get(name))}

    if candidate['kind'] == 'single':
        return directed(candidate)
    panels = [(_ranks(directed(member)), member['weight']) for member in candidate['members']]
    common = set.intersection(*(set(ranks) for ranks, _ in panels))
    return {sym: sum(rank[sym] / len(rank) * weight for rank, weight in panels) for sym in sorted(common)}


def group_period(previous, current, gross, costs):
    symbols = previous.keys() | current.keys()
    turnover = .5 * sum(abs(current.get(s, 0) - previous.get(s, 0)) for s in symbols) if previous else 1.
    qd_cost = turnover * (2 if previous else 1) * (costs['commission_pct'] + costs['slippage_bps'] / 10000)
    taxable_sell = sum(max(0., previous.get(s, 0) - current.get(s, 0)) for s in costs['stamp_tax_symbols'])
    row = {'weights': current, 'turnover': turnover, 'gross_return': gross, 'qd_cost': qd_cost,
           'qd_net_return': gross - qd_cost}
    if costs['stamp_tax_pct'] is not None:
        tax = taxable_sell * costs['stamp_tax_pct']
        row.update(taxable_sell_turnover=taxable_sell, stamp_tax=tax, a_share_net_return=gross - qd_cost - tax)
    return row


def _coverage(expected, prices, both):
    return {'expected': expected, 'valid_price_labels': prices, 'valid_factor_and_label': both,
            'price_coverage': prices / expected if expected else None,
            'conditional_factor_coverage': both / prices if prices else None,
            'end_to_end_coverage': both / expected if expected else None}


def prepare_rows(frame):
    out = {}
    for row in frame.iter_rows(named=True):
        out.setdefault(str(row['date']), {})[row['symbol']] = row
    return out


def evaluate(candidate, plan, rows):
    periods, train_ic, later_ic = [], [], []
    prices = both = expected = excluded = training_excluded = 0
    for label in plan['labels']:
        signal, entry, exit_ = (label[k] for k in ('signal', 'entry', 'exit'))
        symbols = label.get('eligible_symbols', plan['symbols'])
        signal_rows = rows.get(signal, {})
        if 'eligible_symbols' in label:
            signal_rows = {sym: signal_rows[sym] for sym in symbols if sym in signal_rows}
        factors = _values(candidate, signal_rows)
        targets, missing_price = {}, []
        if exit_ is None:
            excluded += len(symbols)
        else:
            expected += len(symbols)
            for sym in symbols:
                a = rows.get(entry, {}).get(sym, {}).get('open')
                b = rows.get(exit_, {}).get(sym, {}).get('open')
                if _finite(a) and _finite(b) and a > 0 and b > 0 and isfinite(b / a):
                    targets[sym] = b / a - 1
                else:
                    missing_price.append(sym)
        paired = {sym: factors[sym] for sym in targets if sym in factors}
        prices += len(targets)
        both += len(paired)
        ic = _ic(paired, targets)
        if label['segment'] == 'training':
            if label['training_boundary_excluded']:
                training_excluded += len(symbols)
            elif ic is not None:
                train_ic.append(ic)
        elif ic is not None:
            later_ic.append(ic)
        periods.append({**label, 'rank_ic': ic, 'factor_values': factors, 'forward_returns': targets,
                        'missing_price_symbols': missing_price,
                        'missing_factor_symbols': sorted(set(symbols) - factors.keys()), 'paired': paired})
    sizes = [len(p['paired']) for p in periods if len(p['paired']) >= 3]
    groups = min(plan['groups'], max(2, int(median(sizes)) // 2)) if sizes else None
    previous, navs = {}, {}
    for row in periods:
        paired = row.pop('paired')
        row['groups'] = []
        if groups is None or len(paired) < max(3, groups) or row['rank_ic'] is None:
            continue
        ranked = sorted(paired, key=lambda sym: (paired[sym], sym))
        members = {}
        for i, sym in enumerate(ranked):
            members.setdefault(max(1, ceil(i * groups / (len(ranked) - 1))), []).append(sym)
        portfolios = {'baseline': ranked, **{str(k): v for k, v in members.items()}}
        for group, syms in portfolios.items():
            weights = dict.fromkeys(syms, 1. / len(syms))
            gross = mean(row['forward_returns'][s] for s in syms)
            period = group_period(previous.get(group, {}), weights, gross, plan['costs'])
            previous[group] = weights
            nav = navs.setdefault(group, {})
            for key in ('gross_return', 'qd_net_return', 'a_share_net_return'):
                if key in period:
                    nav[key] = nav.get(key, 1.) * max(0., 1 + period[key])
                    period[key.replace('_return', '_nav')] = nav[key]
            row['groups'].append({'group': group, **period})
    ics = [row['rank_ic'] for row in periods if row['rank_ic'] is not None]
    training = mean(train_ic) if train_ic else None
    # Singles derive a diagnostic on the original sign; combinations diagnose
    # the already directed score, never flip constituents or portfolio output.
    if training is not None and candidate.get('direction') == 'negative':
        training *= -1
    return {'kind': 'factor_exploration', 'candidate': candidate, 'mode': 'exploration', 'independent_confirmation': False,
            'status': 'complete' if ics else 'insufficient', 'coverage': _coverage(expected, prices, both),
            'out_of_window_observations': excluded, 'effective_groups': groups, 'valid_rank_ic_sections': len(ics),
            'mean_rank_ic': mean(ics) if ics else None,
            'training_diagnostic': {'mean_rank_ic': training, 'valid_sections': len(train_ic),
                                    'boundary_excluded_observations': training_excluded,
                                    'suggested_direction': None if training is None else 'negative' if training < 0 else 'positive'},
            'later_descriptive': {'mean_rank_ic': mean(later_ic) if later_ic else None, 'valid_sections': len(later_ic)},
            'portfolio_nav': navs, 'periods': periods}
