from datetime import date, timedelta

import polars as pl
import pytest

from app.backtest.signal_assessment import SignalAssessmentRules, assess_signal

DAYS = [date(2024, 1, 1) + timedelta(days=i) for i in range(18)]
RULES = SignalAssessmentRules(1, 1, 0.8, 1)


def _facts(*, reverse=False):
    dates_with_edge = {2, 11}
    return pl.DataFrame([
        {
            "symbol": symbol, "date": day, "eligible": symbol != "X",
            "signal": (None if i in {1, 10} else i in {2, 3, 6, 11, 12, 16}) if symbol == "A" else False,
            "entry_open": 10.0,
            "closing_value": (8.0 if reverse else 12.0)
            if symbol == "A" and any(i - offset in dates_with_edge for offset in (1, 3, 5))
            else (100.0 if symbol == "X" else 10.0),
        }
        for symbol in ("A", "B", "X") for i, day in enumerate(DAYS)
    ])


def _evaluate(facts):
    return assess_signal(facts, DAYS, train_start=DAYS[0], validation_segments=[(DAYS[9], DAYS[-1])], rules=RULES)


@pytest.mark.parametrize("reverse", [False, True])
def test_edges_pool_and_boundary_purge(reverse):
    result = _evaluate(_facts(reverse=reverse))
    assert result["status"] == "ok"
    # Holdout day 16 is a legitimate edge, but cannot be used for the 3d label.
    primary = result["validation"]["3"]
    assert primary["eligible_events"] == primary["valid_events"] == primary["trigger_days"] == 1
    assert primary["mean"] == pytest.approx(-0.2 if reverse else 0.2)
    assert primary["up_share"] == (0.0 if reverse else 1.0)
    assert result["validation"]["1"]["eligible_events"] == 2
    assert result["validation"]["5"]["eligible_events"] == 1


def _weighted_facts():
    """Three +10% winners on one day against one -10% loser the next day."""
    return pl.DataFrame([
        {"symbol": symbol, "date": day, "eligible": True, "signal": day in (DAYS[2], DAYS[11]),
         "entry_open": 10.0, "closing_value": 11.0 if day in (DAYS[5], DAYS[14]) else 10.0}
        for symbol in ("A", "B", "C") for day in DAYS
    ] + [
        {"symbol": "D", "date": day, "eligible": True, "signal": day == DAYS[12],
         "entry_open": 10.0, "closing_value": 9.0 if day == DAYS[15] else 10.0}
        for day in DAYS
    ])


def test_events_are_weighted_equally_not_by_day():
    """一天触发 3 只票就是 3 票; 按日等权会把 3 个事件压成 1 票, 得到 0% 而不是 +5%。"""
    primary = _evaluate(_weighted_facts())["validation"]["3"]
    assert primary["valid_events"] == 4 and primary["trigger_days"] == 2
    assert primary["mean"] == pytest.approx(0.05)
    assert primary["up_share"] == pytest.approx(0.75)
    assert primary["down_share"] == pytest.approx(0.25)
    assert primary["up_avg"] == pytest.approx(0.1)
    assert primary["down_avg"] == pytest.approx(-0.1)
    assert primary["up_down_ratio"] == pytest.approx(1.0)
    # The counts and magnitudes must reconstruct the headline number.
    assert primary["up_share"] * primary["up_avg"] + primary["down_share"] * primary["down_avg"] == pytest.approx(0.05)


def test_up_down_ratio_is_null_without_losers():
    result = _evaluate(_facts())
    assert result["validation"]["3"]["up_down_ratio"] is None


def test_unknown_eligibility_and_missing_next_open_are_data_gaps():
    facts = _facts()
    unknown = facts.with_columns(pl.when(pl.col("date") != DAYS[11]).then(pl.col("eligible")).alias("eligible"))
    assert _evaluate(unknown)["status"] == "insufficient_data"
    missing = facts.with_columns(pl.when(pl.col("date") != DAYS[12]).then(pl.col("entry_open")).alias("entry_open"))
    result = _evaluate(missing)
    assert result["status"] == "insufficient_data"
    assert result["validation"]["3"]["eligible_events"] == 1
    assert result["validation"]["3"]["valid_events"] == 0
    assert result["validation"]["3"]["mean"] is None


