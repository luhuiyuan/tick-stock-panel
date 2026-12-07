from datetime import date, timedelta

import polars as pl
import pytest

from app.backtest.signal_assessment import SignalAssessmentRules, assess_signal

DAYS = [date(2024, 1, 1) + timedelta(days=i) for i in range(18)]
RULES = SignalAssessmentRules(1, 1, 0.8, 0.01, 0.6, 1, 1)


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


@pytest.mark.parametrize("direction", [1, -1])
def test_edges_direction_pool_and_boundary_purge(direction):
    result = _evaluate(_facts(reverse=direction == -1))
    assert result["status"] == "passed"
    assert result["direction"] == direction
    # Holdout day 16 is a legitimate edge, but cannot be used for the 3d label.
    primary = result["validation"]["3"]
    assert primary["eligible_events"] == primary["valid_events"] == primary["trigger_days"] == 1
    assert primary["benchmark"] == pytest.approx(0.1 * direction)
    assert primary["excess"] == pytest.approx(0.1 * direction)
    assert primary["corrected"] == pytest.approx(0.1)
    assert primary["hit_rate"] == 1
    assert result["validation"]["1"]["eligible_events"] == 2
    assert result["validation"]["5"]["eligible_events"] == 1


def test_unknown_eligibility_and_missing_next_open_are_data_gaps():
    facts = _facts()
    unknown = facts.with_columns(pl.when(pl.col("date") != DAYS[11]).then(pl.col("eligible")).alias("eligible"))
    assert _evaluate(unknown)["status"] == "insufficient_data"
    missing = facts.with_columns(pl.when(pl.col("date") != DAYS[12]).then(pl.col("entry_open")).alias("entry_open"))
    result = _evaluate(missing)
    assert result["status"] == "insufficient_data"
    assert result["validation"]["3"]["eligible_events"] == 1
    assert result["validation"]["3"]["valid_events"] == 0
    assert result["validation"]["3"]["return"] is None


def test_verified_zero_exit_value_is_not_a_missing_valuation():
    facts = _facts(reverse=True).with_columns(
        pl.when((pl.col("symbol") == "A") & (pl.col("date") == DAYS[14]))
        .then(0.0).otherwise(pl.col("closing_value")).alias("closing_value"),
    )
    result = _evaluate(facts)
    assert result["status"] == "passed"
    assert result["validation"]["3"]["return"] == -1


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
