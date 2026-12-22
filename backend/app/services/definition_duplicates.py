"""定义重复诊断 — 只做非阻断告警，不改变加载、导入和校验闸门。

语义指纹口径：
- 信号: 类型/周期 + 排序后的原子条件；复合信号递归规范化 AND/OR/REF 表达式。
- 因子: 自定义因子规范化 DSL AST；复合因子按成员与权重组合。
- 策略: 入场/出场信号、评分、止损止盈/持有期等交易结构（不比较展示名和描述）。
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import re
from collections import defaultdict
from typing import Any

from app.factors import dsl


def _num(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number):
            return str(number)
        return format(number, ".12g")
    return value


def _canon(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _canon(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_canon(v) for v in value]
    if isinstance(value, (int, float, bool)):
        return _num(value)
    return value


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _fingerprint(payload: Any) -> str:
    return hashlib.sha256(_dump(payload).encode("utf-8")).hexdigest()[:20]


def _condition_sig(condition: Any) -> Any:
    if not isinstance(condition, dict):
        return _canon(condition)
    return [
        str(condition.get("left", "")).strip(),
        str(condition.get("op", "")).strip(),
        _canon(condition.get("right")),
        int(condition.get("leftDays") or 0),
        int(condition.get("rightDays") or 0),
    ]


def _expr_sig(node: Any) -> Any:
    if not isinstance(node, dict):
        return _canon(node)
    if "ref" in node:
        try:
            days = int(node.get("days") or 0)
        except (TypeError, ValueError):
            days = 0
        return ["ref", str(node["ref"]).strip(), days]
    op = str(node.get("op") or "").strip().lower()
    args = node.get("args")
    if args is None:
        args = []
    if not isinstance(args, list):
        args = [args]
    children = [_expr_sig(arg) for arg in args]
    if op in ("and", "or"):
        flat: list[Any] = []
        for child in children:
            if isinstance(child, list) and child and child[0] == op:
                flat.extend(child[1:])
            else:
                flat.append(child)
        unique = {_dump(child): child for child in flat}
        return [op, [unique[key] for key in sorted(unique)]]
    if op == "not":
        return ["not", children[0] if len(children) == 1 else children]
    return [op, children]


def _signal_fingerprint(signal: dict) -> str | None:
    is_composite = signal.get("type") == "composite" or "expr" in signal
    kind = str(signal.get("kind") or "both").strip().lower()
    timeframe = str(signal.get("timeframe") or "daily").strip().lower()
    if is_composite:
        if not isinstance(signal.get("expr"), dict):
            return None
        payload = ["signal", kind, timeframe, "composite", _expr_sig(signal["expr"])]
    else:
        raw_conditions = signal.get("conditions") or []
        if not isinstance(raw_conditions, list):
            return None
        conditions = sorted((_condition_sig(c) for c in raw_conditions), key=_dump)
        payload = ["signal", kind, timeframe, "atom", conditions]
    return _fingerprint(payload)


def _ast_sig(node: dict) -> Any:
    kind = node.get("kind")
    value = node.get("value")
    children = node.get("children") or []
    if kind == "num":
        return ["num", _num(value)]
    if kind == "col":
        return ["col", str(value)]
    if kind == "call":
        args = [_ast_sig(child) for child in children]
        if value in ("max", "min", "ts_corr", "ts_cov"):
            args = sorted(args, key=_dump)
        return ["call", str(value), args]
    if kind == "bin":
        args = [_ast_sig(child) for child in children]
        if value in ("+", "*"):
            args = sorted(args, key=_dump)
        return ["bin", str(value), args]
    return ["node", str(kind), _canon(value), [_ast_sig(child) for child in children]]


def _formula_sig(text: Any) -> Any:
    raw = str(text or "").strip()
    try:
        tokens, error = dsl._tokenize(raw)
        if error:
            raise ValueError(str(error))
        tree, parse_error = dsl._Parser(tokens, raw).parse()
        if parse_error:
            raise ValueError(str(parse_error))
        return ["ast", _ast_sig(tree)]
    except Exception:  # noqa: BLE001 — 无法解析时退化为空白规范化文本，仍可发现机械重复
        return ["text", re.sub(r"\s+", "", raw)]


def _factor_fingerprint(definition: dict) -> str | None:
    kind = str(definition.get("kind") or "custom").strip().lower()
    if kind == "composite" or "members" in definition:
        members = definition.get("members") or []
        normalized: list[Any] = []
        if isinstance(members, dict):
            items = members.items()
        elif isinstance(members, list):
            items = []
            for member in members:
                if isinstance(member, dict):
                    items.append((member.get("id") or member.get("factor") or "", member.get("weight", 0)))
                elif isinstance(member, (list, tuple)) and len(member) >= 2:
                    items.append((member[0], member[1]))
        else:
            return None
        for mid, weight in items:
            normalized.append([str(mid), _num(weight)])
        normalized.sort(key=_dump)
        payload = ["factor", kind, normalized]
    else:
        if not str(definition.get("formula") or "").strip():
            return None
        contract = _canon(definition.get("data_contract")) if definition.get("data_contract") is not None else None
        payload = ["factor", kind, _formula_sig(definition.get("formula")), contract]
    return _fingerprint(payload)


def _as_signal_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set, frozenset)):
        return []
    return sorted({str(item).strip() for item in value if str(item).strip()})


def _scoring_sig(value: Any) -> list[Any]:
    if not isinstance(value, dict):
        return []
    return sorted([[str(k), _num(v)] for k, v in value.items()], key=_dump)


def _strategy_fingerprint(definition: dict) -> str | None:
    entry = _as_signal_list(definition.get("entry_signals"))
    exit_ = _as_signal_list(definition.get("exit_signals"))
    if not entry and not exit_:
        return None
    payload = [
        "strategy",
        entry,
        exit_,
        _scoring_sig(definition.get("scoring")),
        _num(definition.get("stop_loss")),
        _num(definition.get("take_profit")),
        _num(definition.get("max_hold_days")),
        _num(definition.get("trailing_stop")),
        _num(definition.get("trailing_take_profit_activate")),
        _num(definition.get("trailing_take_profit_drawdown")),
        str(definition.get("entry_signal_logic") or "or").strip().lower(),
        bool(definition.get("hold_limit_up", False)),
        str(definition.get("take_profit_mode") or "intraday").strip().lower(),
    ]
    return _fingerprint(payload)


def fingerprint_definition(kind: str, definition: dict) -> str | None:
    if not isinstance(definition, dict):
        return None
    if kind == "signal":
        return _signal_fingerprint(definition)
    if kind == "factor":
        return _factor_fingerprint(definition)
    if kind == "strategy":
        return _strategy_fingerprint(definition)
    return None


def duplicate_groups(
    kind: str,
    definitions: list[dict],
    *,
    labels: dict[str, str] | None = None,
    scopes: dict[str, str] | None = None,
) -> list[dict]:
    """按规范化指纹分组；仅返回至少包含两个不同 ID 的组。"""
    labels = labels or {}
    scopes = scopes or {}
    buckets: dict[str, dict[str, dict]] = defaultdict(dict)
    for definition in definitions:
        if not isinstance(definition, dict):
            continue
        if definition.get("archived"):
            continue
        sid = str(definition.get("id") or "").strip()
        if not sid:
            continue
        fingerprint = fingerprint_definition(kind, definition)
        if not fingerprint:
            continue
        if sid in buckets[fingerprint]:
            continue
        label = labels.get(sid) or definition.get("label") or definition.get("name") or sid
        item: dict[str, Any] = {"id": sid, "label": str(label)}
        if sid in scopes:
            item["scope"] = scopes[sid]
        buckets[fingerprint][sid] = item
    reason = {
        "signal": "信号条件或表达式完全相同",
        "factor": "因子公式 AST 或复合成员完全相同",
        "strategy": "策略入场/出场信号、评分与风控参数完全相同",
    }.get(kind, "规范化定义指纹完全相同")
    groups: list[dict] = []
    for fingerprint, items in buckets.items():
        if len(items) < 2:
            continue
        ordered = [items[sid] for sid in sorted(items)]
        groups.append({
            "kind": kind,
            "fingerprint": fingerprint,
            "reason": reason,
            "items": ordered,
        })
    groups.sort(key=lambda group: (group["items"][0]["id"], group["items"][1]["id"]))
    return groups


def _literal_assignments(tree: ast.Module) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            value_node = node.value
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                try:
                    values[target.id] = ast.literal_eval(value_node)
                except Exception:  # noqa: BLE001 — 非字面量常量跳过
                    pass
    return values


def strategy_definition_from_source(source: str, sid: str) -> dict | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    values = _literal_assignments(tree)
    meta = values.get("META") if isinstance(values.get("META"), dict) else {}
    entry = values.get("ENTRY_SIGNALS", meta.get("entry_signals"))
    exit_ = values.get("EXIT_SIGNALS", meta.get("exit_signals"))
    scoring = meta.get("scoring", values.get("SCORING", {}))
    definition = {
        "id": sid,
        "label": meta.get("name") or meta.get("label") or sid,
        "entry_signals": entry,
        "exit_signals": exit_,
        "scoring": scoring,
        "stop_loss": values.get("STOP_LOSS", meta.get("stop_loss")),
        "take_profit": values.get("TAKE_PROFIT", meta.get("take_profit")),
        "max_hold_days": values.get("MAX_HOLD_DAYS", meta.get("max_hold_days")),
        "trailing_stop": values.get("TRAILING_STOP", meta.get("trailing_stop")),
        "trailing_take_profit_activate": values.get("TRAILING_TAKE_PROFIT_ACTIVATE", meta.get("trailing_take_profit_activate")),
        "trailing_take_profit_drawdown": values.get("TRAILING_TAKE_PROFIT_DRAWDOWN", meta.get("trailing_take_profit_drawdown")),
        "entry_signal_logic": values.get("ENTRY_SIGNAL_LOGIC", meta.get("entry_signal_logic", "or")),
        "hold_limit_up": values.get("HOLD_LIMIT_UP", meta.get("hold_limit_up", False)),
        "take_profit_mode": values.get("TAKE_PROFIT_MODE", meta.get("take_profit_mode", "intraday")),
    }
    if not definition["entry_signals"] and not definition["exit_signals"]:
        return None
    return definition


def strategy_definition_from_runtime(strategy: Any) -> dict | None:
    meta = getattr(strategy, "meta", None) or {}
    sid = str(meta.get("id") or "")
    if not sid:
        return None
    return {
        "id": sid,
        "label": str(meta.get("name") or meta.get("label") or sid),
        "entry_signals": getattr(strategy, "entry_signals", []),
        "exit_signals": getattr(strategy, "exit_signals", []),
        "scoring": meta.get("scoring") or {},
        "stop_loss": getattr(strategy, "stop_loss", None),
        "take_profit": getattr(strategy, "take_profit", None),
        "max_hold_days": getattr(strategy, "max_hold_days", None),
        "trailing_stop": getattr(strategy, "trailing_stop", None),
        "trailing_take_profit_activate": getattr(strategy, "trailing_take_profit_activate", None),
        "trailing_take_profit_drawdown": getattr(strategy, "trailing_take_profit_drawdown", None),
        "entry_signal_logic": getattr(strategy, "entry_signal_logic", "or"),
        "hold_limit_up": getattr(strategy, "hold_limit_up", False),
        "take_profit_mode": getattr(strategy, "take_profit_mode", "intraday"),
    }
