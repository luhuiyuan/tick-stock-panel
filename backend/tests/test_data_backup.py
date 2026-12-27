"""行情数据备份包的导出、检查与恢复语义。"""
from __future__ import annotations

import json
import zipfile
from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.services import data_backup
from app.services.data_backup import BackupError


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    (root / "instruments").mkdir(parents=True)
    pl.DataFrame({"symbol": ["000001.SZ", "600000.SH"], "name": ["平安银行", "浦发银行"]}).write_parquet(
        root / "instruments" / "instruments.parquet")
    for day in ("2024-01-02", "2024-01-03"):
        part = root / "kline_daily" / f"date={day}"
        part.mkdir(parents=True)
        pl.DataFrame({
            "symbol": ["000001.SZ"],
            "date": [date.fromisoformat(day)],
            "close": [10.0],
        }).write_parquet(part / "part.parquet")
    return root


def _export(data_dir: Path, keys=None) -> tuple[Path, dict]:
    out = data_dir / data_backup.WORK_DIR / "test" / "export.zip"
    manifest = data_backup.build_archive(data_dir, keys, out)
    return out, manifest


def test_estimate_counts_files_and_range(data_dir: Path) -> None:
    stats = data_backup.estimate(data_dir)
    by_key = {item["key"]: item for item in stats["tables"]}
    assert by_key["instruments"]["files"] == 1
    assert by_key["daily"]["files"] == 2
    assert by_key["daily"]["range"] == ["2024-01-02", "2024-01-03"]
    assert stats["total_files"] == 3


def test_export_writes_manifest_and_entries(data_dir: Path) -> None:
    out, manifest = _export(data_dir)
    assert out.is_file()
    assert manifest["format"] == data_backup.FORMAT
    assert manifest["tables"]["daily"]["files"] == 2
    with zipfile.ZipFile(out) as archive:
        names = set(archive.namelist())
        assert "manifest.json" in names
        assert "instruments/instruments.parquet" in names
        assert "kline_daily/date=2024-01-02/part.parquet" in names
        packed = json.loads(archive.read("manifest.json"))
        assert packed["tables"]["instruments"]["rows"] == 2


def test_inspect_reports_conflicts_and_range(data_dir: Path) -> None:
    out, _ = _export(data_dir)
    preview = data_backup.inspect_archive(data_dir, out)
    tables = {item["key"]: item for item in preview["tables"]}
    assert tables["daily"]["conflicts"] == 2
    assert tables["instruments"]["files"] == 1
    assert preview["total_files"] == 3
    assert any("日 K 覆盖" in text for text in preview["warnings"])


def test_replace_drops_local_only_rows(data_dir: Path) -> None:
    out, _ = _export(data_dir)
    local = data_dir / "kline_daily" / "date=2024-01-02" / "part.parquet"
    pl.DataFrame({"symbol": ["000001.SZ", "600000.SH"],
                  "date": [date(2024, 1, 2), date(2024, 1, 2)],
                  "close": [99.0, 88.0]}).write_parquet(local)

    result = data_backup.apply_archive(data_dir, out, ["daily"], mode="replace")
    assert result["written"] == 2 and not result["failed"]
    frame = pl.read_parquet(local)
    assert frame["symbol"].to_list() == ["000001.SZ"]
    assert frame["close"].to_list() == [10.0]


def test_merge_keeps_local_rows_and_prefers_backup(data_dir: Path) -> None:
    out, _ = _export(data_dir)
    local = data_dir / "kline_daily" / "date=2024-01-02" / "part.parquet"
    pl.DataFrame({"symbol": ["000001.SZ", "600000.SH"],
                  "date": [date(2024, 1, 2), date(2024, 1, 2)],
                  "close": [99.0, 88.0]}).write_parquet(local)

    result = data_backup.apply_archive(data_dir, out, ["daily"], mode="merge")
    assert result["merged"] == 2
    frame = pl.read_parquet(local).sort("symbol")
    assert frame["symbol"].to_list() == ["000001.SZ", "600000.SH"]
    # 备份行在后，keep="last" → 备份值覆盖本地同名行，本地独占行保留。
    assert frame["close"].to_list() == [10.0, 88.0]


def test_rejects_zip_slip(tmp_path: Path, data_dir: Path) -> None:
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as archive:
        archive.writestr("manifest.json", json.dumps({
            "format": data_backup.FORMAT, "format_version": 1, "tables": {}}))
        archive.writestr("../evil.parquet", b"x")
    with pytest.raises(BackupError):
        data_backup.inspect_archive(data_dir, evil)


