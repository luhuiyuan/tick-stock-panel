"""Evaluate only the locked family on a verified calendar and membership axis."""
from math import isfinite
from statistics import mean, stdev

from app.services import research_factor_exploration as factors
from app.services import research_qd_factor_stats as stats

MIN_SECTIONS = 12
MIN_COVERAGE = .50
MIN_STD = 1e-12


def freeze(plan, series, eligible, calendar_ref, membership_ref):
    axis = plan['observation_axis']
    split = axis.index(plan['training_end']) + 1 if plan['training_end'] else 0
    if split == 0 or split == len(axis):
        raise ValueError('独立确认须有训练和留出区间')
    return {**plan, 'rules_version': 'qd-0b88f90c-tsp-factor-confirmation-v1',
            'mode': 'independent_confirmation', 'historical_eligibility_verified': True,
            'axis_source': 'verified_trading_calendar',
            'research_series': series, 'holdout': {'start': axis[split], 'end': axis[-1]},
            'evidence': {'calendar': calendar_ref, 'historical_membership': membership_ref},
            'labels': [{**label, 'eligible_symbols': eligible[label['signal']]} for label in plan['labels']],
            'test_family': {'candidate_ids': [row['candidate_id'] for row in plan['candidates']],
                            'minimum_sections': MIN_SECTIONS, 'minimum_end_to_end_coverage': MIN_COVERAGE,
                            'sample_std_must_exceed': MIN_STD, 'test': 'two_sided_student_t_mean_zero',
                            'adjustment': 'benjamini_yekutieli', 'time_autocorrelation_adjusted': False}}


def evaluate(candidate, plan, rows):
    training = [label for label in plan['labels'] if label['segment'] == 'training']
    later = [label for label in plan['labels'] if label['segment'] == 'later']
    purged = [label for label in training if label['training_boundary_excluded']]
    training = [label for label in training if not label['training_boundary_excluded']]
    train = factors.evaluate(candidate, {**plan, 'labels': training}, rows)['training_diagnostic']
    train['boundary_excluded_observations'] = sum(len(label['eligible_symbols']) for label in purged)
    train['boundary_excluded_sections'] = len(purged)
    result = factors.evaluate(candidate, {**plan, 'labels': later}, rows)
    ics = [row['rank_ic'] for row in result['periods'] if factors._finite(row['rank_ic'])]
    eligible_sections = sum(label['exit'] is not None for label in later)
    return {**result, 'kind': 'factor_independent_confirmation', 'mode': plan['mode'],
            'independent_confirmation': True, 'training_diagnostic': train,
            'confirmation_test': test(ics, eligible_sections, result['coverage']['end_to_end_coverage'],
                                      plan['test_family']), 'out_of_window_sections': len(later) - eligible_sections}


def test(ics, eligible_sections, coverage, family):
    n = len(ics)
    average, deviation = (mean(ics) if n else None), (stdev(ics) if n >= 2 else None)
    reasons = []
    if coverage is None:
        reasons.append('COVERAGE_UNDETERMINED')
    elif coverage < family['minimum_end_to_end_coverage']:
        reasons.append('INSUFFICIENT_END_TO_END_COVERAGE')
    if n < family['minimum_sections']:
        reasons.append('INSUFFICIENT_RANK_IC_SECTIONS')
    if deviation is None or not isfinite(deviation) or deviation <= family['sample_std_must_exceed']:
        reasons.append('INSUFFICIENT_RANK_IC_VARIATION')
    p = None
    if not reasons:
        p = stats.student_p(average, deviation, n)
        if not isfinite(p) or not 0 <= p <= 1:
            reasons.append('INVALID_P_VALUE')
            p = None
    return {'testable': not reasons, 'reasons': reasons, 'valid_sections': n,
            'minimum_sections': family['minimum_sections'], 'missing_sections': eligible_sections - n,
            'mean_rank_ic': average, 'sample_std': deviation, 'p_value': p, 'q_value': None}


def adjust(items):
    tests = [item['confirmation_test'] for item in items]
    valid = [item for item in tests if item['testable']]
    for item, q in zip(valid, stats.benjamini_yekutieli([item['p_value'] for item in valid]), strict=True):
        item['q_value'] = q
    return {'planned_tests': len(tests), 'testable_tests': len(valid), 'time_autocorrelation_adjusted': False}
