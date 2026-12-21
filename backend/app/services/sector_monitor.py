"""板块监控目标目录与实时聚合快照。"""
from __future__ import annotations

import hashlib
import logging
import math
import re
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

import polars as pl

from app.services import preferences
from app.services.ext_data import ExtConfig
from app.services.ext_dimension import (
    load_dimension_preferences,
    resolve_dimension_source,
)
from app.services.index_const import CORE_INDEX_NAMES as CORE_INDICES

logger = logging.getLogger(__name__)
SECTOR_KINDS = {"index", "concept", "industry"}
_VALUE_SEP = re.compile(r"[\u3001,\uff0c;\uff1b|]+")
_NULL_VALUES = {"nan", "none", "null", "<na>", "n/a", "-"}
_HISTORY_SECONDS = 31 * 60
_WINDOW_TOLERANCE_SECONDS = 90


def _finite(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _dimension_kind(field_name: str, field_label: str) -> str | None:
    text = f"{field_name} {field_label}".lower()
    if any(word in text for word in ("概念", "题材", "concept", "theme")):
        return "concept"
    if any(word in text for word in ("行业", "申万", "中信", "industry", "sector")):
        return "industry"
    return None


def _target_key(kind: str, value: str, level: int | None) -> str:
    """板块监控目标 key — 与数据源无关 (kind + value + level)。

    同一概念/行业在切换数据源 (如 ext_gn_ths ↔ ext_gn_tdx) 后 key 保持不变,
    已配置的监控规则不会因切源失效。
    """
    raw = f"{kind}\0{level or 0}\0{value}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return f"{kind}:{digest}"


def migrate_rule_target_keys(rules: list[dict]) -> tuple[list[dict], list[str]]:
    """旧版 key (含 source_id/field) → 数据源无关 key 的一次性迁移。

    旧 target 自带 kind/value/level, 直接重算 key; 缺 value/level 的极老目标保持原样
    (由 missing_target_keys 提示用户重选)。返回 (新规则列表, 改动规则 id 列表)。
    """
    changed_ids: list[str] = []
    out: list[dict] = []
    for rule in rules:
        targets = rule.get("sector_targets")
        if rule.get("type") != "sector" or not isinstance(targets, list) or not targets:
            out.append(rule)
            continue
        changed = False
        new_targets: list[dict] = []
        for target in targets:
            if not isinstance(target, dict):
                new_targets.append(target)
                continue
            kind = target.get("kind")
            value = target.get("value")
            if kind in ("concept", "industry") and isinstance(value, str) and value.strip():
                new_key = _target_key(kind, value, target.get("level"))
                if new_key != target.get("key"):
                    target = {**target, "key": new_key}
                    changed = True
            new_targets.append(target)
        if changed:
            rule = {**rule, "sector_targets": new_targets}
            changed_ids.append(str(rule.get("id") or ""))
        out.append(rule)
    return out, changed_ids


def migrate_saved_rules(data_dir) -> tuple[list[dict], int]:
    """加载监控规则并迁移旧版板块 target key, 有改动则逐条落盘。

    启动 (lifespan) 与配置备份恢复共用: 恢复旧备份后无需重启即可匹配新目录。
    返回 (迁移后的规则列表, 改动规则数)。
    """
    from app.strategy import monitor_rules as mr_store

    rules = mr_store.load_all(data_dir)
    rules, migrated_ids = migrate_rule_target_keys(rules)
    if migrated_ids:
        changed = set(migrated_ids)
        for rule in rules:
            if str(rule.get("id") or "") in changed:
                try:
                    mr_store.save_one(data_dir, rule)
                except Exception as e:  # noqa: BLE001 — 单条落盘失败不阻断其余规则
                    logger.warning(
                        "sector target key migration save failed %s: %s", rule.get("id"), e
                    )
    return rules, len(migrated_ids)


class SectorMonitorService:
    """缓存板块成员关系, 并按启用规则构建轻量实时快照。"""

    def __init__(self, repo) -> None:
        self._repo = repo
        self._data_dir: Path = repo.store.data_dir
        self._catalog_signature: tuple[Any, ...] | None = None
        # 目录三元组以单一 _view 属性整体发布 (GIL 下原子): 读方一次属性读取
        # 即拿到配套的 (catalog, targets_by_key, members_by_key), 不会出现
        # 分离字段交错下的混合视图。
        self._view: tuple[
            dict[str, list[dict]], dict[str, dict], dict[str, set[str]],
        ] = ({kind: [] for kind in SECTOR_KINDS}, {}, {})
        self._history: dict[str, deque[tuple[float, float]]] = {}
        self._history_day: str | None = None
        # 目录重建提交锁: API 线程与行情轮询线程并发 _ensure_catalog 时,
        # 构建在锁外, 提交 (签名+快照) 在锁内整组完成, 防止同签名双写交错。
        self._catalog_lock = threading.Lock()

    def list_targets(self) -> dict[str, list[dict]]:
        self._ensure_catalog()
        catalog, _, _ = self._view
        return {kind: [dict(item) for item in catalog[kind]] for kind in catalog}

    def missing_target_keys(self, targets: list[dict]) -> list[str]:
        self._ensure_catalog()
        _, targets_by_key, _ = self._view
        return [str(target.get("key") or "") for target in targets if target.get("key") not in targets_by_key]

    def unavailable_target_keys(self, targets: list[dict]) -> list[str]:
        self._ensure_catalog()
        _, targets_by_key, _ = self._view
        return [
            str(target.get("key") or "")
            for target in targets
            if target.get("key") in targets_by_key
            and not targets_by_key[target["key"]].get("available", True)
        ]

    def build_snapshots(
        self,
        stock_df: pl.DataFrame,
        index_df: pl.DataFrame,
        targets: list[dict],
        windows: set[int],
        *,
        now: float,
    ) -> dict[str, dict]:
        if not targets:
            return {}
        self._ensure_catalog()
        self._reset_history_for_day(now)

        stock_rows = self._row_map(stock_df, index_values_are_percent=False)
        index_rows = self._row_map(index_df, index_values_are_percent=True)
        snapshots: dict[str, dict] = {}

        _, targets_by_key, _ = self._view
        for raw_target in targets:
            key = str(raw_target.get("key") or "")
            target = targets_by_key.get(key)
            if not target:
                continue
            if target["kind"] == "index":
                snapshot = self._index_snapshot(target, index_rows)
            else:
                snapshot = self._dimension_snapshot(target, stock_rows)
            if snapshot is None:
                continue

            change_pct = snapshot.get("change_pct")
            history = self._history.setdefault(key, deque())
            if snapshot["valid"] and change_pct is not None:
                history.append((now, float(change_pct)))
                while history and history[0][0] < now - _HISTORY_SECONDS:
                    history.popleft()

            snapshot["window_changes"] = {
                window: self._window_change(history, now, window, change_pct)
                for window in windows
            }
            snapshots[key] = snapshot
        return snapshots

    def _ensure_catalog(self) -> None:
        signature = self._data_signature()
        if signature == self._catalog_signature:
            return
        catalog = {kind: [] for kind in SECTOR_KINDS}
        targets_by_key: dict[str, dict] = {}
        members_by_key: dict[str, set[str]] = {}

        index_names = dict(CORE_INDICES)
        try:
            indices = self._repo.get_index_instruments()
            if not indices.is_empty() and "symbol" in indices.columns:
                for row in indices.to_dicts():
                    if row.get("asset_type") == "etf":
                        continue
                    symbol = str(row.get("symbol") or "").strip().upper()
                    if symbol:
                        index_names[symbol] = str(row.get("name") or symbol)
        except Exception:
            pass

        # 指数标的恒可实时监控: quote_service 对核心四只 + 启用规则标的显式拉取
        for symbol, name in sorted(index_names.items()):
            target = {
                "key": f"index:{symbol}",
                "kind": "index",
                "name": name,
                "symbol": symbol,
                "available": True,
                "member_count": 1,
            }
            catalog["index"].append(target)
            targets_by_key[target["key"]] = target
        catalog["index"].sort(key=lambda item: (not item["available"], item["symbol"]))

        # 概念/行业各只取当前生效的一张表 (ext_dimension 统一解析), 不再遍历合并
        for kind in ("concept", "industry"):
            source = resolve_dimension_source(self._data_dir, kind)
            if source is None:
                continue
            config, field_name = source.config, source.field
            df = self._read_ext_dataframe(config)
            if df.is_empty() or field_name not in df.columns:
                continue
            symbol_col = self._symbol_column(config, df)
            if not symbol_col:
                continue
            for row in df.select([symbol_col, field_name]).iter_rows(named=True):
                symbol = str(row.get(symbol_col) or "").strip().upper()
                if not symbol:
                    continue
                for raw_value in self._dimension_values(row.get(field_name)):
                    paths = self._industry_paths(raw_value) if kind == "industry" else [(raw_value, None, raw_value)]
                    for value, level, name in paths:
                        key = _target_key(kind, value, level)
                        members_by_key.setdefault(key, set()).add(symbol)
                        if key not in targets_by_key:
                            target = {
                                "key": key,
                                "kind": kind,
                                "name": name,
                                "source_id": config.id,
                                "field": field_name,
                                "source_field": f"{config.id}.{field_name}",
                                "value": value,
                                "level": level,
                                "available": True,
                            }
                            targets_by_key[key] = target
                            catalog[kind].append(target)

        for kind in ("concept", "industry"):
            for target in catalog[kind]:
                target["member_count"] = len(members_by_key.get(target["key"], set()))
            catalog[kind].sort(key=lambda item: (item.get("level") or 0, item["name"], item["value"]))

        with self._catalog_lock:
            if self._catalog_signature == signature:
                return  # 另一线程已用同一签名完成重建
            self._catalog_signature = signature
            self._view = (catalog, targets_by_key, members_by_key)
            self._history.clear()

    def invalidate_catalog(self) -> None:
        """强制下一次访问重建目录 (切换维度数据源后调用)。"""
        self._catalog_signature = None

    def _data_signature(self) -> tuple[Any, ...]:
        # 偏好变化 (切换数据源) 或生效表数据变化都触发目录重建
        prefs = load_dimension_preferences(self._data_dir)
        entries: list[Any] = [
            ("prefs", prefs.get("concept", "auto"), prefs.get("industry", "auto")),
        ]
        base = self._data_dir / "ext_data"
        for kind in ("concept", "industry"):
            source = resolve_dimension_source(self._data_dir, kind)
            if source is None:
                continue
            config_dir = base / source.config.id
            # 只认当前快照/时序分区, 不把 history 归档算进目录签名
            paths: list[Path] = [config_dir / "config.json"]
            if source.config.mode == "timeseries":
                paths.extend((config_dir / "timeseries").rglob("*.parquet"))
            else:
                paths.extend(config_dir.glob("*.parquet"))
            for path in sorted(paths):
                if path.is_file():
                    st = path.stat()
                    entries.append((str(path), st.st_mtime_ns, st.st_size))
        return tuple(entries)

    def _read_ext_dataframe(self, config: ExtConfig) -> pl.DataFrame:
        base = self._data_dir / "ext_data" / config.id
        if config.mode == "timeseries":
            files = sorted((base / "timeseries").rglob("*.parquet"))
            files = files[-1:] if files else []
        else:
            files = sorted(base.glob("*.parquet"))
        if not files:
            return pl.DataFrame()
        try:
            return pl.read_parquet(files, glob=False)
        except Exception as e:  # noqa: BLE001
            # fail-visible: ext parquet 损坏会让板块成员静默消失、sector 规则
            # 无声停摆, 不留痕则排障无线索
            logger.warning("ext 数据读取失败 (板块成员将被跳过): %s %s", config.id, e)
            return pl.DataFrame()

    @staticmethod
    def _symbol_column(config: ExtConfig, df: pl.DataFrame) -> str | None:
        candidates = ["symbol", "code", "股票代码", "代码"]
        for mapping in (config.symbol_map, config.code_map):
            if isinstance(mapping, dict) and mapping.get("type") == "mapped":
                candidates.append(str(mapping.get("col") or ""))
        return next((column for column in candidates if column in df.columns), None)

    @staticmethod
    def _dimension_values(raw: Any) -> list[str]:
        if raw is None:
            return []
        return [
            value.strip()
            for value in _VALUE_SEP.split(str(raw))
            if value.strip() and value.strip().casefold() not in _NULL_VALUES
        ]

    @staticmethod
    def _industry_paths(raw: str) -> list[tuple[str, int, str]]:
        parts = [part.strip() for part in raw.split("-") if part.strip()]
        if not parts:
            return []
        return [
            ("-".join(parts[:level]), level, " / ".join(parts[:level]))
            for level in range(1, len(parts) + 1)
        ]

    @staticmethod
    def _row_map(df: pl.DataFrame, *, index_values_are_percent: bool) -> dict[str, dict]:
        if df.is_empty() or "symbol" not in df.columns:
            return {}
        rows: dict[str, dict] = {}
        for row in df.to_dicts():
            symbol = str(row.get("symbol") or "").strip().upper()
            if not symbol:
                continue
            change_pct = _finite(row.get("change_pct"))
            if change_pct is not None and index_values_are_percent:
                change_pct /= 100
            rows[symbol] = {**row, "change_pct": change_pct}
        return rows

    @staticmethod
    def _index_snapshot(target: dict, index_rows: dict[str, dict]) -> dict | None:
        row = index_rows.get(str(target.get("symbol") or "").upper())
        if not row or row.get("change_pct") is None:
            return None
        return {
            **target,
            "valid": True,
            "change_pct": row["change_pct"],
            "price": _finite(row.get("close") or row.get("last_price")),
            "coverage_ratio": 1.0,
            "valid_count": 1,
            "total_count": 1,
            "up_count": int(row["change_pct"] > 0),
            "down_count": int(row["change_pct"] < 0),
            "leader": None,
        }

    def _dimension_snapshot(self, target: dict, stock_rows: dict[str, dict]) -> dict | None:
        _, _, members_by_key = self._view
        members = members_by_key.get(target["key"], set())
        if not members:
            return None
        valid_rows = [
            stock_rows[symbol]
            for symbol in members
            if symbol in stock_rows and stock_rows[symbol].get("change_pct") is not None
        ]
        total_count = len(members)
        valid_count = len(valid_rows)
        coverage_ratio = valid_count / total_count if total_count else 0.0
        valid = total_count >= 5 and coverage_ratio >= 0.8
        changes = [float(row["change_pct"]) for row in valid_rows]
        leader = max(valid_rows, key=lambda row: row["change_pct"]) if valid_rows else None
        return {
            **target,
            "valid": valid,
            "change_pct": sum(changes) / len(changes) if changes else None,
            "price": None,
            "coverage_ratio": coverage_ratio,
            "valid_count": valid_count,
            "total_count": total_count,
            "up_count": sum(value > 0 for value in changes),
            "down_count": sum(value < 0 for value in changes),
            "leader": {
                "symbol": leader.get("symbol"),
                "name": leader.get("name"),
                "change_pct": leader.get("change_pct"),
            } if leader else None,
        }

    @staticmethod
    def _window_change(
        history: deque[tuple[float, float]],
        now: float,
        window: int,
        current: float | None,
    ) -> float | None:
        if current is None:
            return None
        cutoff = now - window * 60
        for timestamp, previous in reversed(history):
            if timestamp <= cutoff:
                if timestamp < cutoff - _WINDOW_TOLERANCE_SECONDS:
                    return None
                return current - previous
        return None

    def _reset_history_for_day(self, now: float) -> None:
        day = datetime.fromtimestamp(now).date().isoformat()
        if self._history_day == day:
            return
        self._history_day = day
        self._history.clear()