def test_rejects_unknown_directory(tmp_path: Path, data_dir: Path) -> None:
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("manifest.json", json.dumps({
            "format": data_backup.FORMAT, "format_version": 1, "tables": {}}))
        archive.writestr("cache/secret.parquet", b"x")
    with pytest.raises(BackupError):
        data_backup.inspect_archive(data_dir, bad)


def test_enriched_schema_mismatch_is_skipped(tmp_path: Path, data_dir: Path) -> None:
    part = data_dir / "kline_daily_enriched" / "date=2024-01-02"
    part.mkdir(parents=True)
    pl.DataFrame({"symbol": ["000001.SZ"], "date": [date(2024, 1, 2)], "ma5": [1.0]}).write_parquet(
        part / "part.parquet")
    out, manifest = _export(data_dir)
    assert manifest["tables"]["enriched"]["schema_hash"]

    # 本地列结构变化（模拟版本升级后列被重命名）
    pl.DataFrame({"symbol": ["000001.SZ"], "date": [date(2024, 1, 2)], "ma_5": [1.0]}).write_parquet(
        part / "part.parquet")

    result = data_backup.apply_archive(data_dir, out, ["enriched"], mode="replace")
    assert result["skipped_tables"] and result["skipped_tables"][0]["key"] == "enriched"
    assert result["written"] == 0
    frame = pl.read_parquet(part / "part.parquet")
    assert frame.columns == ["symbol", "date", "ma_5"]


def test_sweep_orphans_keeps_alive_and_upload_dirs(data_dir: Path) -> None:
    """重启后内存任务没了，磁盘上的包也该顺手清掉；正在用的一律留着。"""
    import os
    import time

    root = data_backup.work_root(data_dir)
    orphan = root / "deadbeef" / "export.zip"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"stale")
    alive_dir = root / "cafebabe"
    alive_dir.mkdir()
    uploads = root / "uploads" / "0123456789abcdef" / "upload.zip"
    uploads.parent.mkdir(parents=True)
    uploads.write_bytes(b"upload")
    fresh = root / "freshdir"
    fresh.mkdir()
    old = time.time() - 3600
    for path in (orphan.parent, alive_dir, uploads.parent.parent):
        os.utime(path, (old, old))

    removed = data_backup.sweep_orphans(data_dir, {"cafebabe"})

    assert removed == 1
    assert not orphan.parent.exists()
    assert alive_dir.is_dir()
    assert uploads.is_file()
    assert fresh.is_dir(), "刚建的目录可能正在写入，不能被清掉"


def test_restore_seeds_worker_sync_state(data_dir: Path, tmp_path: Path) -> None:
    out, manifest = _export(data_dir)
    sync = manifest["sync"]
    assert sync["version"] == 1 and sync["revision"]
    assert "instruments/instruments.parquet" in sync["files"]

    restored = tmp_path / "restored"
    result = data_backup.apply_archive(restored, out, None, mode="replace")

    assert result["sync_state"] == "restored"
    state = json.loads((restored / "worker" / "sync_state.json").read_text())
    assert state["revision"] == sync["revision"]
    assert set(state["files"]) == set(sync["files"])

    from app.services.worker_data_sync import build_manifest
    assert build_manifest(restored)["revision"] == sync["revision"]


def test_partial_restore_invalidates_stale_worker_sync_state(data_dir: Path) -> None:
    out, _ = _export(data_dir)
    state_path = data_dir / "worker" / "sync_state.json"
    cache_path = data_dir / "cache" / "worker_data_manifest.json"
    state_path.parent.mkdir(parents=True)
    cache_path.parent.mkdir(parents=True)
    state_path.write_text('{"revision":"stale","files":{}}')
    cache_path.write_text('{"revision":"stale"}')

    result = data_backup.apply_archive(data_dir, out, ["daily"], mode="replace")

    assert result["sync_state"] == "invalidated"
    assert not state_path.exists()
    assert not cache_path.exists()


def test_merge_restore_never_seeds_sync_state(data_dir: Path, tmp_path: Path) -> None:
    out, _ = _export(data_dir)
    restored = tmp_path / "merged"
    result = data_backup.apply_archive(restored, out, None, mode="merge")
    assert result["sync_state"] == "invalidated"
    assert not (restored / "worker" / "sync_state.json").exists()
