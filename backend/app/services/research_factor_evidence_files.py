"""Operator-pinned inputs for strict factor confirmation; never read from quotes."""
import hashlib
import hmac
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints
from tivelo_contracts.errors import TiveloError
from tivelo_market_cn.calendar import CNCalendar
from tivelo_market_cn.presets import compile_calendar, load_calendar_preset

from app.services.research_factor_evidence import CalendarEvidence, MembershipEvidence

_MAX_BYTES = 16 * 1024 * 1024
_VENUES = ('XSHG', 'XSHE', 'XBSE')
_Digest = re.compile(r'[0-9a-f]{64}')
_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
_Series = Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')]
_Day = Annotated[str, StringConstraints(pattern=r'^\d{4}-\d{2}-\d{2}$')]
_Symbol = Annotated[str, StringConstraints(pattern=r'^\d{6}\.(SH|SZ|BJ)$')]


class _SeriesEvidence(BaseModel):
    model_config = ConfigDict(extra='forbid')

    source: _Text
    revision: _Text
    eligible: dict[_Day, tuple[_Symbol, ...]]


class _MembershipFile(BaseModel):
    model_config = ConfigDict(extra='forbid')

    schema_version: Literal['1']
    series: dict[_Series, _SeriesEvidence]


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate evidence key')
        result[key] = value
    return result


class PinnedFactorEvidence:
    def __init__(self, *, calendar_version: str, calendar_sha256: str,
                 membership_file: Path | None, membership_sha256: str):
        self.calendar_version = calendar_version
        self.calendar_sha256 = calendar_sha256
        self.membership_file = membership_file
        self.membership_sha256 = membership_sha256

    def calendar(self, start: date, end: date) -> CalendarEvidence | None:
        if not 0 <= (end - start).days <= 366 or not self.calendar_version or not _Digest.fullmatch(self.calendar_sha256):
            return None
        try:
            preset = load_calendar_preset(version=self.calendar_version, expected_sha256=self.calendar_sha256)
            as_of = datetime.now(UTC)
            axes = [tuple(d.trading_date for d in CNCalendar(
                compile_calendar(preset, venue_id=venue, start=start, end=end)
            ).trading_days(start, end, as_of=as_of)) for venue in _VENUES]
        except TiveloError:
            return None
        if not axes[0] or any(axis != axes[0] for axis in axes[1:]):
            return None
        return CalendarEvidence('tivelo-market-cn:XSHG+XSHE+XBSE',
                                f'{self.calendar_version}:{preset.version_id}', start, end, axes[0])

    def membership(self, series: str, signal_dates: tuple[date, ...]) -> MembershipEvidence | None:
        path = self.membership_file
        if path is None or not path.is_file() or not _Digest.fullmatch(self.membership_sha256):
            return None
        with path.open('rb') as stream:
            payload = stream.read(_MAX_BYTES + 1)
        digest = hashlib.sha256(payload).hexdigest()
        if len(payload) > _MAX_BYTES or not hmac.compare_digest(digest, self.membership_sha256):
            return None
        try:
            document = _MembershipFile.model_validate(json.loads(payload, object_pairs_hook=_unique_object))
        except (ValueError, RecursionError):
            return None
        selected = document.series.get(series)
        if selected is None:
            return None
        eligible = {date.fromisoformat(day): symbols for day, symbols in selected.eligible.items()}
        if not set(signal_dates) <= eligible.keys():
            return None
        return MembershipEvidence(selected.source, f'{selected.revision}:{digest}',
                                  {day: eligible[day] for day in signal_dates})
