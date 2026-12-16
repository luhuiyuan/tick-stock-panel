"""Offline tests for the persistent gpcw share archive cache."""
from __future__ import annotations

import hashlib
import struct
from io import BytesIO
from zipfile import ZipFile

import pytest

from app.plugins.qatdx import archive_cache, financial_history


def _dat(rows, report_date: int = 20231231) -> bytes:
    """Build one gpcw DAT payload holding ``rows`` = [(code, total, float, announce)]."""
    header = struct.pack("<hIH3I", 0, report_date, len(rows), 0, 314 * 4, 0)
    index_size = struct.calcsize("<6scI")
    base = len(header) + index_size * len(rows)
    index = b""
    body = b""
    for position, (code, total, floating, announce) in enumerate(rows):
        index += struct.pack("<6scI", code.encode(), b"\x01", base + 314 * 4 * position)
        values = [0.0] * 314
        values[237], values[238], values[313] = total, floating, float(announce)
        body += struct.pack("<314f", *values)
    return header + index + body


def _zipped(payload: bytes, name: str = "gpcw20231231.dat") -> bytes:
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr(name, payload)
    return stream.getvalue()


def _catalog_line(name: str, payload: bytes) -> str:
    return f"{name},{hashlib.md5(payload, usedforsecurity=False).hexdigest()},{len(payload)}"


@pytest.fixture(autouse=True)
def _reset_cache():
    yield
    archive_cache.configure_cache(None)


def _wire(monkeypatch, archives: dict[str, bytes]):
    """Patch the downloader with an in-memory upstream; returns the call log."""
    calls: list[str] = []
    catalog = ("\n".join(_catalog_line(name, payload) for name, payload in archives.items()) + "\n").encode()

    def download(url: str, deadline, limit: int = 0):
        calls.append(url)
        if url.endswith("gpcw.txt"):
            return catalog
        name = url.rsplit("/", 1)[-1]
        return archives[name]

    monkeypatch.setattr(financial_history, "_download", download)
    return calls


def test_period_slices_are_downloaded_once(tmp_path, monkeypatch):
    payload = _zipped(_dat([("600000", 100.0, 80.0, 240401)]))
    calls = _wire(monkeypatch, {"gpcw20231231.zip": payload})
    archive_cache.configure_cache(tmp_path / "gpcw")

    first = financial_history.fetch_history(["600000.SH"])
    assert first.height == 1
    assert first["total_shares"][0] == 100.0
    assert len(calls) == 2  # catalog + one archive

    second = financial_history.fetch_history(["600000.SH"])
    assert second.height == 1
    assert len(calls) == 2, "cached period must not be downloaded again"

    stats = archive_cache.get_cache().stats()
    assert stats["cached_periods"] == 1
    assert stats["catalog_periods"] == 1
    assert stats["rows"] == 1
    assert stats["hits"] >= 1


def test_changed_archive_md5_rebuilds_only_that_period(tmp_path, monkeypatch):
    older = _zipped(_dat([("600000", 100.0, 80.0, 240401)], 20230930), "gpcw20230930.dat")
    newer = _zipped(_dat([("600000", 110.0, 88.0, 240401)], 20231231))
    calls = _wire(monkeypatch, {"gpcw20230930.zip": older, "gpcw20231231.zip": newer})
    archive_cache.configure_cache(tmp_path / "gpcw")
    financial_history.fetch_history(["600000.SH"])
    assert len(calls) == 3  # catalog + two archives

    revised = _zipped(_dat([("600000", 120.0, 96.0, 240401)], 20231231))
    calls = _wire(monkeypatch, {"gpcw20230930.zip": older, "gpcw20231231.zip": revised})
    cache = archive_cache.get_cache()
    cache._catalog = None
    cache._catalog_at = 0.0

    frame = financial_history.fetch_history(["600000.SH"], latest_only=True)
    assert frame.sort("period_end")["total_shares"].to_list() == [100.0, 120.0]
    assert calls == ["http://down.tdx.com.cn:8001/tdxfin/gpcw.txt",
                     "http://down.tdx.com.cn:8001/tdxfin/gpcw20231231.zip"]


def test_read_returns_only_requested_symbols(tmp_path, monkeypatch):
    payload = _zipped(_dat([
        ("600000", 100.0, 80.0, 240401),
        ("000001", 200.0, 150.0, 240402),
    ]))
    _wire(monkeypatch, {"gpcw20231231.zip": payload})
    archive_cache.configure_cache(tmp_path / "gpcw")

    frame = financial_history.fetch_history(["000001.SZ"])
    assert frame["symbol"].to_list() == ["000001.SZ"]
    assert frame["total_shares"][0] == 200.0


def test_latest_only_builds_recent_window_only(tmp_path, monkeypatch):
    archives = {
        f"gpcw{period}.zip": _zipped(_dat([("600000", 100.0 + i, 80.0, 240401)], int(period)))
        for i, period in enumerate(["20220930", "20221231", "20230331", "20230630", "20230930"])
    }
    calls = _wire(monkeypatch, archives)
    archive_cache.configure_cache(tmp_path / "gpcw")

    frame = financial_history.fetch_history(["600000.SH"], latest_only=True)
    assert len(calls) == 1 + archive_cache._LATEST_WINDOW
    assert frame.height == archive_cache._LATEST_WINDOW
    assert archive_cache.get_cache().stats()["cached_periods"] == archive_cache._LATEST_WINDOW


def test_empty_period_keeps_slice_schema(tmp_path, monkeypatch):
    """An all-empty report period must not break scans over the other slices."""
    archives = {
        "gpcw19881231.zip": _zipped(_dat([], 19881231), "gpcw19881231.dat"),
        "gpcw20231231.zip": _zipped(_dat([("600000", 100.0, 80.0, 240401)])),
    }
    _wire(monkeypatch, archives)
    archive_cache.configure_cache(tmp_path / "gpcw")

    frame = financial_history.fetch_history(["600000.SH"])
    assert frame.height == 1
    stats = archive_cache.get_cache().stats()
    assert stats["cached_periods"] == 2
    assert stats["rows"] == 1


def test_clear_drops_archives_and_slices(tmp_path, monkeypatch):
    payload = _zipped(_dat([("600000", 100.0, 80.0, 240401)]))
    _wire(monkeypatch, {"gpcw20231231.zip": payload})
    cache_root = tmp_path / "gpcw"
    cache = archive_cache.configure_cache(cache_root)
    financial_history.fetch_history(["600000.SH"])
    assert (cache_root / "parts" / "gpcw20231231.parquet").exists()

    cache.clear()
    assert not cache_root.exists() or not list(cache_root.glob("parts/*.parquet"))
    assert cache.stats()["cached_periods"] == 0


def test_without_cache_the_direct_path_is_used(tmp_path, monkeypatch):
    payload = _zipped(_dat([("600000", 100.0, 80.0, 240401)]))
    calls = _wire(monkeypatch, {"gpcw20231231.zip": payload})
    archive_cache.configure_cache(None)

    frame = financial_history.fetch_history(["600000.SH"])
    assert frame.height == 1
    # 无缓存时每次都要走网络(catalog + 全部归档), 这是改造前的行为。
    assert len(calls) == 2
