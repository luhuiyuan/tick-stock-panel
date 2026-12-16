# The MIT License (MIT)
#
# Copyright (c) 2016-2021 yutiansut/QUANTAXIS
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Standalone TDX share history; not registered as a financial provider.

Adapted from QUANTAXIS commit 232aa7ac9869966108f02a8fff85f1f7b09a9ce2:
QAFetch/QAfinancial.py, QAData/financial_mean.py, QAFetch/QATdx.py and
QAData/data_marketvalue.py. DAT layout follows the vendored pytdx crawler.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from datetime import date
from io import BytesIO
from math import isfinite
from struct import Struct
from typing import Literal, TypedDict
from zipfile import ZipFile

from . import client

_HEADER = Struct("<hIH3I")
_INDEX = Struct("<6scI")
_FLOAT = Struct("<f")
_TOTAL_FIELD, _FLOAT_FIELD, _ANNOUNCE_FIELD = 238, 239, 314


class FinancialShareRow(TypedDict):
    symbol: str
    period_end: date
    announce_date: date | None
    total_shares: float | None
    float_shares: float | None


class ShareEvent(TypedDict):
    symbol: str
    event_date: date
    category: int
    total_shares_before: float | None
    float_shares_before: float | None
    total_shares: float | None
    float_shares: float | None


def _positive_shares(raw: float | None, scale: int) -> float | None:
    if raw is not None and isfinite(raw) and raw > 0:
        value = raw * scale
        if isfinite(value):
            return value
    return None


def _announcement_date(raw: float, period_end: date) -> date | None:
    # YYMMDD has no century. Choose the year in the century nearest the report
    # period; the caller still rejects an announcement that predates the report.
    if not isfinite(raw) or not raw.is_integer() or not 101 <= raw <= 991231:
        return None
    encoded = f"{int(raw):06d}"
    year = int(encoded[:2])
    month = int(encoded[2:4])
    day = int(encoded[4:])
    century_year = period_end.year // 100 * 100 + year
    year = min(
        (century_year - 100, century_year, century_year + 100),
        key=lambda candidate: (abs(candidate - period_end.year), candidate < period_end.year),
    )
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _archive_payload(payload: bytes) -> bytes:
    """Unwrap the single DAT inside a gpcw ZIP archive."""
    if payload.startswith(b"PK\x03\x04"):
        with ZipFile(BytesIO(payload)) as archive:
            members = [member for member in archive.infolist() if member.filename.lower().endswith(".dat")]
            if len(members) != 1:
                raise ValueError("TDX financial ZIP must contain exactly one DAT")
            if members[0].file_size > 256 * 1024 * 1024:
                raise ValueError("TDX financial DAT exceeds size limit")
            payload = archive.read(members[0])
    return payload


