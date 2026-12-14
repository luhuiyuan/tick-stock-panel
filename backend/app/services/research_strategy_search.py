"""Bounded orchestration for an isolated whole-period strategy task."""
from collections.abc import Callable

from app.services.research_qd_objectives import RULES_VERSION
from app.services.research_qd_search import ResearchSampler
from app.services.research_strategy_parameters import (
    validate_parameter_candidate,
    validate_parameter_request,
)

MAX_CANDIDATES = 8
MAX_PARAMETERS = 8
MAX_AXIS_SIZE = 1_000_000
SEARCH_KEYS = {'candidates', 'search_parameters', 'search_method', 'trials', 'seed', 'objective'}


def strategy_search_plan(request, domain):
    # 上游引擎不提供账户事件证据，balanced 需要该证据，故默认取整段收益。
    objective = request.get('objective', 'return')
    if objective not in ('balanced', 'return', 'drawdown'):
        raise ValueError('未知策略评价目标')
    validate_parameter_request(domain, request)
    if 'candidates' in request:
        if {'search_parameters', 'search_method', 'trials', 'seed'} & request.keys():
            raise ValueError('显式候选不能提交自动搜索设置')
        count = len(request['candidates'])
        if count > MAX_CANDIDATES:
            raise ValueError('候选数超过隔离评价上限')
        return {'method': 'explicit', 'trials': count, 'objective': objective, 'rules_version': RULES_VERSION}
    names = request.get('search_parameters', [])
    method, trials, seed = request.get('search_method'), request.get('trials'), request.get('seed', 42)
    if (not names or len(names) > MAX_PARAMETERS or method not in ('grid', 'random', 'tpe')
            or type(trials) is not int or not 1 <= trials <= MAX_CANDIDATES
            or type(seed) is not int or not 0 <= seed <= 2**32 - 1):
        raise ValueError('自动搜索须指定方法、参数和有限试验数，种子须为非负 32 位整数')
    sampler = ResearchSampler(domain, names, seed)
    if any(size > MAX_AXIS_SIZE for size in sampler.sizes):
        raise ValueError('自动搜索参数轴超过隔离上限')
    baseline = domain['parameters']
    contains_baseline = all(_is_baseline(axis, baseline[axis.name]["baseline"]) for axis in sampler.axes)
    maximum = min(trials, sampler.space - int(contains_baseline))
    if maximum <= 0:
        raise ValueError('自动搜索参数域没有不同于基线的候选')
    return {'method': method, 'trials': maximum, 'requested_trials': trials, 'seed': seed,
            'parameters': names, 'space_size': sampler.space, 'objective': objective, 'rules_version': RULES_VERSION}


def _is_baseline(axis, value):
    try:
        validate_parameter_candidate({'parameters': {axis.name: axis.row}}, {axis.name: value})
    except ValueError:
        return False
    return True


def auto_search(settings, domain, evaluate: Callable, prepare: Callable, checkpoint: Callable):
    """Preparation may reject a candidate; only accepted evaluations enter the guard."""
    cap = settings['trials']
    attempts = max(cap * 30, cap + 100)
    sampler = ResearchSampler(domain, settings['parameters'], settings['seed'])
    history, evaluated, seen, effective = [], [], set(), set()
    counts = {'attempted': 0, 'duplicate_or_baseline': 0, 'rejected': 0}
    method = settings['method']
    if method == 'grid':
        proposals = sampler.grid(cap, attempts)
    elif method == 'random':
        proposals = sampler.stratified(cap, attempts)
    else:
        def tpe_proposals():
            for attempt in range(attempts):
                yield (sampler.uniform() if attempt > 0 and attempt % 5 == 0 else sampler.tpe(history, seen))
            if sampler.space <= attempts:
                yield from sampler.grid(cap, attempts)
        proposals = tpe_proposals()
    for indexes in proposals:
        checkpoint()
        counts['attempted'] += 1
        if indexes in seen:
            counts['duplicate_or_baseline'] += 1
            continue
        seen.add(indexes)
        params = sampler.candidate(indexes)
        if all(domain['parameters'][name]['baseline'] == value for name, value in params.items()):
            counts['duplicate_or_baseline'] += 1
            continue
        try:
            validate_parameter_candidate(domain, params)
        except ValueError:
            counts['rejected'] += 1
            continue
        identity = tuple(params.items())
        if identity in effective:
            counts['duplicate_or_baseline'] += 1
            continue
        effective.add(identity)
        config = prepare(params)
        if config is None:
            counts['rejected'] += 1
            continue
        result = evaluate(config)
        evaluated.append(result)
        score = result.get('training_scoring', result['qd_scoring'])['score']
        if score is not None:
            history.append((indexes, score))
        if len(evaluated) >= cap:
            break
    return evaluated, counts


def attach_ranking(rows, settings, counts):
    baseline = rows[0]['qd_scoring']['score']
    valid = sorted((i for i, row in enumerate(rows[1:], 1) if row['qd_scoring']['score'] is not None),
                   key=lambda i: (-rows[i]['qd_scoring']['score'], i))
    ranks = {i: rank for rank, i in enumerate(valid, 1)}
    for i, row in enumerate(rows):
        scoring = row['qd_scoring']
        scoring['rank'] = ranks.get(i)
        scoring['delta_vs_baseline'] = (scoring['score'] - baseline
                                        if i and baseline is not None and scoring['score'] is not None else None)
        scoring['delta_unit'] = scoring['units']['score']
    rows[0]['search_summary'] = {
        **settings, **counts, 'evaluated_candidates': len(rows) - 1, 'ranked_candidates': len(valid),
        'stop_reason': 'candidate_limit' if len(rows) - 1 == settings['trials'] else 'search_space_or_attempt_limit',
    }
