"""Offline tests for the QATDX historical shares integration."""
from datetime import date

import polars as pl
import pytest

from app.services import financial_sync
from app.plugins.qatdx import financial_history
from app.plugins.qatdx.provider import QatdxProvider


def _rows(value=100.0, announcement=date(2024, 4, 1)):
    return pl.DataFrame({
        "symbol": ["600000.SH"], "period_end": [date(2023, 12, 31)],
        "announce_date": [announcement], "total_shares": [value], "float_shares": [80.0],
    })


def test_share_merge_preserves_different_announcements():
    merged = financial_sync._merge_share_history(
        _rows(), _rows(110.0, date(2024, 4, 2)),
    )
    assert merged.height == 2
    assert financial_sync._merge_share_history(_rows(), _rows()).height == 1


def test_share_conflict_does_not_replace_table(tmp_path, monkeypatch):
    path = tmp_path / "financials/shares/part.parquet"
    path.parent.mkdir(parents=True)
    _rows().write_parquet(path)
    before = path.read_bytes()
    monkeypatch.setattr(financial_sync, "_fetch_table", lambda *a, **k: _rows(110.0))
    with pytest.raises(ValueError, match="Conflicting"):
        financial_sync._sync_share_history(["600000.SH"], tmp_path, None)
    assert path.read_bytes() == before


def test_history_failure_propagates_without_backup(monkeypatch):
    from app.data_providers import custom
    from app.services import preferences

    class Broken:
        def get_financials(self, *args, **kwargs):
            raise TimeoutError("archive unavailable")

    monkeypatch.setattr(financial_sync, "_financial_is_custom", lambda: True)
    monkeypatch.setattr(preferences, "get_financial_provider", lambda: "qatdx")
    monkeypatch.setattr(custom, "get_provider", lambda name: Broken())
    def backup(*args, **kwargs):
        pytest.fail("historical shares must not use a backup")
    monkeypatch.setattr(financial_sync, "_fill_missing_from_backup", backup)
    with pytest.raises(TimeoutError):
        financial_sync._fetch_table("shares", ["600000.SH"], None, latest_only=False)


def test_qatdx_provider_uses_history_not_finance_snapshot(monkeypatch):
    calls = []
    def history(symbols, *, latest_only):
        calls.append((symbols, latest_only))
        return _rows()
    monkeypatch.setattr(financial_history, "fetch_history", history)
    assert QatdxProvider().get_financials("shares", ["600000.SH"], False).height == 1
    assert calls == [(["600000.SH"], False)]


def test_missing_announcement_is_rejected():
    with pytest.raises(ValueError, match="Invalid historical"):
        financial_sync._merge_share_history(_rows().with_columns(pl.lit(None).alias("announce_date")))


def _archive(report_date=20231231, announce_date=240401):
    import struct

    values = [0.0] * 314
    values[237], values[238], values[313] = 100.0, 80.0, float(announce_date)
    offset = struct.calcsize("<hIH3I") + struct.calcsize("<6scI")
    return (
        struct.pack("<hIH3I", 0, report_date, 1, 0, len(values) * 4, 0)
        + struct.pack("<6scI", b"600000", b"\x01", offset)
        + struct.pack("<314f", *values)
    )


def test_parser_units_and_report_announcement_are_distinct():
    from app.plugins.qatdx.share_history import parse_financial_shares

    for unit, scale in [("shares", 1), ("ten_thousand_shares", 10_000)]:
        row = parse_financial_shares(
            _archive(), symbols=["600000.SH"], raw_share_unit=unit,
        )[0]
        assert row["total_shares"] == 100 * scale
        assert row["float_shares"] == 80 * scale
        assert row["period_end"] == date(2023, 12, 31)
        assert row["announce_date"] == date(2024, 4, 1)


def test_official_archive_download_pins_checksum_and_provenance(monkeypatch):
    import hashlib
    from io import BytesIO
    from zipfile import ZipFile

    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr("gpcw20231231.dat", _archive())
    payload = stream.getvalue()
    md5 = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    catalog = f"gpcw20231231.zip,{md5},{len(payload)}\n".encode()
    calls = []

    def download(url, deadline, limit=0):
        calls.append(url)
        return catalog if url.endswith("gpcw.txt") else payload

    monkeypatch.setattr(financial_history, "_download", download)
    frame = financial_history.fetch_history(["600000.SH"])
    assert frame.height == 1
    assert len(calls) == 2
    assert frame["source_sha256"][0] == hashlib.sha256(payload).hexdigest()
    assert frame["catalog_sha256"][0] == hashlib.sha256(catalog).hexdigest()
    assert frame["total_shares"][0] == 100.0


def test_bad_archive_checksum_aborts(monkeypatch):
    catalog = b"gpcw20231231.zip,00000000000000000000000000000000,3\n"
    monkeypatch.setattr(
        financial_history, "_download",
        lambda url, *args: catalog if url.endswith("gpcw.txt") else b"bad",
    )
    with pytest.raises(ValueError, match="checksum"):
        financial_history.fetch_history(["600000.SH"])


def test_share_file_changes_invalidate_stock_cache(tmp_path):
    import threading
    from types import SimpleNamespace
    from app.repository import KlineRepository

    repo = object.__new__(KlineRepository)
    repo.store = SimpleNamespace(data_dir=tmp_path)
    repo._prepared_daily_lock = threading.Lock()
    repo._prepared_daily = {("stock", "600000.SH"): object()}
    repo._enriched_history_cache = _rows()
    before = repo._check_share_history_version()
    path = tmp_path / "financials/shares/part.parquet"
    path.parent.mkdir(parents=True)
    _rows().write_parquet(path)
    assert repo._check_share_history_version() != before
    assert repo._enriched_history_cache is None
    assert repo._prepared_daily == {}


@pytest.mark.parametrize(
    ("report_date", "announce_date", "expected"),
    [
        (19911231, 920401, date(1992, 4, 1)),
        (19991231, 401, date(2000, 4, 1)),
        (20231231, 240401, date(2024, 4, 1)),
    ],
)
def test_announcement_century_is_resolved_near_report_period(
    report_date, announce_date, expected,
):
    from app.plugins.qatdx.share_history import parse_financial_shares

    row, = parse_financial_shares(
        _archive(report_date, announce_date),
        symbols=["600000.SH"],
        raw_share_unit="shares",
    )
    assert row["period_end"].year == report_date // 10000
    assert row["announce_date"] == expected


def test_invalid_two_digit_announcement_date_remains_missing():
    from app.plugins.qatdx.share_history import parse_financial_shares

    row, = parse_financial_shares(
        _archive(19991231, 990231), symbols=["600000.SH"], raw_share_unit="shares"
    )
    assert row["announce_date"] is None
