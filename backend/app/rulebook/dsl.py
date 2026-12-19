"""信号库快照 → 过滤规则可执行表达式。

过滤规则不在规则库内自行定义条件：注册时从信号库复制信号定义（复合信号连同
被引用的原子信号一起快照），此后信号库的修改不会影响已注册规则的判定行为。
价格类字段与固定数字比较时沿用不复权原始价，字段间比较使用复权价。
"""
from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy

import polars as pl

from app.rulebook.data import FEATURE_FIELDS, UNSUPPORTED_FIELDS
from app.strategy.custom_signals import _OP_BUILDERS, MAX_DAYS, MAX_EXPR_DEPTH, OPS

_PARSED_FIELD_RE = re.compile(r"^field:(.+)$")
_RAW_BASE_FIELD = {"open": "raw_open", "high": "raw_high", "low": "raw_low", "close": "raw_close"}
_RAW_EXPLICIT_FIELDS = frozenset({
    "raw_open", "raw_high", "raw_low", "raw_close", "limit_up_price", "limit_down_price",
})
_MA_RE = re.compile(r"^ma(5|10|20|30|60)$")
_EMA_RE = re.compile(r"^ema(5|10|20|30|60)$")


def _parse_right(right: object) -> tuple[str, object]:
    if isinstance(right, (int, float)) and not isinstance(right, bool):
        return "num", float(right)
    if isinstance(right, str):
        s = right.strip()
        m = _PARSED_FIELD_RE.match(s)
        if m:
            return "field", m.group(1)
        try:
            return "num", float(s)
        except ValueError:
            # 与信号库一致的兜底：裸字段名也允许，但仍受白名单约束
            return "field", s
    raise ValueError(f"右值必须为数字或 field:字段名: {right!r}")


def _validate_condition(c: object, idx: int) -> dict:
    if not isinstance(c, dict):
        raise ValueError(f"第 {idx + 1} 个条件格式错误")
    left = c.get("left")
    if not isinstance(left, str) or not left:
        raise ValueError(f"第 {idx + 1} 个条件缺少 left 字段")
    if left in UNSUPPORTED_FIELDS:
        raise ValueError(f"第 {idx + 1} 个条件字段 {left!r} 不受支持：{UNSUPPORTED_FIELDS[left]}")
    if left not in FEATURE_FIELDS:
        raise ValueError(f"第 {idx + 1} 个条件字段 {left!r} 不在过滤规则可用字段白名单内")
    op = c.get("op")
    if op not in OPS:
        raise ValueError(f"第 {idx + 1} 个条件运算符 {op!r} 非法，仅支持 {'/'.join(sorted(OPS))}")
    kind, val = _parse_right(c.get("right"))
    if kind == "field":
        if val in UNSUPPORTED_FIELDS:
            raise ValueError(f"第 {idx + 1} 个条件右值字段 {val!r} 不受支持：{UNSUPPORTED_FIELDS[val]}")
        if val not in FEATURE_FIELDS:
            raise ValueError(f"第 {idx + 1} 个条件右值字段 {val!r} 不在过滤规则可用字段白名单内")
    for key in ("leftDays", "rightDays"):
        days = c.get(key, 0) or 0
        if not isinstance(days, int) or isinstance(days, bool) or days < 0 or days > MAX_DAYS:
            raise ValueError(f"第 {idx + 1} 个条件 {key} 必须在 0~{MAX_DAYS} 的交易日偏移内（禁止负偏移/未来数据）")
    return {
        "left": left,
        "op": op,
        "right": str(c.get("right")),
        "leftDays": int(c.get("leftDays", 0) or 0),
        "rightDays": int(c.get("rightDays", 0) or 0),
    }


def _validate_expr(expr: object, atoms: dict[str, dict], *, depth: int = 0, path: str = "expr") -> None:
    if depth > MAX_EXPR_DEPTH:
        raise ValueError(f"{path} 嵌套过深（≤{MAX_EXPR_DEPTH} 层）")
    if not isinstance(expr, dict):
        raise ValueError(f"{path} 必须是对象")
    if "ref" in expr:
        ref = expr.get("ref")
        if not isinstance(ref, str) or not ref:
            raise ValueError(f"{path}.ref 必须是非空信号 id")
        if "op" in expr or "args" in expr:
            raise ValueError(f"{path} ref 节点不能同时含 op/args")
        if ref not in atoms:
            raise ValueError(f"复合信号引用的原子信号不存在: {ref}")
        atom = atoms[ref]
        if atom.get("type", "atom") == "composite":
            raise ValueError(f"复合信号只能引用原子信号: {ref}")
        if atom.get("timeframe", "daily") != "daily":
            raise ValueError(f"复合信号引用的原子信号必须是日线 timeframe: {ref}")
        days = expr.get("days", 0) or 0
        if not isinstance(days, int) or isinstance(days, bool) or days < 0 or days > MAX_DAYS:
            raise ValueError(f"{path}.days 必须在 0~{MAX_DAYS} 的交易日偏移内")
        return
    op = expr.get("op")
    args = expr.get("args")
    if op not in ("and", "or", "not") or not isinstance(args, list):
        raise ValueError(f"{path} 必须是 ref 节点或 and/or/not 表达式")
    if op == "not" and len(args) != 1:
        raise ValueError(f"{path} not 必须恰有 1 个参数")
    if op in ("and", "or") and len(args) < 2:
        raise ValueError(f"{path} {op} 至少需要 2 个参数")
    for i, arg in enumerate(args):
        _validate_expr(arg, atoms, depth=depth + 1, path=f"{path}.args[{i}]")


