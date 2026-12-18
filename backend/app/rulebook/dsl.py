"""规则/信号 DSL 校验、未来函数静态检查与求值（纯函数）。"""
from __future__ import annotations

import hashlib
import json
import re

import polars as pl

from app.rulebook.data import FEATURE_FIELDS, UNSUPPORTED_FIELDS
from app.rulebook.defaults import SOURCES, WEIGHT_MAX, WEIGHT_MIN

# 运算符集合、回看偏移上限与条件表达式构造器复用现有 custom_signals，
# 规则库只扩展自己的特征白名单（含涨停/回撤等派生字段）。
from app.strategy.custom_signals import _OP_BUILDERS, MAX_DAYS, OPS

ID_RE = re.compile(r"^[a-z0-9_]{1,48}$")
MAX_CONDITIONS = 8
RULE_TYPES = ("hard_rule", "soft_rule", "buy_signal", "sell_signal", "risk_sell")
CONDITION_RULE_TYPES = ("hard_rule", "soft_rule", "buy_signal", "sell_signal")


def _parse_right(right: object) -> tuple[str, object]:
    if isinstance(right, (int, float)) and not isinstance(right, bool):
        return "num", float(right)
    if isinstance(right, str):
        s = right.strip()
        if s.startswith("field:"):
            return "field", s[len("field:"):]
        try:
            return "num", float(s)
        except ValueError as e:
            raise ValueError(f"右值必须为数字或 field:字段名: {right!r}") from e
    raise ValueError(f"右值必须为数字或 field:字段名: {right!r}")


def _validate_condition(c: object, idx: int, *, allow_weight: bool) -> dict:
    if not isinstance(c, dict):
        raise ValueError(f"第 {idx + 1} 个条件格式错误")
    left = c.get("left")
    if not isinstance(left, str) or not left:
        raise ValueError(f"第 {idx + 1} 个条件缺少 left 字段")
    if left in UNSUPPORTED_FIELDS:
        raise ValueError(f"第 {idx + 1} 个条件字段 {left!r} 不受支持：{UNSUPPORTED_FIELDS[left]}")
    if left not in FEATURE_FIELDS:
        raise ValueError(f"第 {idx + 1} 个条件字段 {left!r} 不在规则库可用字段白名单内")
    op = c.get("op")
    if op not in OPS:
        raise ValueError(f"第 {idx + 1} 个条件运算符 {op!r} 非法，仅支持 {'/'.join(sorted(OPS))}")
    kind, val = _parse_right(c.get("right"))
    if kind == "field" and val not in FEATURE_FIELDS:
        if val in UNSUPPORTED_FIELDS:
            raise ValueError(f"第 {idx + 1} 个条件右值字段 {val!r} 不受支持：{UNSUPPORTED_FIELDS[val]}")
        raise ValueError(f"第 {idx + 1} 个条件右值字段 {val!r} 不在规则库可用字段白名单内")
    for key in ("leftDays", "rightDays"):
        days = c.get(key, 0) or 0
        if not isinstance(days, int) or isinstance(days, bool) or days < 0 or days > MAX_DAYS:
            raise ValueError(f"第 {idx + 1} 个条件 {key} 必须在 0~{MAX_DAYS} 的交易日偏移内（禁止负偏移/未来数据）")
    if allow_weight:
        w = c.get("weight", 1.0)
        if not isinstance(w, (int, float)) or isinstance(w, bool) or w < 0 or w > 10:
            raise ValueError(f"第 {idx + 1} 个条件权重必须在 0~10 之间")
    return {
        "left": left, "op": op, "right": str(c.get("right")),
        "leftDays": int(c.get("leftDays", 0) or 0),
        "rightDays": int(c.get("rightDays", 0) or 0),
        **({"weight": float(c.get("weight", 1.0))} if allow_weight else {}),
    }


def validate_candidate_definition(rule: dict) -> dict:
    """校验并规范化规则/信号定义（不修改原对象）。非法抛 ValueError。"""
    if not isinstance(rule, dict):
        raise ValueError("规则定义必须是 JSON 对象")
    out = dict(rule)
    rid = out.get("id")
    if not isinstance(rid, str) or not ID_RE.match(rid):
        raise ValueError("规则 id 非法（仅小写字母数字下划线，1-48 字符）")
    name = out.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("规则 name 不能为空")
    out["name"] = name.strip()
    rtype = out.get("type")
    if rtype not in RULE_TYPES:
        raise ValueError(f"规则 type 必须是 {'/'.join(RULE_TYPES)}")
    weight = float(out.get("weight", 1.0))
    if not (WEIGHT_MIN <= weight <= WEIGHT_MAX):
        raise ValueError(f"权重必须在 {WEIGHT_MIN}~{WEIGHT_MAX} 之间")
    out["weight"] = weight
    source = out.get("source", "面板录入")
    if source not in SOURCES:
        raise ValueError(f"来源必须是 {'/'.join(SOURCES)}")
    out["source"] = source
    if rtype == "risk_sell":
        params = out.get("params") or {}
        try:
            sl = float(params.get("stop_loss_pct", 0.05))
            tp = float(params.get("take_profit_pct", 0.10))
            mh = int(params.get("max_hold_days", 10))
        except (TypeError, ValueError) as e:
            raise ValueError("风控参数 stop_loss_pct / take_profit_pct / max_hold_days 必须为数字") from e
        if not (0 < sl < 1) or not (0 < tp < 5) or mh < 1:
            raise ValueError("风控参数非法：止损/止盈需在合理范围内，最长持有需 ≥1 天")
        out["params"] = {"stop_loss_pct": sl, "take_profit_pct": tp, "max_hold_days": mh}
        out.pop("conditions", None)
        return out

    conds = out.get("conditions")
    if not isinstance(conds, list) or not conds:
        raise ValueError("conditions 不能为空")
    if len(conds) > MAX_CONDITIONS:
        raise ValueError(f"conditions 最多 {MAX_CONDITIONS} 条")
    allow_weight = rtype == "soft_rule"
    out["conditions"] = [_validate_condition(c, i, allow_weight=allow_weight) for i, c in enumerate(conds)]
    if rtype == "soft_rule":
        threshold = float(out.get("threshold", 1.0))
        if threshold <= 0:
            raise ValueError("软规则 threshold 必须大于 0")
        out["threshold"] = threshold
    else:
        out.pop("threshold", None)
    if rtype == "hard_rule":
        out["hard_exclude"] = bool(out.get("hard_exclude", False))
    else:
        out.pop("hard_exclude", None)
    return out