def _iter_share_rows(
    payload: bytes,
    *,
    scale: int,
    codes: set[str] | None = None,
) -> Iterator[tuple[str, date, date | None, float | None, float | None]]:
    """Yield (code, period_end, announce_date, total_shares, float_shares).

    ``codes=None`` keeps every row in the archive, which is what the persistent
    archive cache needs: one immutable slice per report period, independent of
    whichever symbols a caller happens to ask for.
    """
    payload = _archive_payload(payload)
    if len(payload) < _HEADER.size:
        raise ValueError("Incomplete TDX financial header")
    _, report_date, count, _, row_size, _ = _HEADER.unpack_from(payload)
    period_end = date(report_date // 10_000, report_date // 100 % 100, report_date % 100)
    index_end = _HEADER.size + count * _INDEX.size
    if index_end > len(payload) or row_size % _FLOAT.size or row_size < _FLOAT_FIELD * _FLOAT.size:
        raise ValueError("Invalid TDX financial index or share record size")

    def field(offset: int, number: int) -> float:
        return _FLOAT.unpack_from(payload, offset + (number - 1) * _FLOAT.size)[0]

    for pos in range(_HEADER.size, index_end, _INDEX.size):
        raw_code, _, offset = _INDEX.unpack_from(payload, pos)
        if offset < index_end or offset + row_size > len(payload):
            raise ValueError("TDX financial row offset outside data section")
        code = raw_code.decode("ascii")
        if codes is not None and code not in codes:
            continue
        yield (
            code,
            period_end,
            _announcement_date(field(offset, _ANNOUNCE_FIELD), period_end)
            if row_size >= _ANNOUNCE_FIELD * _FLOAT.size else None,
            _positive_shares(field(offset, _TOTAL_FIELD), scale),
            _positive_shares(field(offset, _FLOAT_FIELD), scale),
        )


def parse_share_codes(
    payload: bytes,
    *,
    raw_share_unit: Literal["shares", "ten_thousand_shares"] = "shares",
) -> list[dict]:
    """Read every row of one archive keyed by bare 6-digit code.

    Used to build a period slice that any later symbol query can reuse, so the
    same archive is never downloaded or parsed twice.
    """
    scale = {"shares": 1, "ten_thousand_shares": 10_000}.get(raw_share_unit)
    if scale is None:
        raise ValueError(f"Unsupported financial archive share unit: {raw_share_unit}")
    return [
        {
            "code": code,
            "period_end": period_end,
            "announce_date": announce,
            "total_shares": total,
            "float_shares": floating,
        }
        for code, period_end, announce, total, floating in _iter_share_rows(payload, scale=scale)
    ]


def parse_financial_shares(
    payload: bytes,
    *,
    symbols: Iterable[str],
    raw_share_unit: Literal["shares", "ten_thousand_shares"],
) -> list[FinancialShareRow]:
    """Read one official gpcw DAT or ZIP in memory, for supplied TSP symbols.

    The caller supplies the confirmed archive unit and the exchange-qualified
    symbol mapping; ambiguous bare codes are rejected. The archive's reported
    announcement date is not independently established as first disclosure.
    """
    scale = {"shares": 1, "ten_thousand_shares": 10_000}.get(raw_share_unit)
    if scale is None:
        raise ValueError(f"Unsupported financial archive share unit: {raw_share_unit}")
    by_code: dict[str, str] = {}
    for symbol in symbols:
        parsed = client.split_symbol(symbol)
        if parsed is None:
            raise ValueError(f"Invalid TSP symbol: {symbol}")
        market, code = parsed
        normalized = client.to_symbol(market, code)
        if normalized is None:
            raise ValueError(f"Invalid TSP symbol: {symbol}")
        if code in by_code and by_code[code] != normalized:
            raise ValueError(f"Ambiguous financial archive code: {code}")
        by_code[code] = normalized

    rows: list[FinancialShareRow] = []
    for code, period_end, announce, total, floating in _iter_share_rows(
        payload, scale=scale, codes=set(by_code)
    ):
        rows.append({
            "symbol": by_code[code],
            "period_end": period_end,
            "announce_date": announce,
            "total_shares": total,
            "float_shares": floating,
        })
    return rows


def parse_xdxr_share_events(symbol: str, rows: Iterable[Mapping[str, int | float | None]]) -> list[ShareEvent]:
    """Map vendor before/after values from 万股 to 股 without inventing availability dates."""
    events: list[ShareEvent] = []
    for row in rows:
        total = _positive_shares(row.get("houzongguben"), 10_000)
        floating = _positive_shares(row.get("panhouliutong"), 10_000)
        if total is None and floating is None:
            continue
        event_date = date(int(row["year"]), int(row["month"]), int(row["day"]))
        events.append({
            "symbol": symbol,
            "event_date": event_date,
            "category": int(row["category"]),
            "total_shares_before": _positive_shares(row.get("qianzongguben"), 10_000),
            "float_shares_before": _positive_shares(row.get("panqianliutong"), 10_000),
            "total_shares": total,
            "float_shares": floating,
        })
    return sorted(events, key=lambda event: event["event_date"])


def fetch_xdxr_share_events(symbol: str) -> list[ShareEvent]:
    """Explicit, read-only request through the existing QATDX client."""
    parsed = client.split_symbol(symbol)
    if parsed is None:
        raise ValueError(f"Invalid TSP symbol: {symbol}")
    return parse_xdxr_share_events(symbol.strip().upper(), client.xdxr(*parsed))


def shares_on_event_dates(
    symbol: str, days: Iterable[date], events: Iterable[ShareEvent],
) -> dict[date, tuple[float | None, float | None]]:
    """Reconstruct (total, float) shares by event date, not point-in-time availability.

    As in QUANTAXIS, exclude category 6 (issuance, not listing) and carry
    forward complete post-event values. Dates before the first event stay empty.
    """
    ordered = sorted((
        event for event in events
        if event["symbol"] == symbol and event["category"] != 6
        and event["total_shares"] is not None and event["float_shares"] is not None
    ), key=lambda event: event["event_date"])
    result: dict[date, tuple[float | None, float | None]] = {}
    current = (None, None)
    index = 0
    for day in sorted(set(days)):
        while index < len(ordered) and ordered[index]["event_date"] <= day:
            event = ordered[index]
            current = (event["total_shares"], event["float_shares"])
            index += 1
        result[day] = current
    return result
