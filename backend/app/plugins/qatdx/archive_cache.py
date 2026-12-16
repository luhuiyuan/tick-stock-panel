"""Persistent local cache for the TDX gpcw historical share archives.

The upstream endpoint only publishes one archive per report period containing
every listed company, and offers no per-symbol query. Reading a couple of
symbols therefore used to require downloading and parsing the whole 1988→now
catalog — and doing it once per 300-symbol batch, which turned a 90-second job
into half an hour of repeated network reads.

This module keeps one immutable slice per report period on disk
(``parts/gpcwYYYYMMDD.parquet``, keyed by bare 6-digit code) plus the raw
archives, both validated against the md5 in ``gpcw.txt``. Once a period is
materialised it is never downloaded or parsed again unless the upstream archive
actually changes, so any later symbol query — a full ``sync_shares``, a 300-wide
``enrich`` batch, or a single preflight probe — is a local filtered read.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path

import polars as pl

from .statements import SLICE_COLUMNS as _STATEMENT_COLUMNS

logger = logging.getLogger(__name__)

_BASE = "http://down.tdx.com.cn:8001/tdxfin/"
_CATALOG_NAME = "gpcw.txt"
_MAX_CATALOG = 2 * 1024 * 1024
_MAX_DOWNLOAD = 64 * 1024 * 1024
_BUDGET_SECONDS = 25 * 60
_CATALOG_TTL_SECONDS = 600
# Latest-only reads still need a small window: the newest report period is
# usually a placeholder, and disclosures trail the period end by weeks.
_LATEST_WINDOW = 3

_PROVENANCE = ("source", "source_url", "source_sha256", "source_md5", "source_share_unit")

# Fixed slice schema: an early report period can legitimately contain no usable
# row, and an empty frame must still carry the columns later scans expect.
# The statement columns come from the same archive row, so one parse serves both
# the share table and the three statements + metrics.
_SLICE_SCHEMA = {
    "code": pl.Utf8,
    "period_end": pl.Date,
    "announce_date": pl.Date,
    "total_shares": pl.Float64,
    "float_shares": pl.Float64,
    **{name: pl.Float64 for name in _STATEMENT_COLUMNS},
    **{name: pl.Utf8 for name in _PROVENANCE},
}


def _utc_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).isoformat()


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, path)


def _md5(payload: bytes) -> str:
    return hashlib.md5(payload, usedforsecurity=False).hexdigest()


class ShareArchiveCache:
    """On-disk materialisation of every gpcw report period."""

    # 2: 分片从"仅股本"扩成"股本 + 三大报表列", 旧分片按 schema 校验失效重建。
    VERSION = 2

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.archives = self.root / "archives"
        self.parts = self.root / "parts"
        self._state_path = self.root / "state.json"
        self._catalog_path = self.root / "catalog.json"
        self._lock = threading.RLock()
        self._catalog: dict[str, dict] | None = None
        self._catalog_sha: str | None = None
        self._catalog_at = 0.0
        self._state: dict | None = None
        self._hits = 0
        self._misses = 0

    # ── catalog ────────────────────────────────────────────────────────────

    def _load_catalog_file(self) -> tuple[dict[str, dict], str] | None:
        try:
            raw = json.loads(self._catalog_path.read_text(encoding="utf-8"))
            entries = raw.get("entries") or {}
            sha = raw.get("sha256") or ""
            if isinstance(entries, dict) and entries and sha:
                return entries, sha
        except (OSError, ValueError):
            return None
        return None

    def catalog(self, *, refresh: bool = False) -> tuple[dict[str, dict], str]:
        """Return {archive name: {md5, size}} plus the catalog digest."""
        with self._lock:
            fresh = (
                not refresh
                and self._catalog is not None
                and (time.monotonic() - self._catalog_at) < _CATALOG_TTL_SECONDS
            )
            if fresh:
                return self._catalog, self._catalog_sha or ""

            from .financial_history import _download

            try:
                payload = _download(_BASE + _CATALOG_NAME, time.monotonic() + 60, _MAX_CATALOG)
            except Exception as exc:  # noqa: BLE001
                cached = self._load_catalog_file()
                if cached is None:
                    raise
                logger.warning("gpcw 清单拉取失败, 沿用本地缓存: %s", exc)
                self._catalog, self._catalog_sha = cached
                self._catalog_at = time.monotonic()
                return cached

            sha = hashlib.sha256(payload).hexdigest()
            entries: dict[str, dict] = {}
            for line in payload.decode("utf-8-sig").splitlines():
                if not line.strip():
                    continue
                parts = line.split(",")
                if len(parts) != 3:
                    raise ValueError("Unexpected TDX financial catalog entry")
                name, md5, size_text = (part.strip() for part in parts)
                if not name.startswith("gpcw") or not name.endswith(".zip"):
                    raise ValueError(f"Unexpected TDX financial catalog entry: {name}")
                size = int(size_text)
                if not 0 < size <= _MAX_DOWNLOAD or len(md5) != 32:
                    raise ValueError(f"Invalid TDX catalog checksum or size: {name}")
                entries[name] = {"md5": md5.lower(), "size": size}
            if not entries:
                raise ValueError("Empty TDX financial catalog")

            self._catalog, self._catalog_sha, self._catalog_at = entries, sha, time.monotonic()
            try:
                _atomic_write(self._catalog_path, json.dumps(
                    {"sha256": sha, "fetched_at": _utc_iso(), "entries": entries},
                    ensure_ascii=False).encode("utf-8"))
            except OSError as exc:  # noqa: BLE001
                logger.warning("写入 gpcw 清单缓存失败: %s", exc)
            return entries, sha

    # ── state ──────────────────────────────────────────────────────────────

    @property
    def state(self) -> dict:
        with self._lock:
            if self._state is not None:
                return self._state
            try:
                loaded = json.loads(self._state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = {}
            if not isinstance(loaded, dict) or loaded.get("version") != self.VERSION:
                loaded = {"version": self.VERSION, "parts": {}}
            loaded.setdefault("parts", {})
            self._state = loaded
            return loaded

    def _save_state(self) -> None:
        with self._lock:
            try:
                _atomic_write(self._state_path, json.dumps(self.state, ensure_ascii=False).encode("utf-8"))
            except OSError as exc:  # noqa: BLE001
                logger.warning("写入股本缓存索引失败: %s", exc)

    # ── parts ──────────────────────────────────────────────────────────────

    def _archive_bytes(self, name: str, entry: dict) -> bytes:
        path = self.archives / name
        if path.exists():
            cached = path.read_bytes()
            if len(cached) == entry["size"] and _md5(cached) == entry["md5"]:
                return cached
            logger.warning("股本归档缓存校验失败, 重新下载: %s", name)

        from .financial_history import _download

        payload = _download(_BASE + name, time.monotonic() + _BUDGET_SECONDS, entry["size"])
        if len(payload) != entry["size"] or _md5(payload) != entry["md5"]:
            raise ValueError(f"TDX archive size/checksum mismatch: {name}")
        try:
            _atomic_write(path, payload)
        except OSError as exc:  # noqa: BLE001
            logger.warning("写入股本归档缓存失败 %s: %s", name, exc)
        return payload

    def _part_valid(self, part: Path, entry: dict, recorded: dict | None) -> bool:
        if not (part.exists() and recorded and recorded.get("md5") == entry["md5"]):
            return False
        try:
            columns = set(pl.read_parquet_schema(part))
        except Exception:  # noqa: BLE001
            return False
        return set(_SLICE_SCHEMA) <= columns

    def ensure_part(self, name: str, entry: dict) -> Path:
        """Materialise one report period, reusing the cached slice when valid."""
        stem = name[:-4] if name.endswith(".zip") else name
        part = self.parts / f"{stem}.parquet"
        if self._part_valid(part, entry, self.state["parts"].get(name)):
            self._hits += 1
            return part

        with self._lock:
            if self._part_valid(part, entry, self.state["parts"].get(name)):
                self._hits += 1
                return part

            self._misses += 1
            from .statements import parse_archive

            payload = self._archive_bytes(name, entry)
            rows = parse_archive(payload)
            # Keep every row: shares may be unusable while the statements are
            # complete (and vice versa). Validity is enforced per reader so the
            # share table keeps its guarantees without starving statements.
            logger.info("gpcw 分片构建 %s: rows=%d", name, len(rows))

            frame = pl.DataFrame(
                {key: [row.get(key) for row in rows] for key in _SLICE_SCHEMA if key not in _PROVENANCE},
                schema={key: dtype for key, dtype in _SLICE_SCHEMA.items() if key not in _PROVENANCE},
            )
            frame = frame.with_columns(
                pl.lit("qatdx").alias("source"),
                pl.lit(_BASE + name).alias("source_url"),
                pl.lit(hashlib.sha256(payload).hexdigest()).alias("source_sha256"),
                pl.lit(entry["md5"]).alias("source_md5"),
                pl.lit("shares").alias("source_share_unit"),
            ).select(list(_SLICE_SCHEMA))
            tmp = part.with_name(part.name + ".tmp")
            part.parent.mkdir(parents=True, exist_ok=True)
            frame.write_parquet(tmp)
            os.replace(tmp, part)

            self.state["parts"][name] = {
                "md5": entry["md5"],
                "rows": frame.height,
                "built_at": _utc_iso(),
                "bytes": part.stat().st_size,
            }
            self._save_state()
            return part

    # ── read ───────────────────────────────────────────────────────────────

    def read(
        self,
        symbols: list[str],
        *,
        latest_only: bool = False,
        columns: list[str] | None = None,
    ) -> pl.DataFrame:
        """Return local slice rows for the requested TSP symbols.

        ``columns=None`` is the share contract: share columns plus provenance,
        with unusable share rows filtered out. Supplying ``columns`` returns
        those statement columns instead, keeping rows whose shares are missing.
        """
        from . import client

        if not symbols:
            return pl.DataFrame()

        want: dict[str, str] = {}
        for symbol in symbols:
            parsed = client.split_symbol(symbol)
            if parsed is None:
                raise ValueError(f"Invalid TSP symbol: {symbol}")
            market, code = parsed
            normalized = client.to_symbol(market, code)
            if normalized is None:
                raise ValueError(f"Invalid TSP symbol: {symbol}")
            if code in want and want[code] != normalized:
                raise ValueError(f"Ambiguous financial archive code: {code}")
            want[code] = normalized

        entries, sha = self.catalog()
        names = sorted(entries)
        if latest_only:
            names = names[-_LATEST_WINDOW:]
        paths = [str(self.ensure_part(name, entries[name])) for name in names]
        if not paths:
            return pl.DataFrame()

        shares_only = columns is None
        selected = ["total_shares", "float_shares"] if shares_only else list(columns)
        scan_columns = ["code", "period_end", "announce_date", *selected]
        if shares_only:
            scan_columns += list(_PROVENANCE)
        frame = (
            pl.scan_parquet(paths)
            .select(scan_columns)
            .filter(pl.col("code").is_in(list(want)))
            .collect()
        )
        if frame.is_empty():
            logger.warning("qatdx 归档: 请求的 %d 只标的在该区间无可用记录", len(want))
            return pl.DataFrame()

        if shares_only:
            frame = frame.filter(
                pl.col("announce_date").is_not_null()
                & pl.all_horizontal(pl.col("total_shares", "float_shares").is_not_null())
                & (pl.col("total_shares") > 0)
                & (pl.col("float_shares") > 0)
                & (pl.col("total_shares") >= pl.col("float_shares"))
            )
            if frame.is_empty():
                logger.warning("qatdx 归档: 请求的 %d 只标的在该区间无可用记录", len(want))
                return pl.DataFrame()

        frame = frame.with_columns(
            pl.col("code").replace_strict(want, return_dtype=pl.Utf8).alias("symbol"),
        )
        if shares_only:
            frame = frame.with_columns(pl.lit(sha).alias("catalog_sha256")).select([
                "symbol", "period_end", "announce_date", "total_shares", "float_shares",
                *_PROVENANCE, "catalog_sha256",
            ])
        else:
            frame = frame.select(["symbol", "period_end", "announce_date", *selected])
        frame = frame.sort(["symbol", "period_end", "announce_date"])

        missing = set(want.values()) - set(frame["symbol"].unique().to_list())
        if missing:
            logger.warning("qatdx 归档: %d 只请求标的没有可用记录", len(missing))
        return frame

    # ── maintenance / reporting ────────────────────────────────────────────

    def warm(self, *, latest_only: bool = False) -> int:
        """Materialise every missing period; returns the number of rebuilt slices."""
        entries, _ = self.catalog()
        names = sorted(entries)
        if latest_only:
            names = names[-_LATEST_WINDOW:]
        before = self._misses
        for name in names:
            self.ensure_part(name, entries[name])
        return self._misses - before

    def prune(self) -> int:
        """Drop slices and archives the upstream catalog no longer lists."""
        entries, _ = self.catalog(refresh=True)
        removed = 0
        with self._lock:
            for name in list(self.state["parts"]):
                if name not in entries:
                    stem = name[:-4] if name.endswith(".zip") else name
                    (self.parts / f"{stem}.parquet").unlink(missing_ok=True)
                    self.state["parts"].pop(name, None)
                    removed += 1
            self._save_state()
        keep = {n[:-4] if n.endswith(".zip") else n for n in entries}
        keep |= set(entries)
        for folder in (self.archives, self.parts):
            if folder.exists():
                for path in folder.iterdir():
                    if path.name in keep or path.stem in keep:
                        continue
                    if path.name.endswith(".tmp"):
                        path.unlink(missing_ok=True)
                        removed += 1
        return removed

    def clear(self) -> None:
        """Delete every cached archive and slice."""
        import shutil

        with self._lock:
            for folder in (self.archives, self.parts):
                shutil.rmtree(folder, ignore_errors=True)
            self._state_path.unlink(missing_ok=True)
            self._catalog_path.unlink(missing_ok=True)
            self._state = None
            self._catalog = None
            self._catalog_sha = None
            self._catalog_at = 0.0
            self._hits = self._misses = 0

    def stats(self) -> dict:
        """Snapshot for the data page: coverage, disk usage and hit counters."""
        entries, sha = self.catalog()
        state = self.state
        parts = state["parts"]
        periods = sorted(
            name[4:12] for name in parts if len(name) >= 12 and name[4:12].isdigit()
        )
        archive_bytes = sum(p.stat().st_size for p in self.archives.glob("*.zip")) if self.archives.exists() else 0
        part_bytes = sum(p.stat().st_size for p in self.parts.glob("*.parquet")) if self.parts.exists() else 0
        built = [v["built_at"] for v in parts.values() if v.get("built_at")]
        return {
            "enabled": True,
            "root": str(self.root),
            "catalog_sha256": sha,
            "catalog_periods": len(entries),
            "cached_periods": len(parts),
            "pending_periods": max(0, len(entries) - len(parts)),
            "first_period": _fmt_period(periods[0]) if periods else None,
            "last_period": _fmt_period(periods[-1]) if periods else None,
            "rows": sum(int(v.get("rows") or 0) for v in parts.values()),
            "archive_bytes": archive_bytes,
            "part_bytes": part_bytes,
            "total_bytes": archive_bytes + part_bytes,
            "updated_at": max(built) if built else None,
            "hits": self._hits,
            "misses": self._misses,
        }


def _fmt_period(digits: str) -> str:
    try:
        return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8])).isoformat()
    except (ValueError, IndexError):
        return digits


_CACHE: ShareArchiveCache | None = None


def configure_cache(root: Path | str | None) -> ShareArchiveCache | None:
    """Point the process-wide cache at ``root`` (``None`` disables it)."""
    global _CACHE
    _CACHE = None if root is None else ShareArchiveCache(Path(root))
    if _CACHE is not None:
        logger.info("gpcw 股东缓存目录: %s", _CACHE.root)
    return _CACHE


def get_cache() -> ShareArchiveCache | None:
    return _CACHE