def validate_signal_snapshot(snapshot: dict) -> None:
    """校验快照结构、信号类型与字段白名单；非法抛 ValueError。"""
    if not isinstance(snapshot, dict):
        raise ValueError("信号快照必须是对象")
    sig = snapshot.get("signal")
    atoms = snapshot.get("referenced_signals") or {}
    if not isinstance(sig, dict):
        raise ValueError("信号快照缺少 signal")
    if not isinstance(atoms, dict):
        raise ValueError("信号快照 referenced_signals 必须是对象")
    sid = sig.get("id")
    if not isinstance(sid, str) or not sid:
        raise ValueError("信号缺少 id")
    if sig.get("timeframe", "daily") != "daily":
        raise ValueError(f"信号 {sid} 不是日线信号，过滤规则只支持日线信号")
    stype = sig.get("type", "atom")
    if stype == "composite":
        for ref, atom in atoms.items():
            if not isinstance(atom, dict) or atom.get("type", "atom") == "composite":
                raise ValueError(f"复合信号引用 {ref} 不是合法原子信号")
            _validate_atom(atom, ref)
        _validate_expr(sig.get("expr"), atoms)
        return
    if stype != "atom":
        raise ValueError(f"不支持的信号类型: {stype!r}")
    _validate_atom(sig, sid)


def _validate_atom(sig: dict, ref: str) -> None:
    if sig.get("timeframe", "daily") != "daily":
        raise ValueError(f"原子信号 {ref} 不是日线信号")
    conds = sig.get("conditions")
    if not isinstance(conds, list) or not conds:
        raise ValueError(f"原子信号 {ref} 的 conditions 不能为空")
    if len(conds) > 8:
        raise ValueError(f"原子信号 {ref} 的 conditions 最多 8 条")
    normalized = [_validate_condition(c, i) for i, c in enumerate(conds)]
    # 保留原始字符串右值语义；这里只做逐字段未来函数复核
    for i, c in enumerate(normalized):
        kind, val = _parse_right(c["right"])
        if kind == "field" and val not in FEATURE_FIELDS:
            raise ValueError(f"原子信号 {ref} 第 {i + 1} 条右值字段 {val!r} 不在白名单")


def _definition_payload(sig: dict) -> dict:
    """参与版本哈希的稳定定义字段（排除名称/启用状态以外的非行为字段也保留，避免静默变更）。"""
    return {
        "id": sig.get("id"),
        "name": sig.get("name"),
        "kind": sig.get("kind"),
        "type": sig.get("type", "atom"),
        "timeframe": sig.get("timeframe", "daily"),
        "conditions": sig.get("conditions"),
        "expr": sig.get("expr"),
        "data_contract": sig.get("data_contract"),
    }