def test_verified_zero_exit_value_is_not_a_missing_valuation():
    facts = _facts(reverse=True).with_columns(
        pl.when((pl.col("symbol") == "A") & (pl.col("date") == DAYS[14]))
        .then(0.0).otherwise(pl.col("closing_value")).alias("closing_value"),
    )
    result = _evaluate(facts)
    assert result["status"] == "ok"
    assert result["validation"]["3"]["mean"] == -1


@pytest.mark.parametrize("missing_open", [False, True])
def test_exported_events_match_primary_validation_and_explain_exclusions(missing_open):
    facts = _facts()
    if missing_open:
        facts = facts.with_columns(pl.when(pl.col("date") != DAYS[12]).then(pl.col("entry_open")).alias("entry_open"))
    pages = []
    result = assess_signal(facts, DAYS, train_start=DAYS[0], validation_segments=[(DAYS[9], DAYS[-1])],
                           rules=RULES, on_events=pages.append)
    events, = pages
    rows = events.to_dicts()
    assert [row["date"] for row in rows] == [DAYS[11], DAYS[16]]
    assert rows[0]["reason"] == ("missing_entry" if missing_open else None)
    assert rows[1]["reason"] == "outside_window"
    assert sum(row["reason"] is None for row in rows) == result["validation"]["3"]["valid_events"]


def _synthetic(signal):
    return pl.DataFrame([
        {"symbol": symbol, "date": day, "eligible": True, "signal": signal(day),
         "entry_open": 10.0, "closing_value": 11.0}
        for symbol in ("A", "B") for day in DAYS
    ])


def test_insufficient_samples_names_scope_and_gap():
    """样本不足必须说清哪一段、差多少, 并区分"段外有触发"与"条件不可达"。"""
    # 触发出现在验证段之后, 全评估窗内 0 个事件: 属于"区间错位"而非"条件不可达"。
    facts = _synthetic(lambda day: day >= DAYS[15])
    result = assess_signal(facts, DAYS, train_start=DAYS[0],
                           validation_segments=[(DAYS[9], DAYS[13])], rules=RULES)
    assert result["status"] == "insufficient_samples"
    assert result["samples"]["scope"] == "统计区间"
    assert result["samples"]["required_events"] == RULES.min_events
    assert result["samples"]["required_days"] == RULES.min_days
    assert "统计区间" in result["reason"] and "门槛要求" in result["reason"]
    assert result["samples"]["outside_window_events"] == 2
    assert "整个基准区间共 2 次触发" in result["reason"]


def test_flat_signal_is_no_edge_not_missing_data():
    """恒真信号没有 false→true 边沿, 不能报成"样本不足/数据不足"。"""
    result = _evaluate(_synthetic(lambda _: True))
    assert result["status"] == "insufficient_samples"
    assert result["samples"]["true_share"] == 1.0
    assert "恒为真" in result["reason"] and "没有 false→true 的触发边沿" in result["reason"]
    assert "门槛要求" not in result["reason"]


def test_whole_window_needs_no_training_start():
    """初检不切训练段时 train_start 为空, 统计区间可以就是整个窗口。"""
    facts = _synthetic(lambda day: day == DAYS[0])
    result = assess_signal(facts, DAYS, train_start=None,
                           validation_segments=[(DAYS[0], DAYS[-1])], rules=RULES)
    assert result["train"] is None
    # 首根没有前一根可比较: 未知的前态不算 false→true 的边沿。
    assert result["validation"]["3"]["eligible_events"] == 0
    assert result["samples"]["start"] == DAYS[0].isoformat()


def test_signal_prev_decides_the_first_bar_edge():
    """窗口外最后一根为真时, 窗口首日不是新触发; 为假时才是。"""
    facts = _synthetic(lambda day: day == DAYS[0])
    span = [(DAYS[0], DAYS[-1])]
    carried = assess_signal(facts.with_columns(pl.lit(True).alias("signal_prev")), DAYS,
                            train_start=None, validation_segments=span, rules=RULES)
    quiet = assess_signal(facts.with_columns(pl.lit(False).alias("signal_prev")), DAYS,
                          train_start=None, validation_segments=span, rules=RULES)
    assert quiet["validation"]["3"]["eligible_events"] == 2
    assert quiet["validation"]["3"]["mean"] == pytest.approx(0.1)
    assert carried["validation"]["3"]["eligible_events"] == 0

