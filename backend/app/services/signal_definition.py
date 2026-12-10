"""把自定义信号定义渲染成一行中文说明。

回测快看等只读页面需要在信号名旁边显示"这个信号到底在判什么"。定义本身是
``conditions`` 列表（原子信号）或 ``expr`` 布尔树（复合信号），字段名与运算符
对使用者不友好，这里统一翻译成中文短句：

- 原子：``5日量比 ≥ 2``、``收盘价 ≥ 60日最高价``，多条件用"且"连接。
- 复合：``收盘价<MA20 由不成立转为成立``；其余按 且/或/非 递归展开。

只做展示，不参与任何计算；渲染失败返回 ``None``，调用方原样省略。
"""
from __future__ import annotations

from pathlib import Path

from app.strategy import custom_signals

# 常用字段的精简中文名：比 ENRICHED_COLUMNS 的完整说明更适合一行展示。
_FIELD_ALIAS = {
    "open": "开盘价", "high": "最高价", "low": "最低价", "close": "收盘价",
    "raw_open": "未复权开盘价", "raw_high": "未复权最高价",
    "raw_low": "未复权最低价", "raw_close": "未复权收盘价",
    "volume": "成交量", "amount": "成交额", "prev_close": "前收盘价",
    "change_pct": "涨跌幅", "change_amount": "涨跌额", "amplitude": "振幅",
    "turnover_rate": "换手率",
    "ma5": "MA5", "ma10": "MA10", "ma20": "MA20", "ma30": "MA30",
    "ma60": "MA60", "ma120": "MA120",
    "ema5": "EMA5", "ema10": "EMA10", "ema20": "EMA20", "ema30": "EMA30", "ema60": "EMA60",
    "macd_dif": "MACD DIF", "macd_dea": "MACD DEA", "macd_hist": "MACD柱",
    "boll_upper": "布林上轨", "boll_mid": "布林中轨", "boll_lower": "布林下轨",
    "kdj_k": "KDJ-K", "kdj_d": "KDJ-D", "kdj_j": "KDJ-J",
    "rsi_6": "RSI6", "rsi_14": "RSI14", "rsi_24": "RSI24",
    "vol_ratio_5d": "5日量比", "vol_ratio_20d": "20日量比",
    "vol_ma5": "5日均量", "vol_ma10": "10日均量",
    "high_60d": "60日最高价", "low_60d": "60日最低价",
    "momentum_5d": "5日动量", "momentum_10d": "10日动量", "momentum_20d": "20日动量",
    "momentum_30d": "30日动量", "momentum_60d": "60日动量",
    "atr_14": "ATR14", "annual_vol_20d": "20日年化波动",
    "consecutive_limit_ups": "连板数", "consecutive_limit_downs": "连跌数",
    "limit_up_price": "涨停价", "limit_down_price": "跌停价",
}

_OPS = {
    ">": ">", ">=": "≥", "<": "<", "<=": "≤",
    "==": "=", "!=": "≠", "cross_up": "上穿", "cross_down": "下穿",
    "contains": "包含",
}


def _field_label(name: str) -> str:
    if name in _FIELD_ALIAS:
        return _FIELD_ALIAS[name]
    try:  # 完整说明表在指标模块里，按需导入避免 service 层与指标管线互相拖累。
        from app.indicators.pipeline import ENRICHED_COLUMNS

        text = ENRICHED_COLUMNS.get(name)
    except Exception:  # noqa: BLE001 — 标签缺失不影响页面
        text = None
    if not isinstance(text, str) or not text:
        return name
    # "量比 (成交量/5日均量)" → "量比"
    for sep in (" (", " （", "("):
        if sep in text:
            text = text.split(sep, 1)[0]
    return text or name


def _operand(name: str, days: int) -> str:
    label = _field_label(name)
    return f"前{days}日{label}" if days > 0 else label


def _scalar(raw: str) -> str:
    text = str(raw).strip()
    try:
        number = float(text)
    except ValueError:
        return f"「{text}」"
    return str(int(number)) if number.is_integer() else text


