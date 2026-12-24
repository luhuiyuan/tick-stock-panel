"""定义删除前的引用检查 — 复用资源包已有的 AST/依赖提取，不执行策略源码。"""
from __future__ import annotations

import json
from pathlib import Path

from app import definitions as defs
from app.factors import store as factor_store
from app.strategy import custom_signals

_STRATEGY_SOURCES = ("custom", "ai", "composite")


def _iter_json_strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _iter_json_strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_json_strings(item)


def _json_references(text: str, value: str) -> bool:
    """解析后按字符串键值精确匹配；JSON 损坏时回退子串匹配 (fail-closed)。"""
    try:
        parsed = json.loads(text)
    except ValueError:
        return value in text
    return any(item == value for item in _iter_json_strings(parsed))


def _strategy_files(data_dir: Path):
    for source in _STRATEGY_SOURCES:
        folder = data_dir / "strategies" / source
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.py")):
            if not path.name.startswith("_"):
                yield source, path


def _overrides(data_dir: Path):
    folder = data_dir / "user_data" / "strategy_overrides"
    if folder.is_dir():
        for path in sorted(folder.glob("*.json")):
            yield path


def find_factor_references(data_dir: Path, factor_id: str) -> list[str]:
    """列出引用该因子的策略/覆盖配置/信号/复合因子路径。"""
    from app.services import resource_bundle

    references: list[str] = []

    # 兼容旧版 data/strategies/*.json 策略包定义 (已有测试契约)
    legacy_dir = data_dir / "strategies"
    if legacy_dir.is_dir():
        for file in sorted(legacy_dir.glob("*.json")):
            if file.name.startswith("."):
                continue
            try:
                text = file.read_text(encoding="utf-8")
            except OSError:
                continue
            if _json_references(text, factor_id):
                references.append(f"strategies/{file.name}")

    for source, path in _strategy_files(data_dir):
        try:
            code = path.read_text(encoding="utf-8")
            factor_refs, _ = resource_bundle._strategy_refs_from_code(code)
            if factor_id in factor_refs:
                references.append(f"strategies/{source}/{path.name}")
        except Exception:  # noqa: BLE001 — 解析失败按文本 fail-closed
            try:
                if factor_id in path.read_text(encoding="utf-8"):
                    references.append(f"strategies/{source}/{path.name}")
            except OSError:
                continue

    for path in _overrides(data_dir):
        try:
            if _json_references(path.read_text(encoding="utf-8"), factor_id):
                references.append(f"user_data/strategy_overrides/{path.name}")
        except OSError:
            continue

    for sig in custom_signals.load_all(data_dir):
        if not isinstance(sig, dict):
            continue
        try:
            deps = defs.definition_dependencies("signal", sig)
        except Exception:  # noqa: BLE001 — 损坏信号也做精确字段检查
            deps = frozenset(resource_bundle._condition_refs(sig.get("conditions") or []))
        if factor_id in deps:
            references.append(f"custom_signals/{sig.get('id')}.json")

    for definition in factor_store.load_all(data_dir):
        if not isinstance(definition, dict) or str(definition.get("id")) == factor_id:
            continue
        try:
            refs = resource_bundle._factor_refs(definition)
        except Exception:  # noqa: BLE001
            refs = set()
        members = definition.get("members")
        if factor_id in refs or (isinstance(members, dict) and factor_id in members):
            references.append(f"custom_factors/{definition.get('id')}.json")

    return sorted(dict.fromkeys(references))


def find_signal_references(data_dir: Path, signal_id: str) -> list[str]:
    """列出引用该信号的策略/复合信号路径。"""
    from app.services import resource_bundle

    references: list[str] = []
    definitions = custom_signals.load_all(data_dir)
    lookup = {}
    for sig in definitions:
        if not isinstance(sig, dict) or not sig.get("id"):
            continue
        lookup.setdefault(str(sig["id"]), sig)
        try:
            lookup.setdefault(custom_signals.resolve_column(sig), sig)
            lookup.setdefault(custom_signals.intraday_column_name(str(sig["id"])), sig)
        except ValueError:
            continue

    # 复合信号通过 expr.ref 引用原子信号
    target_columns = set()
    target = next((s for s in definitions if isinstance(s, dict) and str(s.get("id")) == signal_id), None)
    if target is not None:
        try:
            target_columns.add(custom_signals.resolve_column(target))
            target_columns.add(custom_signals.intraday_column_name(signal_id))
        except ValueError:
            pass
    for sig in definitions:
        if not isinstance(sig, dict) or str(sig.get("id")) == signal_id:
            continue
        if (sig.get("type") or "atom") == custom_signals.TYPE_COMPOSITE:
            refs = custom_signals.expr_refs(sig.get("expr") or {})
            if signal_id in refs or signal_id in {str(r) for r in refs}:
                references.append(f"custom_signals/{sig.get('id')}.json")

    # 策略/覆盖配置引用信号列或 id
    for source, path in _strategy_files(data_dir):
        try:
            code = path.read_text(encoding="utf-8")
            _, signal_refs = resource_bundle._strategy_refs_from_code(code)
            hit = False
            for ref in signal_refs:
                match = resource_bundle._match_signal(str(ref), lookup)
                if match is not None and str(match.get("id")) == signal_id:
                    hit = True
                    break
                if str(ref) == signal_id or str(ref) in target_columns:
                    hit = True
                    break
            if hit:
                references.append(f"strategies/{source}/{path.name}")
        except Exception:  # noqa: BLE001 — 解析失败做精确文本匹配
            try:
                text = path.read_text(encoding="utf-8")
                if any(token in text for token in (f'"{signal_id}"', f"'{signal_id}'", *target_columns)):
                    references.append(f"strategies/{source}/{path.name}")
            except OSError:
                continue

    override_dir = data_dir / "user_data" / "strategy_overrides"
    if override_dir.is_dir():
        for path in sorted(override_dir.glob("*.json")):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            if _json_references(text, signal_id) or any(tok in text for tok in target_columns):
                references.append(f"user_data/strategy_overrides/{path.name}")

    # 兼容旧版 data/strategies/*.json 策略定义
    legacy_dir = data_dir / "strategies"
    if legacy_dir.is_dir():
        for file in sorted(legacy_dir.glob("*.json")):
            try:
                text = file.read_text(encoding="utf-8")
            except OSError:
                continue
            if _json_references(text, signal_id) or any(tok in text for tok in target_columns):
                references.append(f"strategies/{file.name}")

    return sorted(dict.fromkeys(references))