"""Trusted, read-only evidence seam for isolated factor confirmation.

Providers must attest complete coverage, not synthesize it from bars or current
membership. Resolve must return the same source revision and contents at
preflight, submit and claim, or the frozen plan cannot execute.
"""
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from app.backtest.evidence import json_digest
from app.services.backtest_job_store import BacktestJobError


@dataclass(frozen=True)
class CalendarEvidence:
    source: str
    revision: str
    coverage_start: date
    coverage_end: date
    sessions: tuple[date, ...]


@dataclass(frozen=True)
class MembershipEvidence:
    source: str
    revision: str
    # Complete eligible sets for each requested signal date, including explicit
    # empty sets. A provider must not intersect with the client's snapshot symbols.
    eligible: dict[date, tuple[str, ...]]


class FactorEvidenceSource(Protocol):
    def calendar(self, start: date, end: date) -> CalendarEvidence | None: ...

    def membership(self, series: str, signal_dates: tuple[date, ...]) -> MembershipEvidence | None: ...


def calendar(source, start, end):
    try:
        data = source.calendar(start, end) if source is not None else None
        if (not isinstance(data, CalendarEvidence) or not data.source or not data.revision
                or not data.coverage_start <= start <= end <= data.coverage_end
                or data.sessions != tuple(sorted(set(data.sessions)))
                or any(not data.coverage_start <= d <= data.coverage_end for d in data.sessions)):
            raise ValueError
        axis = [d.isoformat() for d in data.sessions if start <= d <= end]
        if not axis:
            raise ValueError
        return axis, reference(data, [data.coverage_start.isoformat(), data.coverage_end.isoformat(), axis])
    except (OSError, TypeError, ValueError) as exc:
        raise BacktestJobError('RESEARCH_CALENDAR_UNVERIFIED', '独立确认缺少可核查的交易日历',
                               missing=('calendar',)) from exc


def membership(source, series, signals, symbols):
    try:
        dates = tuple(map(date.fromisoformat, signals))
        data = source.membership(series, dates) if source is not None and series else None
        if (not isinstance(data, MembershipEvidence) or not data.source or not data.revision
                or set(data.eligible) != set(dates)):
            raise ValueError
        eligible = {}
        for key, day in zip(signals, dates, strict=True):
            members = data.eligible[day]
            if not isinstance(members, tuple) or len(set(members)) != len(members) or set(members) - set(symbols):
                raise ValueError
            eligible[key] = sorted(members)
        return eligible, reference(data, [series, eligible])
    except (OSError, TypeError, ValueError) as exc:
        raise BacktestJobError('RESEARCH_MEMBERSHIP_UNVERIFIED', '独立确认缺少可核查的历史股票池资格或快照未覆盖历史成员',
                               missing=('historical_membership',)) from exc


def reference(data, contents):
    ref = {'source': data.source, 'revision': data.revision}
    return {**ref, 'content_version': json_digest([ref, contents])}
