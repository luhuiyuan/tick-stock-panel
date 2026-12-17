"""Project TSP strategy metadata onto one strict research parameter contract."""
from fractions import Fraction
from math import isfinite
from typing import Any

from app.services.performance_catalog import strategy_definition_version
from app.services.research_qd_ranges import (
    decimal_step,
    infer_numeric_range,
    is_percent_name,
    recommended_numeric_range,
)
from app.strategy import config
from app.strategy.engine import StrategyEngine

RULES_VERSION = "qd-0b88f90c-tsp-v1"
# 研究回测默认显式关闭连亏冷却：当前研究引擎不支持模拟该风控，与其拒绝策略，
# 不如在请求/证据中显式写入关闭覆盖，保证回测语义透明可复现。
RESEARCH_COOLDOWN_DISABLED = {"cooldown_loss_streak": None, "cooldown_days": None}
_NUMERIC = {"int", "float", "percent"}
_ALIASES = {"integer": "int", "number": "float", "boolean": "bool", "enum": "select"}


def _valid(kind: str, value: Any) -> bool:
    if kind == "int":
        return type(value) is int and abs(value) <= 2**53 - 1
    if kind in {"float", "percent"}:
        return (type(value) is float and isfinite(value)) or _valid("int", value)
    if kind == "bool":
        return type(value) is bool
    return kind == "select" and isinstance(value, str)


def _number(value: int | float) -> Fraction:
    return Fraction(str(value))


def _set_domain(row: dict, definition: dict, *, protected: bool) -> None:
    kind, name, default = row["type"], row["id"], row["default"]
    if protected or definition.get("optimizable") is False:
        row["reason"] = "fixed_by_strategy"
        return
    options = next((definition[k] for k in ("options", "choices", "values") if k in definition), None)
    minimum, maximum, step = (definition.get(k) for k in ("min", "max", "step"))
    if kind in _NUMERIC and (
        any(v is not None and not _valid(kind, v) for v in (minimum, maximum, step))
        or (step is not None and step <= 0)
        or (minimum is not None and maximum is not None and minimum > maximum)
    ):
        return
    if kind == "bool" and options is None:
        options = [False, True]
    if options is not None:
        if not isinstance(options, (list, tuple)) or not options:
            return
        values = [item.get("value") if isinstance(item, dict) else item for item in options]
        if not all(_valid(kind, v) for v in values):
            return
        if kind in _NUMERIC:
            values = [v for v in values if (minimum is None or v >= minimum) and (maximum is None or v <= maximum)]
        if not values:
            return
        row.update(options=list(dict.fromkeys(values)), source="declared")
        if kind in {"bool", "select"} and definition.get("optimizable") is not True:
            row["reason"] = "regime_parameter"
            return
    elif kind in _NUMERIC:
        inferred = minimum is None or maximum is None
        if inferred and not _valid(kind, default):
            return
        try:
            if inferred:
                low, high, inferred_step = infer_numeric_range(name, kind, default)
                minimum = low if minimum is None else minimum
                maximum = high if maximum is None else maximum
                step = inferred_step if step is None else step
            if step is None:
                step = 1 if kind == "int" else decimal_step(minimum, maximum)
            if minimum > maximum or not all(_valid(kind, v) for v in (minimum, maximum, step)):
                return
        except (OverflowError, ValueError):
            return
        try:
            recommendation = recommended_numeric_range(
                minimum, maximum, step, default if _valid(kind, default) else None,
                "integer" if kind == "int" else "percent" if kind == "percent" or is_percent_name(name) else "number",
                name,
            )
        except (OverflowError, ValueError):
            recommendation = None
        row.update(min=minimum, max=maximum, step=step, source="qd_inferred" if inferred else "declared",
                   step_source="declared" if definition.get("step") is not None else "qd_inferred",
                   recommended=dict(zip(("min", "max"), recommendation, strict=True)) if recommendation else None)
    else:
        return
    row.update(optimizable=True, reason=None)