def future_leak_check(rule: dict) -> list[str]:
    """静态未来函数/数据范围检查；返回错误列表（空 = 通过）。

    条件只允许非负回看偏移与评估日及之前可得的日线特征，不存在负偏移/未来字段；
    这里显式逐字段复核，防止绕过校验写入的定义。
    """
    errors: list[str] = []
    rtype = rule.get("type")
    if rtype == "risk_sell":
        return errors
    for i, c in enumerate(rule.get("conditions") or []):
        left = c.get("left")
        if left not in FEATURE_FIELDS:
            errors.append(f"第 {i + 1} 条条件字段 {left!r} 不在时点可得字段白名单")
        kind, val = _parse_right(c.get("right"))
        if kind == "field" and val not in FEATURE_FIELDS:
            errors.append(f"第 {i + 1} 条条件右值字段 {val!r} 不在时点可得字段白名单")
        for key in ("leftDays", "rightDays"):
            if int(c.get(key, 0) or 0) < 0:
                errors.append(f"第 {i + 1} 条条件 {key} 为负偏移，会引用未来数据")
    return errors


def rule_fields(rule: dict) -> set[str]:
    fields = {"open", "high", "low", "close", "amount", "next_open", "next_raw_open",
              "next_one_word_limit_up", "next_limit_up_price", "avg_amount_5d"}
    for c in rule.get("conditions") or []:
        fields.add(c["left"])
        kind, val = _parse_right(c["right"])
        if kind == "field":
            fields.add(val)
    return {f for f in fields if f in FEATURE_FIELDS}


def _shifted(col: str, days: int) -> pl.Expr:
    e = pl.col(col)
    return e.shift(days).over("symbol") if days > 0 else e


def compile_condition(c: dict) -> pl.Expr:
    left = _shifted(c["left"], int(c.get("leftDays", 0) or 0))
    kind, val = _parse_right(c["right"])
    right = _shifted(val, int(c.get("rightDays", 0) or 0)) if kind == "field" else pl.lit(val)
    op = c["op"]
    builder = _OP_BUILDERS.get(op)
    if builder is None:
        raise ValueError(f"不支持的运算符: {op!r}")
    return builder(left, right).fill_null(False)


def rule_hit_expr(rule: dict) -> pl.Expr:
    """规则/买入/卖出信号是否命中（布尔）。"""
    rtype = rule.get("type")
    if rtype == "risk_sell":
        return pl.lit(False)
    conds = [compile_condition(c) for c in rule["conditions"]]
    if rtype == "soft_rule":
        score = pl.lit(0.0)
        for c, cond in zip(rule["conditions"], conds, strict=False):
            score = score + pl.when(cond).then(float(c.get("weight", 1.0))).otherwise(0.0)
        return score >= float(rule.get("threshold", 1.0))
    out = conds[0]
    for e in conds[1:]:
        out = out & e
    return out.fill_null(False)


def rule_score_expr(rule: dict) -> pl.Expr:
    """软规则原始得分（命中条件权重和）；其他类型命中为 1.0，未命中 0。"""
    if rule.get("type") == "soft_rule":
        score = pl.lit(0.0)
        for c in rule["conditions"]:
            cond = compile_condition(c)
            score = score + pl.when(cond).then(float(c.get("weight", 1.0))).otherwise(0.0)
        return score
    return rule_hit_expr(rule).cast(pl.Float64).fill_null(0.0)


def hard_rule_pass_expr(rule: dict) -> pl.Expr:
    hit = rule_hit_expr(rule)
    return ~hit if rule.get("hard_exclude") else hit


def variant_hash(rule: dict) -> str:
    """同一逻辑（忽略 id/name/source/status/weight）的变体共享一次检验机会。"""
    payload = {
        "type": rule.get("type"),
        "conditions": rule.get("conditions"),
        "params": rule.get("params"),
        "threshold": rule.get("threshold"),
        "hard_exclude": rule.get("hard_exclude"),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
