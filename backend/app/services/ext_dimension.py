"""扩展数据维度 (概念 / 行业) 数据源统一解析与读取。

全站「概念/行业」维度只认一张生效表: 不再由各消费方遍历全部扩展表并合并。
解析顺序:
  1. 用户显式指定 (preferences.json: ext_dimension_sources[kind]) 且该表存在、
     含对应维度字段 → 选它 (即使暂无数据, 保持用户意图); 失效则回退 auto。
  2. auto: 内置预设按 DEFAULT_PRIORITY 顺序 (QAtdx 通达信优先, 同花顺兜底),
     取第一张有数据的; 都没数据取第一张存在的。
  3. 预设都不存在时, 从含维度字段的自定义表按 updated_at 倒序取第一张有数据的
     (都没数据取第一张)。
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import polars as pl

from app.services.ext_data import ExtConfig, ExtConfigStore

logger = logging.getLogger(__name__)

DIMENSION_KINDS: tuple[str, ...] = ("concept", "industry")
DEFAULT_PRIORITY: dict[str, tuple[str, ...]] = {
    "concept": ("ext_gn_tdx", "ext_gn_ths"),
    "industry": ("ext_hy_tdx", "ext_hy_ths"),
}
_PREF_KEY = "ext_dimension_sources"

_DIMENSION_SEP = re.compile(r"[、,，;；|/\s]+")


# ---------------------------------------------------------------------------
# 维度字段 / 读取工具 (看板、轮动、监控共用同一口径)
# ---------------------------------------------------------------------------

def dimension_field(config: ExtConfig, kind: str) -> str | None:
    """识别配置中承载概念/行业维度的字段名; 无匹配返回 None。"""
    candidates = ["概念", "concept", "theme"] if kind == "concept" else ["行业", "industry", "sector"]
    for candidate in candidates:
        needle = candidate.lower()
        for field in config.fields:
            haystack = f"{field.name} {field.label}".lower()
            if needle in haystack:
                return field.name
    return None


def ext_files(data_dir, config: ExtConfig) -> list[str]:
    base = Path(data_dir) / "ext_data" / config.id
    if config.mode == "timeseries":
        root = base / "timeseries"
        return [str(p) for p in sorted(root.rglob("*.parquet")) if p.is_file()]
    return [str(p) for p in sorted(base.glob("*.parquet")) if p.is_file()]


# (文件集+mtime 签名, 维度字段) → 解析结果缓存
_EXT_ROWS_CACHE: dict[tuple, list[dict]] = {}
_EXT_ROWS_CACHE_MAX = 64


def read_ext_rows(data_dir, config: ExtConfig, dimension_field: str) -> list[dict]:
    files = ext_files(data_dir, config)
    if not files:
        return []
    try:
        sig = (
            tuple((f, os.stat(f).st_mtime_ns) for f in files),
            config.mode,
            json.dumps(config.symbol_map, sort_keys=True, default=str),
            json.dumps(config.code_map, sort_keys=True, default=str),
            dimension_field,
        )
    except OSError:
        sig = None
    if sig is not None:
        cached = _EXT_ROWS_CACHE.get(sig)
        if cached is not None:
            return copy.deepcopy(cached)
    try:
        df = pl.read_parquet(files, glob=False, hive_partitioning=True)
    except TypeError:
        try:
            df = pl.read_parquet(files, glob=False)
        except Exception:  # noqa: BLE001
            return []
    except Exception:  # noqa: BLE001
        return []
    if df.is_empty() or dimension_field not in df.columns:
        return []

    if config.mode == "timeseries" and "date" in df.columns:
        latest = df.get_column("date").max()
        if latest is not None:
            df = df.filter(pl.col("date") == latest)

    symbol_cols = ["symbol", "code", "股票代码", "代码"]
    for mapping in (config.symbol_map, config.code_map):
        if isinstance(mapping, dict) and mapping.get("type") == "mapped" and mapping.get("col"):
            symbol_cols.append(str(mapping["col"]))
    cols = []
    for col in [dimension_field, *symbol_cols]:
        if col in df.columns and col not in cols:
            cols.append(col)
    rows = df.select(cols).to_dicts()
    if sig is not None:
        if len(_EXT_ROWS_CACHE) >= _EXT_ROWS_CACHE_MAX:
            _EXT_ROWS_CACHE.clear()
        _EXT_ROWS_CACHE[sig] = rows
    return copy.deepcopy(rows)


def dimension_values(raw: Any) -> list[str]:
    if raw is None:
        return []
    return [
        v.strip()
        for v in _DIMENSION_SEP.split(str(raw).strip())
        if v.strip() and v.strip().casefold() not in {"nan", "none", "null"}
    ]


def symbol_keys(row: dict, config: ExtConfig) -> list[str]:
    fields = ["symbol", "code", "股票代码", "代码"]
    for mapping in (config.symbol_map, config.code_map):
        if isinstance(mapping, dict) and mapping.get("type") == "mapped" and mapping.get("col"):
            fields.append(str(mapping["col"]))

    keys: list[str] = []
    for field in fields:
        raw = row.get(field)
        if raw is None:
            continue
        text = str(raw).strip().upper()
        if not text:
            continue
        keys.append(text)
        if "." in text:
            keys.append(text.split(".", 1)[0])
    return keys


# ---------------------------------------------------------------------------
# 偏好读取 (直接读 <data_dir>/user_data/preferences.json, 支持临时数据目录)
# ---------------------------------------------------------------------------

_PREF_CACHE: dict[str, tuple[tuple[int, int], dict[str, str]]] = {}


def _prefs_path(data_dir) -> Path:
    return Path(data_dir) / "user_data" / "preferences.json"


def load_dimension_preferences(data_dir) -> dict[str, str]:
    """读取各维度的数据源偏好: {"concept": "auto"|<id>, "industry": ...}。"""
    path = _prefs_path(data_dir)
    try:
        st = path.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {kind: "auto" for kind in DIMENSION_KINDS}
    cached = _PREF_CACHE.get(str(path))
    if cached is not None and cached[0] == sig:
        return dict(cached[1])
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raw = {}
    values = raw.get(_PREF_KEY) if isinstance(raw, dict) else None
    result: dict[str, str] = {}
    for kind in DIMENSION_KINDS:
        value = values.get(kind) if isinstance(values, dict) else None
        result[kind] = value.strip() if isinstance(value, str) and value.strip() else "auto"
    _PREF_CACHE[str(path)] = (sig, result)
    return dict(result)


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DimensionSource:
    config: ExtConfig
    field: str
    kind: str
    reason: str  # explicit | auto
    has_data: bool


_HAS_DATA_CACHE: dict[tuple, bool] = {}


def _has_data(data_dir, config: ExtConfig, field: str) -> bool:
    """该表是否有可用数据 (按文件签名缓存, 避免每次解析都深拷贝行数据)。"""
    files = ext_files(data_dir, config)
    if not files:
        return False
    try:
        sig = (str(data_dir), config.id, field, tuple((f, os.stat(f).st_mtime_ns) for f in files))
    except OSError:
        return bool(read_ext_rows(data_dir, config, field))
    hit = _HAS_DATA_CACHE.get(sig)
    if hit is not None:
        return hit
    value = bool(read_ext_rows(data_dir, config, field))
    if len(_HAS_DATA_CACHE) >= 256:
        _HAS_DATA_CACHE.clear()
    _HAS_DATA_CACHE[sig] = value
    return value


def _ordered_candidates(
    configs: dict[str, ExtConfig],
    kind: str,
) -> list[tuple[ExtConfig, str]]:
    ordered: list[tuple[ExtConfig, str]] = []
    seen: set[str] = set()
    for cid in DEFAULT_PRIORITY.get(kind, ()):
        cfg = configs.get(cid)
        if cfg is None:
            continue
        field = dimension_field(cfg, kind)
        if field:
            ordered.append((cfg, field))
            seen.add(cid)
    rest = [
        cfg for cid, cfg in configs.items()
        if cid not in seen and dimension_field(cfg, kind)
    ]
    rest.sort(key=lambda c: str(getattr(c, "updated_at", "") or ""), reverse=True)
    for cfg in rest:
        ordered.append((cfg, dimension_field(cfg, kind) or ""))
    return ordered


def resolve_dimension_source(
    data_dir,
    kind: str,
    *,
    extra_config: ExtConfig | None = None,
) -> DimensionSource | None:
    """解析当前生效的概念/行业数据源 (唯一一张表)。"""
    if kind not in DIMENSION_KINDS:
        raise ValueError(f"未知维度: {kind}")
    configs = {c.id: c for c in ExtConfigStore(data_dir).load_all()}
    if extra_config is not None:
        configs[extra_config.id] = extra_config

    prefs = load_dimension_preferences(data_dir)
    explicit = prefs.get(kind, "auto")
    if explicit and explicit != "auto":
        cfg = configs.get(explicit)
        field = dimension_field(cfg, kind) if cfg is not None else None
        if cfg is not None and field:
            return DimensionSource(
                config=cfg, field=field, kind=kind, reason="explicit",
                has_data=_has_data(data_dir, cfg, field),
            )
        logger.warning(
            "维度数据源偏好 %s=%s 不可用 (表不存在或缺少%s字段), 回退自动选择",
            kind, explicit, "概念" if kind == "concept" else "行业",
        )

    ordered = _ordered_candidates(configs, kind)
    if not ordered:
        return None
    for cfg, field in ordered:
        if _has_data(data_dir, cfg, field):
            return DimensionSource(
                config=cfg, field=field, kind=kind, reason="auto", has_data=True,
            )
    cfg, field = ordered[0]
    return DimensionSource(
        config=cfg, field=field, kind=kind, reason="auto", has_data=False,
    )


def load_dimension_rows(data_dir, source: DimensionSource) -> list[dict]:
    return read_ext_rows(data_dir, source.config, source.field)


def latest_sync_date(config: ExtConfig, data_dir) -> str | None:
    """扩展表最新同步时间 (北京墙钟字符串), 与 ext-data 列表展示口径一致。"""
    from app.market_time import CN_TZ

    base = Path(data_dir) / "ext_data" / config.id
    if config.mode == "snapshot":
        path = base / "part.parquet"
        if not path.exists():
            return None
        return datetime.fromtimestamp(path.stat().st_mtime, tz=CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    root = base / "timeseries"
    if not root.exists():
        return None
    latest_ts = 0.0
    for d in root.iterdir():
        if not (d.is_dir() and d.name.startswith("date=")):
            continue
        for f in d.glob("*.parquet"):
            try:
                latest_ts = max(latest_ts, f.stat().st_mtime)
            except OSError:
                continue
    if latest_ts <= 0:
        return None
    return datetime.fromtimestamp(latest_ts, tz=CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def list_dimension_candidates(data_dir, kind: str) -> list[dict]:
    """含该维度字段的候选扩展表 (预设优先, 其余按 updated_at 倒序)。"""
    if kind not in DIMENSION_KINDS:
        raise ValueError(f"未知维度: {kind}")
    configs = {c.id: c for c in ExtConfigStore(data_dir).load_all()}
    priority = {cid: idx for idx, cid in enumerate(DEFAULT_PRIORITY.get(kind, ()))}
    items: list[dict] = []
    for cfg in configs.values():
        field = dimension_field(cfg, kind)
        if not field:
            continue
        has_data = _has_data(data_dir, cfg, field)
        items.append({
            "id": cfg.id,
            "label": cfg.label,
            "description": cfg.description,
            "field": field,
            "has_data": has_data,
            "latest_sync_date": latest_sync_date(cfg, data_dir),
            "preset": cfg.id in priority,
            "_updated_at": str(getattr(cfg, "updated_at", "") or ""),
        })
    items.sort(key=lambda item: (
        0 if item["preset"] else 1,
        priority.get(item["id"], 999),
        item["_updated_at"],
    ), reverse=False)
    # 自定义表按 updated_at 倒序 (预设组内保持优先级顺序)
    preset_items = [i for i in items if i["preset"]]
    custom_items = sorted(
        (i for i in items if not i["preset"]),
        key=lambda item: item["_updated_at"], reverse=True,
    )
    merged = preset_items + custom_items
    for item in merged:
        item.pop("_updated_at", None)
    return merged


def describe_dimension_sources(data_dir) -> dict:
    """供 API / 前端展示: 当前选择、解析结果、候选列表与告警。"""
    prefs = load_dimension_preferences(data_dir)
    result: dict[str, dict] = {}
    for kind in DIMENSION_KINDS:
        selected = prefs.get(kind, "auto")
        candidates = list_dimension_candidates(data_dir, kind)
        source = resolve_dimension_source(data_dir, kind)
        warning: str | None = None
        if selected != "auto":
            matched = next((c for c in candidates if c["id"] == selected), None)
            if matched is None:
                warning = "已指定的数据源不可用（表已删除或缺少维度字段），已回退自动选择"
            elif not matched["has_data"]:
                warning = "已指定的数据源暂无数据，请先拉取或切换数据源"
        result[kind] = {
            "kind": kind,
            "selected": selected,
            "resolved": None if source is None else {
                "id": source.config.id,
                "label": source.config.label,
                "field": source.field,
                "reason": source.reason,
                "has_data": source.has_data,
                "latest_sync_date": latest_sync_date(source.config, data_dir),
            },
            "candidates": candidates,
            "warning": warning,
        }
    return result


def clear_dimension_cache() -> None:
    """清本模块的行缓存、数据存在性缓存与偏好缓存。"""
    _EXT_ROWS_CACHE.clear()
    _HAS_DATA_CACHE.clear()
    _PREF_CACHE.clear()
