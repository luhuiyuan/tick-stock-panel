"""扩展表快照历史归档 (概念/行业维度 PIT 快照)。

快照型扩展表 (mode=snapshot) 每次写入生效维度表时，把 (symbol, 维度字段)
按北京日期落一份到 ``ext_data/<config_id>/history/date=YYYY-MM-DD/part.parquet``。
同日覆盖写、幂等；只保留原始归属串，解析口径变化时历史可重算。

读取侧:
  - ``/api/ext-data/{id}/history`` 返回可用历史日期列表；
  - ``/api/ext-data/{id}/rows?date=YYYY-MM-DD`` 读取指定日期快照；
  - RPS 行业相对因子通过 relative_strength.load_industry_archive 消费行业归档。
"""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)


def history_dir(data_dir, config_id: str) -> Path:
    return Path(data_dir) / "ext_data" / config_id / "history"


def history_path(data_dir, config_id: str, as_of: date) -> Path:
    return history_dir(data_dir, config_id) / f"date={as_of.isoformat()}" / "part.parquet"


def archive_snapshot(
    df: pl.DataFrame,
    data_dir,
    config_id: str,
    field: str,
    as_of: date,
) -> int:
    """把本次快照的 (symbol, field) 归档到 history/date=as_of (同日覆盖, 幂等)。

    失败由调用方决定是否阻断；本函数不吞异常。返回写入行数。
    """
    if "symbol" not in df.columns or field not in df.columns or df.is_empty():
        return 0
    out = (
        df.select(pl.col("symbol").cast(pl.Utf8), pl.col(field).cast(pl.Utf8))
        .filter(pl.col("symbol").is_not_null() & pl.col(field).is_not_null())
        .unique(subset=["symbol"], keep="last")
    )
    if out.is_empty():
        return 0
    from app.services.fs_utils import atomic_write_parquet

    target = history_path(data_dir, config_id, as_of)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_parquet(out, target)
    logger.info("维度快照归档: %s (%d 行)", target, out.height)
    return out.height


def list_history_dates(data_dir, config_id: str) -> list[str]:
    """返回该表已有历史快照日期列表 (YYYY-MM-DD, 倒序)。"""
    base = history_dir(data_dir, config_id)
    if not base.is_dir():
        return []
    dates: list[str] = []
    for child in base.iterdir():
        if not child.is_dir() or not child.name.startswith("date="):
            continue
        if not (child / "part.parquet").is_file():
            continue
        raw = child.name[5:]
        try:
            date.fromisoformat(raw)
        except ValueError:
            continue
        dates.append(raw)
    dates.sort(reverse=True)
    return dates


def load_history_snapshot(data_dir, config_id: str, as_of: str | date) -> pl.DataFrame | None:
    """读取指定日期的历史快照；不存在返回 None。"""
    day = as_of if isinstance(as_of, date) else date.fromisoformat(as_of)
    path = history_path(data_dir, config_id, day)
    if not path.is_file():
        return None
    return pl.read_parquet(path, glob=False)
