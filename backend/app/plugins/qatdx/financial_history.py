"""Official TDX historical archives. No network access occurs at import time."""
from __future__ import annotations

import hashlib
import logging
import re
import time
from datetime import date
from urllib.request import urlopen

import polars as pl

from .share_history import parse_financial_shares

logger = logging.getLogger(__name__)
_BASE = "http://down.tdx.com.cn:8001/tdxfin/"
_MAX_DOWNLOAD = 64 * 1024 * 1024
_BUDGET_SECONDS = 25 * 60


def _download(url: str, deadline: float, limit: int = _MAX_DOWNLOAD) -> bytes:
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("TDX historical shares exceeded the synchronization deadline")
        try:
            with urlopen(url, timeout=min(15, remaining)) as response:
                if not response.geturl().startswith(_BASE):
                    raise ValueError("TDX archive redirected outside the official directory")
                chunks = []
                size = 0
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("TDX financial download deadline exceeded")
                    chunk = response.read(min(64 * 1024, limit + 1 - size))
                    if not chunk:
                        return b"".join(chunks)
                    size += len(chunk)
                    if size > limit:
                        raise ValueError("TDX financial download exceeds size limit")
                    chunks.append(chunk)
        except (OSError, TimeoutError):
            if attempt == 1:
                raise
    raise RuntimeError("TDX download did not complete")


def fetch_history(symbols: list[str], *, latest_only: bool = False) -> pl.DataFrame:
    """Serial full-catalog read; any archive failure aborts publication.

    gpcw 238/239 are interpreted as shares (not xdxr's 万股). Real-data unit
    and first-announcement/revision semantics still require domestic acceptance.
    Provenance travels with records so the single Parquet publish is atomic.

    When a :mod:`archive_cache` is configured the catalog is materialised once
    per report period and every later call is a local filtered read, so a
    300-symbol batch no longer re-downloads the whole 1988→now history.
    """
    if not symbols:
        return pl.DataFrame()
    from .archive_cache import get_cache

    cache = get_cache()
    if cache is not None:
        return cache.read(list(symbols), latest_only=latest_only)

    deadline = time.monotonic() + _BUDGET_SECONDS
    catalog = _download(_BASE + "gpcw.txt", deadline, 2 * 1024 * 1024)
    catalog_sha = hashlib.sha256(catalog).hexdigest()
    entries: dict[str, tuple[str, int]] = {}
    for line in catalog.decode("utf-8-sig").splitlines():
        if not line.strip():
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 3 or not re.fullmatch(r"gpcw\d{8}\.zip", parts[0]):
            raise ValueError("Unexpected TDX financial catalog entry")
        name, md5, size_text = parts
        size = int(size_text)
        if not re.fullmatch(r"[0-9a-fA-F]{32}", md5) or not 0 < size <= _MAX_DOWNLOAD:
            raise ValueError(f"Invalid TDX catalog checksum or size: {name}")
        if name in entries:
            raise ValueError(f"Duplicate TDX catalog entry: {name}")
        entries[name] = (md5.lower(), size)
    if not entries:
        raise ValueError("Empty TDX financial catalog")
    frames = []
    for name, (expected_md5, size) in sorted(entries.items()):
        payload = _download(_BASE + name, deadline, size)
        if len(payload) != size or hashlib.md5(payload, usedforsecurity=False).hexdigest() != expected_md5:
            raise ValueError(f"TDX archive size/checksum mismatch: {name}")
        rows = parse_financial_shares(payload, symbols=symbols, raw_share_unit="shares")
        report = date(int(name[4:8]), int(name[8:10]), int(name[10:12]))
        if any(row["period_end"] != report for row in rows):
            raise ValueError(f"TDX archive report period mismatch: {name}")
        usable = [row for row in rows if row["announce_date"] is not None
                  and row["announce_date"] >= row["period_end"]
                  and row["total_shares"] is not None and row["float_shares"] is not None
                  and row["total_shares"] >= row["float_shares"]]
        logger.info("qatdx shares %s: accepted=%d rejected=%d", name, len(usable), len(rows) - len(usable))
        if usable:
            frames.append(pl.DataFrame(usable).with_columns(
                pl.lit("qatdx").alias("source"),
                pl.lit(_BASE + name).alias("source_url"),
                pl.lit(hashlib.sha256(payload).hexdigest()).alias("source_sha256"),
                pl.lit(expected_md5).alias("source_md5"),
                pl.lit(catalog_sha).alias("catalog_sha256"),
                pl.lit("shares").alias("source_share_unit"),
            ))
    if not frames:
        raise ValueError("TDX catalog supplied no usable historical share records")
    result = pl.concat(frames).sort(["symbol", "period_end", "announce_date"])
    missing = set(symbols) - set(result["symbol"].to_list())
    if missing:
        logger.warning("qatdx historical shares: %d requested symbols have no usable history", len(missing))
    if latest_only:
        result = result.unique(subset=["symbol"], keep="last")
    return result