def signal_snapshot_hash(snapshot: dict) -> str:
    payload = {
        "signal": _definition_payload(snapshot.get("signal") or {}),
        "referenced_signals": {
            k: _definition_payload(v)
            for k, v in sorted((snapshot.get("referenced_signals") or {}).items())
        },
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _expr_refs(expr: object, out: set[str] | None = None) -> set[str]:
    out = out if out is not None else set()
    if isinstance(expr, dict):
        if "ref" in expr:
            out.add(str(expr["ref"]))
        for arg in expr.get("args") or []:
            _expr_refs(arg, out)
    return out


def build_signal_snapshot(
    signal: dict,
    catalog: dict[str, dict],
) -> dict:
    """由信号库定义构造独立快照；复合信号同时快照引用的全部原子。"""
    if signal.get("archived"):
        raise ValueError("已归档信号不能注册为过滤规则，请先在信号库恢复该信号")
    sig = deepcopy(signal)
    atoms: dict[str, dict] = {}
    if sig.get("type", "atom") == "composite":
        for ref in sorted(_expr_refs(sig.get("expr"))):
            atom = catalog.get(ref)
            if atom is None:
                raise ValueError(f"复合信号引用的原子信号不存在: {ref}")
            if atom.get("timeframe", "daily") != "daily":
                raise ValueError(f"复合信号引用的原子信号 {ref} 不是日线信号")
            atoms[ref] = deepcopy(atom)
    snapshot = {"signal": sig, "referenced_signals": atoms}
    validate_signal_snapshot(snapshot)
    return snapshot


def snapshot_fields(snapshot: dict) -> set[str]:
    """快照引用且需要由 data.build_features 计算的字段集合。"""
    fields = {"open", "high", "low", "close", "raw_open", "raw_high", "raw_low", "raw_close",
              "amount", "volume", "next_open", "next_raw_open", "next_one_word_limit_up",
              "next_limit_up_price", "avg_amount_5d", "is_tradable"}
    signals = [snapshot.get("signal") or {}, *(snapshot.get("referenced_signals") or {}).values()]
    for sig in signals:
        for c in sig.get("conditions") or []:
            left = c.get("left")
            if left:
                fields.add(left)
            kind, val = _parse_right(c.get("right"))
            if kind == "field":
                fields.add(val)
            if _uses_raw_price(left, kind, val if kind == "field" else None):
                fields |= _raw_dependencies(left)
                if kind == "field":
                    fields |= _raw_dependencies(val)
    return {f for f in fields if f in FEATURE_FIELDS}


def _raw_price_expr(field: str) -> pl.Expr | None:
    if field in _RAW_BASE_FIELD:
        return pl.col(_RAW_BASE_FIELD[field])
    if field == "prev_close":
        return pl.col("raw_close").shift(1).over("symbol")
    m = _MA_RE.match(field)
    if m:
        n = int(m.group(1))
        return pl.col("raw_close").rolling_mean(n, min_samples=n).over("symbol")
    m = _EMA_RE.match(field)
    if m:
        n = int(m.group(1))
        return pl.col("raw_close").ewm_mean(span=n, adjust=False, min_samples=1).over("symbol")
    if field == "high_60d":
        return pl.col("raw_high").rolling_max(60, min_samples=1).over("symbol")
    if field == "low_60d":
        return pl.col("raw_low").rolling_min(60, min_samples=1).over("symbol")
    return None


def _is_price_field(field: str) -> bool:
    return field in _RAW_EXPLICIT_FIELDS or _raw_price_expr(field) is not None


def _uses_raw_price(left: str, kind: str, right: object) -> bool:
    if kind == "num":
        return _is_price_field(left)
    return left in _RAW_EXPLICIT_FIELDS or (isinstance(right, str) and right in _RAW_EXPLICIT_FIELDS)


def _raw_dependencies(field: str) -> set[str]:
    if field in _RAW_BASE_FIELD:
        return {_RAW_BASE_FIELD[field]}
    if field == "prev_close" or _MA_RE.match(field) or _EMA_RE.match(field):
        return {"raw_close"}
    if field == "high_60d":
        return {"raw_high"}
    if field == "low_60d":
        return {"raw_low"}
    return set()


def _shifted(col: str, days: int) -> pl.Expr:
    e = pl.col(col)
    return e.shift(days).over("symbol") if days > 0 else e


def _shifted_expr(e: pl.Expr, days: int) -> pl.Expr:
    return e.shift(days).over("symbol") if days > 0 else e


def _operand_expr(field: str, days: int, raw_mode: bool) -> pl.Expr:
    if raw_mode:
        raw_expr = _raw_price_expr(field)
        if raw_expr is not None:
            return _shifted_expr(raw_expr, days)
        if field in _RAW_EXPLICIT_FIELDS:
            return _shifted(field, days)
    return _shifted(field, days)


def compile_condition(c: dict) -> pl.Expr:
    kind, val = _parse_right(c["right"])
    raw_mode = _uses_raw_price(c["left"], kind, val if kind == "field" else None)
    left = _operand_expr(c["left"], int(c.get("leftDays", 0) or 0), raw_mode)
    right = _operand_expr(val, int(c.get("rightDays", 0) or 0), raw_mode) if kind == "field" else pl.lit(val)
    op = c["op"]
    builder = _OP_BUILDERS.get(op)
    if builder is None:
        raise ValueError(f"不支持的运算符: {op!r}")
    return builder(left, right).fill_null(False)


def _atom_expr(sig: dict) -> pl.Expr:
    conds = [compile_condition(c) for c in sig.get("conditions") or []]
    if not conds:
        return pl.lit(False)
    out = conds[0]
    for e in conds[1:]:
        out = out & e
    return out.fill_null(False)


def _composite_expr(expr: dict, atoms: dict[str, dict]) -> pl.Expr:
    if "ref" in expr:
        ref = expr["ref"]
        atom = atoms.get(ref)
        if atom is None:
            raise ValueError(f"复合信号引用的原子信号不存在: {ref}")
        sub = _atom_expr(atom)
        days = int(expr.get("days", 0) or 0)
        return _shifted_expr(sub, days).fill_null(False) if days > 0 else sub
    op = expr["op"]
    args = [_composite_expr(a, atoms) for a in expr.get("args") or []]
    if op == "not":
        return ~args[0].fill_null(False)
    if op == "and":
        out = args[0]
        for a in args[1:]:
            out = out & a
        return out.fill_null(False)
    if op == "or":
        out = args[0]
        for a in args[1:]:
            out = out | a
        return out.fill_null(False)
    raise ValueError(f"不支持的复合运算符: {op!r}")


def snapshot_hit_expr(snapshot: dict) -> pl.Expr:
    """把注册时的信号快照编译为布尔命中表达式（命中=True）。"""
    validate_signal_snapshot(snapshot)
    sig = snapshot["signal"]
    if sig.get("type", "atom") == "composite":
        return _composite_expr(sig["expr"], snapshot.get("referenced_signals") or {}).fill_null(False)
    return _atom_expr(sig).fill_null(False)