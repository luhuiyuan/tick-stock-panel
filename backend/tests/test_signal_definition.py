"""信号定义的中文渲染：给回测快看详情页用的一行说明。"""
from app.services.signal_definition import describe


def _atom(*conditions: dict) -> dict:
    return {"type": "atom", "conditions": list(conditions)}


def test_single_condition_uses_short_labels() -> None:
    text = describe(_atom({"left": "vol_ratio_5d", "op": ">=", "right": "2"}))
    assert text == "5日量比 ≥ 2"


def test_multiple_conditions_join_with_and_and_keep_offsets() -> None:
    text = describe(_atom(
        {"left": "close", "op": ">", "right": "field:ma20", "leftDays": 0, "rightDays": 1},
        {"left": "change_pct", "op": "<", "right": "0.05"},
    ))
    assert text == "收盘价 > 前1日MA20 且 涨跌幅 < 0.05"


def test_string_literal_is_quoted_and_unknown_field_falls_back() -> None:
    text = describe(_atom(
        {"left": "industry", "op": "contains", "right": "半导体"},
        {"left": "some_new_field", "op": "==", "right": "1"},
    ))
    assert text == "industry 包含 「半导体」 且 some_new_field = 1"


def test_composite_rising_edge_reads_as_transition() -> None:
    signal = {"type": "composite", "expr": {"op": "and", "args": [
        {"ref": "s_close_below_ma20", "days": 0},
        {"op": "not", "args": [{"ref": "s_close_below_ma20", "days": 1}]},
    ]}}
    assert describe(signal, {"s_close_below_ma20": "收盘价<MA20"}) == "收盘价<MA20 由不成立转为成立"


def test_composite_generic_tree_keeps_parentheses() -> None:
    signal = {"type": "composite", "expr": {"op": "and", "args": [
        {"ref": "a", "days": 0},
        {"op": "or", "args": [{"ref": "b", "days": 0}, {"ref": "c", "days": 2}]},
    ]}}
    assert describe(signal, {"a": "A", "b": "B", "c": "C"}) == "A 且 (B 或 前2日「C」)"


def test_empty_definition_returns_none() -> None:
    assert describe({"type": "atom", "conditions": []}) is None
    assert describe({"type": "composite", "expr": {}}) is None
    assert describe({}) is None
