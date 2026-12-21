"""通达信行业分类扩展采集器 (QAtdx 数据源)。

QAtdx 的 ``get_industries`` 只返回 ``T1001`` 这类行业代码 (通达信服务端不下发
中文名)。本采集器用 ``tdx_industry_map`` 中的代码→中文名映射, 按代码位数
(``T+2`` 一级 / ``T+4`` 二级 / ``T+6`` 三级) 拼成 ``一级-二级-三级`` 路径,
供 ``ext_hy_tdx`` 快照表按日拉取, 与行业分析页的层级切换 (按 ``-`` 拆分) 对齐。
无需外部 API Key: 数据来自本地已安装的 QAtdx 内置插件。
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, ClassVar

from app.extensions import (
    BACKEND_EXTENSION_API_VERSION,
    BackendExtensionRegistrar,
    ExtCollector,
    ExtCollectorContext,
    ExtCollectorResult,
)

from .tdx_industry_map import TDX_INDUSTRY_NAMES

logger = logging.getLogger(__name__)

EXTENSION_ID = "qatdx_industry"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION

COLLECTOR_ID = "qatdx.industry"

QATDX_INDUSTRY_FIELDS: tuple[dict[str, str], ...] = (
    {"name": "symbol", "dtype": "string", "label": "标的代码"},
    {"name": "code", "dtype": "string", "label": "代码"},
    {"name": "股票代码", "dtype": "string", "label": "股票代码"},
    {"name": "股票简称", "dtype": "string", "label": "股票简称"},
    {"name": "所属行业", "dtype": "string", "label": "所属行业"},
)

UNCLASSIFIED_NAME = "未分类"
# QAtdx 对无行业标的返回 T00
_UNCLASSIFIED_CODES = frozenset(("T00", ""))


def industry_display_name(code: str | None) -> str:
    """通达信行业代码 → ``一级-二级-三级`` 路径 (未知代码原样保留, 空/T00 归未分类)。"""
    text = str(code or "").strip().upper()
    if text in _UNCLASSIFIED_CODES:
        return UNCLASSIFIED_NAME
    parts: list[str] = []
    for width in (3, 5, 7):
        if len(text) < width:
            continue
        prefix = text[:width]
        name = TDX_INDUSTRY_NAMES.get(prefix)
        if name:
            parts.append(name)
        elif prefix == text:
            parts.append(text)  # 未收录的代码保留原代码, 不丢标的
    return "-".join(parts) if parts else text


def industries_to_rows(
    frame: Any,
    name_map: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """把 QAtdx 行业表 (symbol, industry_name) 转成扩展表快照行。"""
    if frame is None or getattr(frame, "height", 0) == 0:
        return []
    columns = set(frame.columns)
    if "symbol" not in columns or "industry_name" not in columns:
        return []
    symbols = frame["symbol"].to_list()
    codes = frame["industry_name"].to_list()
    lookup = name_map or {}
    grouped: dict[str, set[str]] = {}
    for sym, code in zip(symbols, codes):
        sym_text = str(sym or "").strip().upper()
        if not sym_text:
            continue
        grouped.setdefault(sym_text, set()).add(industry_display_name(code))
    rows: list[dict[str, Any]] = []
    for sym in sorted(grouped):
        plain = sym.split(".", 1)[0]
        rows.append({
            "symbol": sym,
            "code": plain,
            "股票代码": sym,
            "股票简称": str(lookup.get(sym) or lookup.get(plain) or ""),
            "所属行业": ";".join(sorted(grouped[sym])),
        })
    return rows


class QatdxIndustryCollector(ExtCollector):
    """QAtdx 通达信行业采集器 (代码经内置映射转中文层级路径)。"""

    label = "通达信行业分类 (QAtdx)"
    description = "通过 QAtdx 插件读取通达信行业代码, 经内置对照表转为 一级-二级-三级 中文行业名"
    default_mode = "snapshot"
    default_fields = QATDX_INDUSTRY_FIELDS
    params_schema: ClassVar[Mapping[str, Any]] = {}

    def collect(self, context: ExtCollectorContext) -> ExtCollectorResult:
        try:
            from app.data_providers import custom as custom_sources

            provider = custom_sources.get_provider("qatdx")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"QAtdx 数据源插件不可用: {exc}") from exc
        try:
            frame = provider.get_industries()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"QAtdx 行业数据获取失败: {exc}") from exc
        if frame is None or getattr(frame, "height", 0) == 0:
            raise RuntimeError("QAtdx 行业数据为空, 请检查 QAtdx 插件状态")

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
                logger.warning("QAtdx 行业: 读取股票简称失败 (不影响分类): %s", exc)

        rows = industries_to_rows(frame, name_map)
        if not rows:
            raise RuntimeError("QAtdx 行业数据没有可用标的")
        industries = {r["所属行业"] for r in rows}
        return ExtCollectorResult(
            rows=tuple(rows),
            message=f"通达信行业: {len(rows)} 只标的 / {len(industries)} 个行业路径",
            allow_empty=False,
        )


def setup(registrar: BackendExtensionRegistrar) -> None:
    registrar.register_ext_collector(COLLECTOR_ID, QatdxIndustryCollector())
