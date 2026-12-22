"""定义加载诊断 — 汇总信号/因子/策略的真实加载错误，不新增持久化格式。

各 loader 保持单文件失败隔离；这里只把被跳过的文件、校验/编译错误和策略引擎
的 load_errors 汇成统一视图，供 /api/definitions/diagnostics 返回给前端提示。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from app import definitions as defs
from app.factors import store as factor_store
from app.strategy import custom_signals
from app.services.definition_duplicates import (
    duplicate_groups,
    strategy_definition_from_runtime,
)


def _signal_diagnostics(data_dir: Path) -> tuple[int, list[dict]]:
    signals, errors = custom_signals.load_all_with_errors(data_dir)
    catalog = {
        str(sig["id"]): sig
        for sig in signals
        if isinstance(sig, dict) and sig.get("id")
    }
    loaded = 0
    for sig in signals:
        sid = str(sig.get("id") or "")
        label = sid or "<unknown>"
        path = str(custom_signals._dir(data_dir) / f"{label}.json")
        try:
            custom_signals.validate(sig)
        except Exception as exc:  # noqa: BLE001 — 单条诊断不阻断其他定义
            errors.append({"file": f"{label}.json", "path": path, "error": str(exc)})
            continue
        smoke = defs.smoke_definition("signal", sig, catalog=catalog)
        if not smoke.get("ok"):
            messages = [str(issue.get("message") or "") for issue in smoke.get("issues") or []]
            errors.append({
                "file": f"{label}.json",
                "path": path,
                "error": "；".join(msg for msg in messages if msg) or "信号编译失败",
            })
            continue
        loaded += 1
    return loaded, errors


def _factor_diagnostics(data_dir: Path) -> tuple[int, list[dict]]:
    definitions, errors = factor_store.load_all_with_errors(data_dir)
    loaded = 0
    for definition in definitions:
        fid = str(definition.get("id") or "")
        label = fid or "<unknown>"
        try:
            factor_store.to_spec(definition)
        except Exception as exc:  # noqa: BLE001 — 同单文件隔离
            errors.append({
                "file": f"{label}.json",
                "path": str(factor_store._STORE.dir(data_dir) / f"{label}.json"),
                "error": str(exc),
            })
            continue
        loaded += 1
    return loaded, errors


def _strategy_diagnostics(engine: Any) -> tuple[int, list[dict]]:
    if engine is None:
        return 0, []
    errors: list[dict] = []
    for item in engine.load_errors():
        raw_file = str(item.get("file") or "")
        errors.append({
            "file": Path(raw_file).name if raw_file else "<unknown>",
            "path": raw_file,
            "error": str(item.get("error") or "策略加载失败"),
        })
    try:
        loaded = len(engine.list_strategies(include_research=True))
    except Exception:  # noqa: BLE001 — 诊断本身不抛错
        loaded = 0
    return loaded, errors


def _runtime_strategy_definitions(engine: Any) -> list[dict]:
    if engine is None:
        return []
    items: list[dict] = []
    getter = getattr(engine, "strategy_definitions", None)
    if callable(getter):
        try:
            for strategy in getter():
                definition = strategy_definition_from_runtime(strategy)
                if definition:
                    items.append(definition)
        except Exception:  # noqa: BLE001 — 诊断不抛错
            return []
    return items


def collect_definition_diagnostics(data_dir: Path, engine: Any = None) -> dict:
    """返回统一加载报告: 数量、错误明细与非阻断重复告警。"""
    signal_loaded, signal_errors = _signal_diagnostics(data_dir)
    factor_loaded, factor_errors = _factor_diagnostics(data_dir)
    strategy_loaded, strategy_errors = _strategy_diagnostics(engine)
    errors = {
        "signal": signal_errors,
        "factor": factor_errors,
        "strategy": strategy_errors,
    }
    counts = {
        "signal": signal_loaded,
        "factor": factor_loaded,
        "strategy": strategy_loaded,
    }
    signals, _ = custom_signals.load_all_with_errors(data_dir)
    factors, _ = factor_store.load_all_with_errors(data_dir)
    duplicates = {
        "signal": duplicate_groups("signal", signals),
        "factor": duplicate_groups("factor", factors),
        "strategy": duplicate_groups("strategy", _runtime_strategy_definitions(engine)),
    }
    total_errors = sum(len(items) for items in errors.values())
    total_duplicates = sum(len(items) for items in duplicates.values())
    return {
        "ok": total_errors == 0,
        "total_errors": total_errors,
        "total_duplicates": total_duplicates,
        "counts": counts,
        "errors": errors,
        "duplicates": duplicates,
    }