"""通达信板块成分扩展采集器 (QAtdx 数据源)。

把 QAtdx 插件的板块成分 (股票 → 板块名) 按 ``block_type`` 聚合为
「股票 → 所属概念(分号拼接)」快照行, 供 ``ext_gn_tdx`` 等扩展表按日拉取。
无需外部 API Key: 数据来自本地已安装的 QAtdx 内置插件。
"""
from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Mapping
from typing import Any, ClassVar

from app.extensions import (
    BACKEND_EXTENSION_API_VERSION,
    BackendExtensionRegistrar,
    ExtCollector,
    ExtCollectorContext,
    ExtCollectorResult,
)

logger = logging.getLogger(__name__)

EXTENSION_ID = "qatdx_blocks"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION

COLLECTOR_ID = "qatdx.blocks"

QATDX_BLOCKS_FIELDS: tuple[dict[str, str], ...] = (
    {"name": "symbol", "dtype": "string", "label": "标的代码"},
    {"name": "code", "dtype": "string", "label": "代码"},
    {"name": "股票代码", "dtype": "string", "label": "股票代码"},
    {"name": "股票简称", "dtype": "string", "label": "股票简称"},
    {"name": "所属概念", "dtype": "string", "label": "所属概念"},
)


def blocks_to_rows(
    frame: Any,
    name_map: Mapping[str, str] | None = None,
    block_type: str = "concept",
) -> list[dict[str, Any]]:
    """把 QAtdx 板块成分表聚合为每标的一行 (成员名按字典序分号拼接)。

    frame 需包含 ``symbol`` / ``block_name`` 列, 可选 ``block_type`` 列;
    ``block_type`` 非空时只保留该类型板块。无可用行时返回空列表。
    """
    if frame is None or getattr(frame, "height", 0) == 0:
        return []
    columns = set(frame.columns)
    if "symbol" not in columns or "block_name" not in columns:
        return []
    symbols = frame["symbol"].to_list()
    names = frame["block_name"].to_list()
    kinds = (
        frame["block_type"].to_list()
        if "block_type" in columns
        else [block_type] * len(symbols)
    )
    grouped: dict[str, set[str]] = defaultdict(set)
    for sym, name, kind in zip(symbols, names, kinds):
        if block_type and str(kind or "") != block_type:
            continue
        sym_text = str(sym or "").strip().upper()
        name_text = str(name or "").strip()
        if not sym_text or not name_text:
            continue
        grouped[sym_text].add(name_text)
    lookup = name_map or {}
    rows: list[dict[str, Any]] = []
    for sym in sorted(grouped):
        code = sym.split(".", 1)[0]
        rows.append({
            "symbol": sym,
            "code": code,
            "股票代码": sym,
            "股票简称": str(lookup.get(sym) or lookup.get(code) or ""),
            "所属概念": ";".join(sorted(grouped[sym])),
        })
    return rows


class QatdxBlocksCollector(ExtCollector):
    """QAtdx 板块成分采集器 (默认取概念板块, 可按 block_type 参数复用)。"""

    label = "通达信板块成分 (QAtdx)"
    description = "通过 QAtdx 插件读取通达信板块文件, 按板块类型聚合为股票→所属概念"
    default_mode = "snapshot"
    default_fields = QATDX_BLOCKS_FIELDS
    params_schema: ClassVar[Mapping[str, Any]] = {
        "block_type": {
            "type": "string",
            "label": "板块类型 (concept/style/region/index)",
            "default": "concept",
        },
    }

    def collect(self, context: ExtCollectorContext) -> ExtCollectorResult:
        try:
            from app.data_providers import custom as custom_sources

            provider = custom_sources.get_provider("qatdx")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"QAtdx 数据源插件不可用: {exc}") from exc
        block_type = str(context.params.get("block_type") or "concept").strip() or "concept"
        try:
            frame = provider.get_blocks()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"QAtdx 板块数据获取失败: {exc}") from exc
        if frame is None or getattr(frame, "height", 0) == 0:
            raise RuntimeError("QAtdx 板块数据为空, 请检查 QAtdx 插件状态")

        name_map: Mapping[str, str] = {}
        if context.repository is not None and "symbol" in frame.columns:
            try:
                symbols = sorted({
                    str(sym or "").strip().upper()
                    for sym in frame["symbol"].to_list()
                    if sym
                })
                name_map = context.repository.get_name_map(symbols) or {}
            except Exception as exc:  # noqa: BLE001
                logger.warning("QAtdx 板块: 读取股票简称失败 (不影响成分): %s", exc)

        rows = blocks_to_rows(frame, name_map, block_type)
        if not rows:
            raise RuntimeError(f"QAtdx 板块数据中没有 block_type={block_type} 的可用成分")
        return ExtCollectorResult(
            rows=tuple(rows),
            message=f"通达信 {block_type} 板块: {len(rows)} 只标的",
            allow_empty=False,
        )


def setup(registrar: BackendExtensionRegistrar) -> None:
    registrar.register_ext_collector(COLLECTOR_ID, QatdxBlocksCollector())