def _condition(cond: dict) -> str | None:
    left = str(cond.get("left") or "")
    if not left:
        return None
    op = str(cond.get("op") or "")
    left_days = int(cond.get("leftDays") or 0)
    right_days = int(cond.get("rightDays") or 0)
    left_text = _operand(left, left_days)
    raw_right = cond.get("right")
    if op == "truth":
        return f"{left_text} 成立"
    if raw_right is None or raw_right == "":
        return None
    right = str(raw_right)
    right_text = (_operand(right[len("field:"):], right_days)
                  if right.startswith("field:") else _scalar(right))
    return f"{left_text} {_OPS.get(op, op)} {right_text}"


def _is_ref(node: object) -> bool:
    return isinstance(node, dict) and "ref" in node


def _ref_text(node: dict, names: dict[str, str]) -> str:
    ref = str(node.get("ref") or "")
    label = names.get(ref, ref)
    days = int(node.get("days") or 0)
    return f"前{days}日「{label}」" if days > 0 else label


def _expr(node: object, names: dict[str, str]) -> tuple[str, str] | None:
    """返回 (文本, 顶层运算符)，供父级决定是否补括号。"""
    if not isinstance(node, dict):
        return None
    if _is_ref(node):
        return _ref_text(node, names), "ref"
    op = str(node.get("op") or "")
    args = [part for part in map(lambda item: _expr(item, names), node.get("args") or []) if part]
    if not args:
        return None
    if op == "not":
        inner = args[0][0] if len(args) == 1 else " 且 ".join(text for text, _ in args)
        return f"非({inner})", "not"
    if op in ("and", "or"):
        joiner = " 且 " if op == "and" else " 或 "
        # and 里嵌套 or 必须加括号，否则读起来优先级会错。
        parts = [f"({text})" if op == "and" and kind == "or" else text for text, kind in args]
        return joiner.join(parts), op
    return None


def _rising_edge(expr: dict, names: dict[str, str]) -> str | None:
    """识别 and(当日成立, not(前一日成立)) → 上升沿，读起来比布尔树直观。"""
    if str(expr.get("op") or "") != "and":
        return None
    args = [item for item in expr.get("args") or [] if isinstance(item, dict)]
    if len(args) != 2:
        return None
    for current, previous in (args, args[::-1]):
        if not _is_ref(current) or int(current.get("days") or 0) != 0:
            continue
        if str(previous.get("op") or "") != "not":
            continue
        inner = [item for item in previous.get("args") or [] if isinstance(item, dict)]
        if len(inner) != 1 or not _is_ref(inner[0]):
            continue
        if inner[0].get("ref") != current.get("ref") or int(inner[0].get("days") or 0) < 1:
            continue
        return f"{_ref_text(current, names)} 由不成立转为成立"
    return None


def describe(signal: dict, names: dict[str, str] | None = None) -> str | None:
    """信号定义 → 一行中文说明；无可用定义时返回 None。"""
    if not isinstance(signal, dict):
        return None
    names = names or {}
    if signal.get("type") == "composite" and isinstance(signal.get("expr"), dict):
        edge = _rising_edge(signal["expr"], names)
        if edge:
            return edge
        rendered = _expr(signal["expr"], names)
        return rendered[0] if rendered else None
    parts = [text for text in map(_condition, signal.get("conditions") or []) if text]
    return " 且 ".join(parts) or None


def describe_signal(data_dir: Path, signal_id: str) -> str | None:
    """按 id 读盘上定义并渲染；信号不存在或定义损坏时返回 None。"""
    try:
        signals = {item["id"]: item for item in custom_signals.load_all(data_dir)}
    except Exception:  # noqa: BLE001 — 定义读取失败不应让版本列表报错
        return None
    signal = signals.get(signal_id)
    if signal is None:
        return None
    names = {key: str(item.get("name") or key) for key, item in signals.items()}
    return describe(signal, names)