def strategy_parameter_domain(data_dir, strategy) -> dict[str, Any]:
    baseline = StrategyEngine.resolve_params(strategy, overrides=config.load_override(data_dir, strategy.meta["id"]))
    rows = {}
    for definition in strategy.meta.get("params", []):
        name = definition["id"]
        if name in rows:
            raise ValueError("策略参数声明重复")
        kind = definition.get("type", "float")
        row = {"id": name, "type": _ALIASES.get(kind, kind), "default": definition.get("default"),
               "baseline": baseline[name], "unit": definition.get("unit"), "optimizable": False,
               "reason": "invalid_or_unsupported_domain", "source": None}
        _set_domain(row, definition, protected=name == strategy.meta.get("backtest_exploratory_param"))
        rows[name] = row
    return {"rules_version": RULES_VERSION, "parameters": rows}


def validate_parameter_candidate(domain: dict, candidate: dict) -> None:
    """Use for explicit overrides and every program-generated override."""
    for name, value in candidate.items():
        row = domain["parameters"].get(name)
        if not row or not row["optimizable"] or not _valid(row["type"], value):
            raise ValueError("候选包含不可优化参数或参数类型错误")
        if "options" in row:
            allowed = value in row["options"]
        else:
            # Exact decimal fractions preserve the declared JSON grid (0.3 is on a 0.1 grid).
            lo, hi, step = map(_number, (row["min"], row["max"], row["step"]))
            number = _number(value)
            allowed = lo <= number <= hi and (number - lo) % step == 0
        if not allowed:
            raise ValueError("候选取值超出研究允许域")


def validate_parameter_request(domain: dict, request: dict) -> None:
    explicit = "candidates" in request
    search = "search_parameters" in request
    if explicit and search:
        raise ValueError("显式候选与自动搜索参数不能同时提交")
    if explicit:
        batch = request["candidates"]
        if not isinstance(batch, list) or (not batch and any(
                row["optimizable"] for row in domain["parameters"].values())):
            raise ValueError("显式候选必须为非空列表")
        seen = set()
        for candidate in batch:
            if not isinstance(candidate, dict) or not candidate:
                raise ValueError("候选必须包含参数覆盖")
            validate_parameter_candidate(domain, candidate)
            key = tuple(sorted((name, value) for name, value in candidate.items()
                               if value != domain["parameters"][name]["baseline"]))
            if not key or key in seen:
                raise ValueError("显式候选与基线相同或重复")
            seen.add(key)
    if search:
        names = request["search_parameters"]
        if (not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names)
                or len(set(names)) != len(names)
                or not all(domain["parameters"].get(n, {}).get("optimizable") for n in names)):
            raise ValueError("自动搜索须指定不重复的可优化参数")


def inferred_parameter_sources(domain: dict, request: dict) -> dict[str, dict[str, str]]:
    names = set(request.get("search_parameters", ()))
    names.update(name for candidate in request.get("candidates", ()) for name in candidate)
    result = {}
    for name in sorted(names):
        row = domain["parameters"].get(name, {})
        sources = {key: row[key] for key in ("source", "step_source") if key in row}
        if "qd_inferred" in sources.values():
            result[name] = sources
    return result


def research_default_overrides(strategy) -> dict[str, Any]:
    """Default research overrides: explicitly disable strategy-level loss cooldown."""
    from app.backtest.engine import loss_cooldown_enabled

    if loss_cooldown_enabled(
        getattr(strategy, "cooldown_loss_streak", None),
        getattr(strategy, "cooldown_days", None),
    ):
        return dict(RESEARCH_COOLDOWN_DISABLED)
    return {}


def describe_strategy_parameters(data_dir, engine, strategy_id: str) -> dict[str, Any]:
    """Shared projection for discovery and preflight; no strategy evaluation."""
    from app.backtest.strategy import unsupported_backtest_reason

    strategy = engine.get(strategy_id)
    defaults = research_default_overrides(strategy)
    version = strategy_definition_version(data_dir, engine, strategy_id)
    return {"strategy_id": strategy_id, "strategy_version": version,
            "backtest_block_reason": (unsupported_backtest_reason(strategy, defaults)
                                      or strategy.meta.get("backtest_block_reason")),
            "research_default_overrides": defaults,
            "cooldown_loss_streak": getattr(strategy, "cooldown_loss_streak", None),
            "cooldown_days": getattr(strategy, "cooldown_days", None),
            "parameter_domain": strategy_parameter_domain(data_dir, strategy)}
