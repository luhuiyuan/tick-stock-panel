"""Standard signal assessment on frozen, point-in-time daily input facts.

The input producer must supply the complete dated universe, never today's listing
or ST flags. A null eligibility is unknown; a null price is not a zero return.

Only absolute post-trigger returns are reported, with no benchmark: the numbers
answer "if I take this signal once, what happens". Events are weighted equally,
and the direction split is aggregated over that same event set, so
``up_share * up_avg + down_share * down_avg`` reconstructs ``mean`` exactly.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import date
from itertools import pairwise

import polars as pl

HORIZONS = (1, 3, 5)


@dataclass(frozen=True)
class SignalAssessmentRules:
    min_events: int
    min_days: int
    min_coverage: float
    min_segment_days: int

    def __post_init__(self) -> None:
        if min(self.min_events, self.min_days, self.min_segment_days) < 1:
            raise ValueError("初检样本门槛必须大于零")
        if not 0 < self.min_coverage <= 1:
            raise ValueError("初检覆盖率门槛无效")


def rules_from(raw: Mapping[str, object]) -> SignalAssessmentRules:
    """Frozen configs written before the direction/edge rules were dropped stay readable."""
    known = {field.name for field in fields(SignalAssessmentRules)}
    return SignalAssessmentRules(**{key: value for key, value in raw.items() if key in known})


def _price(column: str, *, allow_zero: bool = False) -> pl.Expr:
    value = pl.col(column).cast(pl.Float64)
    valid = value >= 0 if allow_zero else value > 0
    return pl.when(value.is_finite() & valid).then(value)


def _incomplete(reason: str) -> dict:
    return {"status": "insufficient_data", "reason": reason}


def assess_signal(
    facts: pl.DataFrame,
    calendar: Sequence[date],
    *,
    train_start: date | None,
    validation_segments: Sequence[tuple[date, date]],
    rules: SignalAssessmentRules,
    training_only: bool = False,
    on_events: Callable[[pl.DataFrame], None] | None = None,
) -> dict:
    """Positions are not simulated. Each event is measured on its own return only.

    `eligible` encodes listing age, risk warning and trigger-day suspension using
    dated facts. `entry_open` is present only on days with a trustworthy open.
    `closing_value` uses the actual close or a verified suspension/exit valuation
    on that date, all on the same price basis. Provide earlier rows for warm-up.

    `train_start=None` means there is no separate training window: the reported
    figures describe the whole validation span. Only threshold scanning fits
    parameters and therefore always passes a real training start.
    """
    days = list(calendar)
    if not days or days != sorted(set(days)):
        raise ValueError("交易日历为空、重复或乱序")
    if train_start is None and training_only:
        raise ValueError("训练段打分必须给定训练段起点")
    segments = list(validation_segments)
    if (
        not segments
        or any(start not in days or end not in days or start > end for start, end in segments)
        or any(left[1] >= right[0] for left, right in pairwise(segments))
    ):
        raise ValueError("初检窗口未冻结在互不重叠的有效交易日上")
    if train_start is not None and (train_start not in days or train_start >= segments[0][0]):
        raise ValueError("初检训练段起点必须早于统计区间")
    train_end = days[days.index(segments[0][0]) - 1] if train_start is not None else None
    required = {"symbol", "date", "eligible", "signal", "entry_open", "closing_value"}
    if facts.is_empty() or not required <= set(facts.columns):
        return _incomplete("缺少逐日历史资格、信号或价格事实")
    if (
        facts.select("symbol", "date").null_count().row(0) != (0, 0)
        or facts.select("symbol", "date").is_duplicated().any()
        or facts.filter(~pl.col("date").is_in(days)).height
    ):
        raise ValueError("历史事实证券日期键为空、重复或不在交易日历内")
    windows = [(train_start, train_end)] if train_start is not None else []
    if not training_only:
        windows.extend(segments)
    reference_days = set().union(*(set(days[days.index(a):days.index(b) + 1]) for a, b in windows))
    reference = facts.filter(pl.col("date").is_in(reference_days))
    if reference["eligible"].null_count() or set(reference["date"].unique()) != reference_days:
        return _incomplete("历史资格或交易日覆盖不足")
    facts = facts.sort("symbol", "date")
    # Edge detection looks at the previous bar; the first bar has none, so a signal that was
    # already true before the window would otherwise be counted as a fresh trigger on day one.
    # Callers that load pre-window history pass `signal_prev` for exactly that first bar.
    previous = pl.col("signal").forward_fill().shift().over("symbol")
    if "signal_prev" in facts.columns:
        first_bar = pl.col("date") == pl.col("date").min().over("symbol")
        previous = pl.when(first_bar).then(pl.col("signal_prev").fill_null(False)).otherwise(previous)
    facts = facts.with_columns(
        (pl.col("signal") & ~previous).fill_null(False).alias("event"),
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

    def measure(h: int, windows: Sequence[tuple[date, date]], *, export=False) -> dict:
        allowed = pl.any_horizontal([
            (pl.col("date") >= start) & (pl.col("end_day") <= end) for start, end in windows
        ])
        frame = labels[h].filter(allowed)
        ret = pl.col("return")
        # Coverage only guards label quality now; nothing is compared against a pool average.
        pool = frame.group_by("date").agg((ret.count() / pl.len()).alias("pool_coverage"))
        events = frame.filter(pl.col("event")).join(pool, on="date", validate="m:1")
        valid = events.filter(ret.is_not_null() & (pl.col("pool_coverage") >= rules.min_coverage))
        if export and on_events is not None:
            reason = (
                pl.when(pl.col("_open").is_null()).then(pl.lit("missing_entry"))
                .when(pl.col("_value").is_null()).then(pl.lit("missing_valuation"))
                .when(ret.is_null()).then(pl.lit("invalid_return"))
                .when(pl.col("pool_coverage") < rules.min_coverage).then(pl.lit("low_pool_coverage"))
                .otherwise(None)
            )
            scoped = events.with_columns(reason.alias("reason")).select(
                "symbol", "date", "entry_day", "end_day", "return", "reason",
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
        stats = valid.select(
            ret.mean().alias("mean"),
            (ret > 0).mean().alias("up_share"),
            (ret < 0).mean().alias("down_share"),
            (ret == 0).mean().alias("flat_share"),
            pl.when(ret > 0).then(ret).mean().alias("up_avg"),
            pl.when(ret < 0).then(ret).mean().alias("down_avg"),
        ).row(0, named=True)
        up_avg, down_avg = stats.pop("up_avg"), stats.pop("down_avg")
        return {
            **stats, "up_avg": up_avg, "down_avg": down_avg,
            # Break-even shape: how much an average winner pays for an average loser.
            "up_down_ratio": up_avg / -down_avg if up_avg is not None and down_avg else None,
            "eligible_events": events.height, "valid_events": valid.height,
            "trigger_days": valid["date"].n_unique(),
            "coverage": valid.height / events.height if events.height else None,
        }

    def sufficient(metrics: dict, days_needed: int, events_needed: int) -> str | None:
        if metrics["coverage"] is not None and metrics["coverage"] < rules.min_coverage:
            return "insufficient_data"
        if metrics["valid_events"] < events_needed or metrics["trigger_days"] < days_needed:
            return "insufficient_samples"
        return None

    def shortfall(scope: str, span: tuple[date, date], metrics: dict,
                  days_needed: int, events_needed: int) -> tuple[dict, str]:
        """样本不足时必须说清是哪一段、差多少, 否则页面只剩一句"样本不足"。"""
        detail = {
            "scope": scope, "start": span[0].isoformat(), "end": span[1].isoformat(),
            "valid_events": metrics["valid_events"], "eligible_events": metrics["eligible_events"],
            "trigger_days": metrics["trigger_days"],
            "required_events": events_needed, "required_days": days_needed,
        }
        text = (f"{scope} {detail['start']}~{detail['end']} 仅 {detail['trigger_days']} 个触发日、"
                f"{detail['eligible_events']} 个触发（其中 {detail['valid_events']} 个有完整 3 日收益），"
                f"门槛要求 ≥{days_needed} 个触发日、≥{events_needed} 个事件")
        return detail, text

    def whole_window(metrics_scope: dict) -> str:
        # 用 eligible_events 判断"有没有触发": valid_events 还要求 3 日收益已实现,
        # 末尾几天的触发会被当成 0, 不能据此说"从未成立"。
        if not metrics_scope["eligible_events"]:
            return "; 全窗口 0 个触发事件, 信号条件在现有行情上从未同时成立"
        return (f"; 全窗口仅 {metrics_scope['eligible_events']} 个触发事件、"
                f"{metrics_scope['trigger_days']} 个触发日（其中 {metrics_scope['valid_events']} 个有完整 3 日收益）, "
                "属信号本身极稀有而非缺数据")

    def flat_signal() -> tuple[str, dict] | None:
        """恒真/恒假的信号没有触发边沿, 成因与"样本少"完全不同, 必须分开说明。"""
        scope = facts.filter(pl.col("eligible")) if "eligible" in facts.columns else facts
        known = scope["signal"].drop_nulls()
        if not known.len():
            return None
        share = float(known.mean())
        detail = {"true_share": round(share, 6), "known_rows": known.len()}
        if share >= 0.999:
            return (f"信号在评估窗口内几乎恒为真（真值占比 {share:.1%}），没有 false→true 的触发边沿；"
                    "条件阈值过松或缺少区分度，不是数据不足。", detail)
        if share <= 0.001:
            return (f"信号在评估窗口内几乎恒为假（真值占比 {share:.3%}），条件在现有行情上基本不可达；"
                    "请检查阈值或字段口径，不是数据不足。", detail)
        return None

    train = measure(3, [(train_start, train_end)]) if train_start is not None else None
    # 训练段只用来给扫参候选打分（training_only）；初检是描述统计，不对它设样本门槛。
    if training_only:
        return {"status": "scored", "train": train}
    validation = {str(h): measure(h, segments, export=h == 3) for h in HORIZONS}
    # Per-segment figures are descriptive only: without an edge threshold there is nothing to pass,
    # but a segment backed by a handful of events must not read like a stable one.
    stability = []
    for segment in segments:
        metrics = measure(3, [segment])
        stability.append({**metrics, "start": segment[0].isoformat(), "end": segment[1].isoformat(),
                          "thin": sufficient(metrics, rules.min_segment_days, 1) == "insufficient_samples"})
    primary = validation["3"]
    status = sufficient(primary, rules.min_days, rules.min_events) or "ok"
    result = {"status": status, "train": train, "validation": validation, "segments": stability}
    if status == "insufficient_samples":
        detail, text = shortfall("统计区间", (segments[0][0], segments[-1][1]), primary,
                                 rules.min_days, rules.min_events)
        if not primary["eligible_events"]:
            # 统计区间 0 触发时，区分「条件不可达」「区间与活跃期错位」和「区间整体偏弱」。
            whole = measure(3, [(segments[0][0], segments[-1][1])])
            total_events = int(facts["event"].sum())
            event_dates = facts.filter(pl.col("event"))["date"]
            if not whole["eligible_events"]:
                if total_events:
                    detail["outside_window_events"] = total_events
                    text += (f"; 但整个基准区间共 {total_events} 次触发"
                             f"（{event_dates.min()}~{event_dates.max()}），均落在统计区间之外，"
                             "属区间与信号活跃期错位，不是缺数据")
                elif (flat := flat_signal()):
                    text, extra = flat
                    detail.update(extra)
                else:
                    text += "; 全窗口 0 个触发事件, 信号条件在现有行情上从未同时成立"
            else:
                text += whole_window(whole)
        result["samples"] = detail
        result["reason"] = text
    return result
