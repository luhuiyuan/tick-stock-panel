"""Standard signal assessment on frozen, point-in-time daily input facts.

The input producer must supply the complete dated universe, never today's listing
or ST flags. A null eligibility is unknown; a null price is not a zero return.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import pairwise

import polars as pl

HORIZONS = (1, 3, 5)


@dataclass(frozen=True)
class SignalAssessmentRules:
    min_events: int
    min_days: int
    min_coverage: float
    min_excess: float
    min_hit_rate: float
    min_segment_days: int
    min_supporting_segments: int

    def __post_init__(self) -> None:
        if min(self.min_events, self.min_days, self.min_segment_days, self.min_supporting_segments) < 1:
            raise ValueError("初检样本门槛必须大于零")
        if not (0 < self.min_coverage <= 1 and 0.5 <= self.min_hit_rate <= 1 and 0 <= self.min_excess < 1):
            raise ValueError("初检收益、覆盖或命中门槛无效")


def _price(column: str, *, allow_zero: bool = False) -> pl.Expr:
    value = pl.col(column).cast(pl.Float64)
    valid = value >= 0 if allow_zero else value > 0
    return pl.when(value.is_finite() & valid).then(value)


def _incomplete(reason: str) -> dict:
    return {"status": "insufficient_data", "reason": reason, "direction": None}


def assess_signal(
    facts: pl.DataFrame,
    calendar: Sequence[date],
    *,
    train_start: date,
    validation_segments: Sequence[tuple[date, date]],
    rules: SignalAssessmentRules,
    training_only: bool = False,
    on_events: Callable[[pl.DataFrame], None] | None = None,
) -> dict:
    """Positions are not simulated. Compare each event to its trigger-day pool.

    `eligible` encodes listing age, risk warning and trigger-day suspension using
    dated facts. `entry_open` is present only on days with a trustworthy open.
    `closing_value` uses the actual close or a verified suspension/exit valuation
    on that date, all on the same price basis. Provide earlier rows for warm-up.
    """
    days = list(calendar)
    if not days or days != sorted(set(days)):
        raise ValueError("交易日历为空、重复或乱序")
    segments = list(validation_segments)
    if (
        not segments or train_start not in days or not train_start < segments[0][0]
        or any(start not in days or end not in days or start > end for start, end in segments)
        or any(left[1] >= right[0] for left, right in pairwise(segments))
        or rules.min_supporting_segments > len(segments)
    ):
        raise ValueError("初检窗口未冻结在互不重叠的有效交易日上")
    train_end = days[days.index(segments[0][0]) - 1]
    required = {"symbol", "date", "eligible", "signal", "entry_open", "closing_value"}
    if facts.is_empty() or not required <= set(facts.columns):
        return _incomplete("缺少逐日历史资格、信号或价格事实")
    if (
        facts.select("symbol", "date").null_count().row(0) != (0, 0)
        or facts.select("symbol", "date").is_duplicated().any()
        or facts.filter(~pl.col("date").is_in(days)).height
    ):
        raise ValueError("历史事实证券日期键为空、重复或不在交易日历内")
    windows = [(train_start, train_end)]
    if not training_only:
        windows.extend(segments)
    reference_days = set().union(*(set(days[days.index(a):days.index(b) + 1]) for a, b in windows))
    reference = facts.filter(pl.col("date").is_in(reference_days))
    if reference["eligible"].null_count() or set(reference["date"].unique()) != reference_days:
        return _incomplete("历史资格或交易日覆盖不足")
    facts = facts.sort("symbol", "date").with_columns(
        (pl.col("signal") & ~pl.col("signal").forward_fill().shift().over("symbol"))
        .fill_null(False).alias("event"),
    )
    eligible = facts.filter(pl.col("eligible"))
    prices = facts.select("symbol", "date", _price("entry_open").alias("_open"),
                          _price("closing_value", allow_zero=True).alias("_value"))
    labels: dict[int, pl.DataFrame] = {}
    for h in ((3,) if training_only else HORIZONS):
        targets = pl.DataFrame({"date": days[:-h], "entry_day": days[1:len(days) - h + 1], "end_day": days[h:]},
                               schema={"date": pl.Date, "entry_day": pl.Date, "end_day": pl.Date})
        frame = eligible.join(targets, on="date", how="inner", validate="m:1")
        frame = frame.join(prices.select("symbol", pl.col("date").alias("entry_day"), "_open"),
                           on=["symbol", "entry_day"], how="left", validate="m:1")
        frame = frame.join(prices.select("symbol", pl.col("date").alias("end_day"), "_value"),
                           on=["symbol", "end_day"], how="left", validate="m:1")
        result = pl.col("_value") / pl.col("_open") - 1
        labels[h] = frame.with_columns(pl.when(result.is_finite()).then(result).alias("return"))

    def measure(h: int, windows: Sequence[tuple[date, date]], direction: int, *, export=False) -> dict:
        allowed = pl.any_horizontal([
            (pl.col("date") >= start) & (pl.col("end_day") <= end) for start, end in windows
        ])
        frame = labels[h].filter(allowed)
        ret = pl.col("return")
        base = frame.group_by("date").agg(ret.mean().alias("benchmark"), (ret.count() / pl.len()).alias("pool_coverage"))
        events = frame.filter(pl.col("event")).join(base, on="date", validate="m:1")
        valid = events.filter(ret.is_not_null() & (pl.col("pool_coverage") >= rules.min_coverage)).with_columns(
            (ret - pl.col("benchmark")).alias("excess"),
        ).with_columns((pl.col("excess") * direction).alias("corrected"))
        if export and on_events is not None:
            reason = (
                pl.when(pl.col("_open").is_null()).then(pl.lit("missing_entry"))
                .when(pl.col("_value").is_null()).then(pl.lit("missing_valuation"))
                .when(ret.is_null()).then(pl.lit("invalid_return"))
                .when(pl.col("pool_coverage") < rules.min_coverage).then(pl.lit("low_pool_coverage"))
                .otherwise(None)
            )
            scoped = events.with_columns(reason.alias("reason")).select(
                "symbol", "date", "entry_day", "end_day", "return", "benchmark", "reason",
                (ret - pl.col("benchmark")).alias("excess"),
            )
            # Edges with a forward label crossing the validation boundary do not enter its denominator.
            edges = eligible.filter(pl.col("event") & pl.any_horizontal([
                pl.col("date").is_between(start, end) for start, end in windows
            ])).select("symbol", "date")
            on_events(edges.join(scoped.with_columns(pl.lit(True).alias("in_window")),
                                 on=["symbol", "date"], how="left").with_columns(
                pl.when(pl.col("in_window").is_null()).then(pl.lit("outside_window"))
                .otherwise(pl.col("reason")).alias("reason"),
            ).drop("in_window").sort("date", "symbol"))
        agg = valid.group_by("date").agg(
            ret.mean(), pl.col("benchmark").mean(), pl.col("excess").mean(),
            pl.col("corrected").mean(), (pl.col("corrected") > 0).mean().alias("hit_rate"),
        )
        return {
            **agg.select(pl.all().exclude("date").mean()).row(0, named=True),
            "eligible_events": events.height, "valid_events": valid.height, "trigger_days": agg.height,
            "coverage": valid.height / events.height if events.height else None,
            "hit_count": valid.filter(pl.col("corrected") > 0).height,
            "median": agg["corrected"].median(),
            "p25": agg["corrected"].quantile(.25), "p75": agg["corrected"].quantile(.75),
        }

    def sufficient(metrics: dict, days_needed: int, events_needed: int) -> str | None:
        if metrics["coverage"] is not None and metrics["coverage"] < rules.min_coverage:
            return "insufficient_data"
        if metrics["valid_events"] < events_needed or metrics["trigger_days"] < days_needed:
            return "insufficient_samples"
        return None

    train = measure(3, [(train_start, train_end)], 1)
    if status := sufficient(train, rules.min_days, rules.min_events):
        return {"status": status, "direction": None, "train": train}
    if not train["excess"]:
        return {"status": "not_passed", "direction": None, "train": train, "reason": "训练段无法判定方向"}
    direction = 1 if train["excess"] > 0 else -1
    if training_only:
        return {"status": "scored", "direction": direction, "train": train}
    validation = {str(h): measure(h, segments, direction, export=h == 3) for h in HORIZONS}
    stability = [measure(3, [segment], direction) for segment in segments]
    primary = validation["3"]
    status = sufficient(primary, rules.min_days, rules.min_events)
    usable = [segment for segment in stability if sufficient(segment, rules.min_segment_days, 1) is None]
    supporting = sum(segment["corrected"] > 0 for segment in usable)
    if status is None and len(usable) < rules.min_supporting_segments:
        status = "insufficient_data" if any(
            sufficient(segment, rules.min_segment_days, 1) == "insufficient_data" for segment in stability
        ) else "insufficient_samples"
    if status is None:
        status = "passed" if (
            supporting >= rules.min_supporting_segments and primary["corrected"] > rules.min_excess
            and primary["hit_rate"] >= rules.min_hit_rate
        ) else "not_passed"
    return {"status": status, "direction": direction, "train": train, "validation": validation, "segments": stability}
