"""过滤规则分块流式读取：每次只构造约 200 个交易日的特征块，控制 4GB 环境峰值内存。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.rulebook.data import add_forward_returns, build_features, load_adj_factors, load_raw_daily

logger = logging.getLogger(__name__)

CHUNK_TRADING_DAYS = 200
WARMUP_CALENDAR_DAYS = 280   # 覆盖 60 日均线 + 最长 60 日条件偏移
FWD_CALENDAR_DAYS = 45       # 覆盖最长 20 日前向收益及节假日


def list_trading_dates(data_dir: Path) -> list[date]:
    root = Path(data_dir) / "kline_daily"
    try:
        with os.scandir(root) as it:
            names = sorted(e.name for e in it if e.name.startswith("date=") and e.is_dir())
    except OSError:
        return []
    out: list[date] = []
    for name in names:
        try:
            out.append(date.fromisoformat(name[len("date="):]))
        except ValueError:
            continue
    return out


def iter_feature_chunks(
    data_dir: Path,
    needed_fields: set[str],
    dates: list[date],
    *,
    horizons: list[int] | None = None,
    chunk_days: int = CHUNK_TRADING_DAYS,
):
    """按交易日分块 yield (chunk_start, chunk_end, features_df)。"""
    if not dates:
        return
    horizons = horizons or [1, 5, 10, 20]
    needed = set(needed_fields) | {"avg_amount_5d", "is_tradable"}
    adj = load_adj_factors(data_dir)
    for i in range(0, len(dates), chunk_days):
        chunk_dates = dates[i:i + chunk_days]
        c_start, c_end = chunk_dates[0], chunk_dates[-1]
        raw_start = c_start - timedelta(days=WARMUP_CALENDAR_DAYS)
        raw_end = c_end + timedelta(days=FWD_CALENDAR_DAYS)
        raw = load_raw_daily(data_dir, start=raw_start, end=raw_end)
        if raw.is_empty():
            continue
        try:
            feats = build_features(raw, needed, adj, compact=True)
            del raw
            feats = add_forward_returns(feats, horizons)
            drop_cols = [
                c for c in ("next_open", "next_raw_open", "next_one_word_limit_up", "next_limit_up_price")
                if c in feats.columns
            ]
            if drop_cols:
                feats = feats.drop(drop_cols)
            feats = feats.filter((pl.col("date") >= c_start) & (pl.col("date") <= c_end))
            yield c_start, c_end, feats
        except Exception:
            logger.exception("rulebook feature chunk %s~%s failed", c_start, c_end)
            continue


def data_version_for_range(data_dir: Path, start: date | None, end: date | None) -> dict:
    """评估输入数据版本摘要（范围、交易日数、复权因子与最近文件签名）。"""
    dates = [d for d in list_trading_dates(data_dir) if (start is None or d >= start) and (end is None or d <= end)]
    adj_dir = Path(data_dir) / "adj_factor"
    try:
        adj_files = sorted(p for p in adj_dir.glob("*.parquet") if p.is_file())
    except OSError:
        adj_files = []
    sig_parts: list[str] = []
    for p in [*adj_files[-2:]]:
        try:
            st = p.stat()
            sig_parts.append(f"{p.name}:{st.st_size}:{st.st_mtime_ns}")
        except OSError:
            continue
    if dates:
        last_part = Path(data_dir) / "kline_daily" / f"date={dates[-1].isoformat()}" / "part.parquet"
        try:
            st = last_part.stat()
            sig_parts.append(f"{last_part.name}:{st.st_size}:{st.st_mtime_ns}")
        except OSError:
            pass
    summary = {
        "data_start": dates[0].isoformat() if dates else None,
        "data_end": dates[-1].isoformat() if dates else None,
        "trading_days": len(dates),
        "adjustment_factors": len(adj_files),
        "file_signature": "|".join(sig_parts),
    }
    raw = json.dumps(summary, sort_keys=True, ensure_ascii=False)
    summary["digest"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return summary