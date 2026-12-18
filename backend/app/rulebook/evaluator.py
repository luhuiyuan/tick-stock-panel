"""规则/信号评估：单规则统计、交易可行性、流动性、留出验证与准入门槛判定。"""
from __future__ import annotations

import itertools
import math
from datetime import date
from statistics import NormalDist

import polars as pl

from app.rulebook.dsl import (
    hard_rule_pass_expr,
    rule_hit_expr,
    rule_score_expr,
)

ROUNDTRIP_BASE_COST = 0.00225  # 默认佣金双边+印花税约 0.15% + 滑点 0.2% 近似（仅用于统计）


def _safe_float(x) -> float | None:
    if x is None:
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _mean(series: pl.Series) -> float | None:
    if series is None or series.len() == 0:
        return None
    s = series.drop_nulls()
    return _safe_float(s.mean()) if s.len() else None


def _tstat(values: list[float]) -> float | None:
    vals = [v for v in values if v is not None and math.isfinite(v)]
    n = len(vals)
    if n < 2:
        return None
    mean = sum(vals) / n
    var = sum((v - mean) ** 2 for v in vals) / (n - 1)
    std = math.sqrt(var)
    if std <= 1e-12:
        return 0.0 if abs(mean) <= 1e-12 else (999.0 if mean > 0 else -999.0)
    return mean / std * math.sqrt(n)


def _spearman(xs: list[float], ys: list[float]) -> float | None:
    pairs = [(x, y) for x, y in zip(xs, ys, strict=False) if x is not None and y is not None
             and math.isfinite(x) and math.isfinite(y)]
    n = len(pairs)
    if n < 3:
        return None

    def _rank(vals: list[float]) -> list[float]:
        order = sorted(range(n), key=lambda i: vals[i])
        ranks = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and vals[order[j + 1]] == vals[order[i]]:
                j += 1
            avg = (i + j) / 2.0 + 1
            for k in range(i, j + 1):
                ranks[order[k]] = avg
            i = j + 1
        return ranks

    rx, ry = _rank([p[0] for p in pairs]), _rank([p[1] for p in pairs])
    mx, my = sum(rx) / n, sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=False))
    dx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    dy = math.sqrt(sum((b - my) ** 2 for b in ry))
    return num / (dx * dy) if dx > 0 and dy > 0 else None


def _daily_corr(rows: list[tuple[float, float]]) -> float | None:
    return _spearman([r[0] for r in rows], [r[1] for r in rows])


def _turnover(dates_sets: list[set[str]]) -> float:
    if len(dates_sets) < 2:
        return 0.0
    changes = []
    for prev, cur in itertools.pairwise(dates_sets):
        if not cur:
            continue
        changes.append(1.0 - (len(prev & cur) / len(cur)))
    return sum(changes) / len(changes) if changes else 0.0


def _window_filter(df: pl.DataFrame, start: date | None, end: date | None) -> pl.DataFrame:
    if df.is_empty():
        return df
    out = df
    if start is not None:
        out = out.filter(pl.col("date") >= start)
    if end is not None:
        out = out.filter(pl.col("date") <= end)
    return out


def evaluate_rule(
    df: pl.DataFrame,
    rule: dict,
    cfg: dict,
    *,
    start: date | None = None,
    end: date | None = None,
    horizon: int = 5,
) -> dict:
    """在给定特征+前向收益面板上评估单条规则/信号（绝对收益口径）。"""
    fwd = f"fwd_{horizon}"
    rtype = rule.get("type")
    result: dict = {
        "rule_id": rule.get("id"), "type": rtype, "horizon": horizon,
        "window_start": str(start) if start else None, "window_end": str(end) if end else None,
        "data_note": cfg.get("data_note", ""),
        "data_limits": {
            "no_historical_st_or_delist": True,
            "limit_pct": "板块默认幅度（10%/20%/30%），不识别历史 ST 5%",
            "adjustment": "复权价用于指标与收益计算；绝对价格阈值使用不复权原始价；涨跌停使用不复权价",
        },
    }
    if rtype == "risk_sell" or df.is_empty() or fwd not in df.columns:
        result.update({"sample_count": 0, "passed": False, "reasons": ["风控类不参与统计排名或数据为空"]})
        return result
    w = _window_filter(df, start, end)
    if w.is_empty():
        result.update({"sample_count": 0, "reasons": ["评估窗口无数据"]})
        return result

    # 规则求值
    if rtype == "hard_rule":
        kept = hard_rule_pass_expr(rule)
        w = w.with_columns(kept.alias("_kept"), kept.alias("_hit"), pl.lit(1.0).alias("_score"))
    else:
        w = w.with_columns(
            rule_hit_expr(rule).alias("_hit"),
            rule_score_expr(rule).alias("_score"),
        )
    raw_hits = w.filter(pl.col("_hit")).height

    # 流动性门槛（单规则统计口径：过滤流动性不足样本）
    min_amount = float(cfg.get("liquidity_min_amount", 0.0) or 0.0)
    if "avg_amount_5d" in w.columns and min_amount > 0:
        w = w.with_columns((pl.col("avg_amount_5d").fill_null(0.0) >= min_amount).alias("_liquid"))
    else:
        w = w.with_columns(pl.lit(True).alias("_liquid"))
    liquid_hits = w.filter(pl.col("_hit") & pl.col("_liquid")).height

    valid = w.filter(pl.col(fwd).is_not_null())
    tradable_hits = valid.filter(pl.col("_hit") & pl.col("_liquid")).height
    result["raw_hit_count"] = raw_hits
    result["feasible_ratio"] = round(tradable_hits / raw_hits, 4) if raw_hits else None
    result["liquid_hit_ratio"] = round(liquid_hits / raw_hits, 4) if raw_hits else None

    if rtype in ("buy_signal", "sell_signal"):
        hit_rows = valid.filter(pl.col("_hit") & pl.col("_liquid"))
        nonhit_rows = valid.filter(~pl.col("_hit") & pl.col("_liquid"))
        sample = hit_rows.height
        mean_ret = _mean(hit_rows[fwd]) if sample else None
        nonhit_mean = _mean(nonhit_rows[fwd]) if nonhit_rows.height else None
        if mean_ret is not None:
            hit_win = hit_rows[fwd] > 0
            win_rate = _safe_float(hit_win.mean())
            wins = hit_rows.filter(pl.col(fwd) > 0)[fwd]
            losses = hit_rows.filter(pl.col(fwd) < 0)[fwd]
            avg_win = _mean(wins)
            avg_loss = _mean(losses)
            profit_factor = None
            if avg_win is not None and avg_loss is not None and avg_loss != 0:
                profit_factor = abs(avg_win / avg_loss)
        else:
            win_rate = avg_win = avg_loss = profit_factor = None
        if rtype == "sell_signal" and mean_ret is not None:
            primary = -mean_ret
            win_rate = _safe_float((hit_rows[fwd] < 0).mean())
            contrast = (nonhit_mean - mean_ret) if nonhit_mean is not None else None
        else:
            primary = mean_ret
            contrast = (mean_ret - nonhit_mean) if (mean_ret is not None and nonhit_mean is not None) else None
        daily_hit = hit_rows.group_by("date").agg(pl.col(fwd).mean().alias("m")).sort("date")["m"].to_list()
        t_stat = _tstat(daily_hit) if sample else None
        cost = float(cfg.get("commission_pct", 0.00025)) * 2 + float(cfg.get("stamp_tax_pct", 0.001)) + float(cfg.get("slippage_pct", 0.002))
        net = (primary - cost) if primary is not None else None
        horizons: dict[str, dict] = {}
        for h in cfg.get("horizons", [1, 5, 10, 20]):
            fh = f"fwd_{h}"
            if fh in valid.columns:
                hr = valid.filter(pl.col("_hit") & pl.col("_liquid"))
                horizons[str(h)] = {"mean_return": _mean(hr[fh]) if hr.height else None, "samples": hr.height}
        result.update({
            "sample_count": sample,
            "mean_return": mean_ret,
            "primary_return": primary,
            "nonhit_mean": nonhit_mean,
            "contrast": contrast,
            "win_rate": win_rate,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "profit_factor": profit_factor,
            "t_stat": t_stat,
            "net_return": net,
            "gross_return": mean_ret,
            "turnover": 0.0,
            "horizons": horizons,
            "direction": -1 if rtype == "sell_signal" else 1,
        })
        return result

    # 选股规则（硬/软）
    high_rows = valid.filter(pl.col("_hit") & pl.col("_liquid")) if rtype == "soft_rule" else valid.filter(pl.col("_kept") & pl.col("_liquid"))
    low_rows = valid.filter(~pl.col("_hit") & pl.col("_liquid")) if rtype == "soft_rule" else valid.filter(~pl.col("_kept") & pl.col("_liquid"))
    sample = high_rows.height
    high_mean = _mean(high_rows[fwd]) if high_rows.height else None
    low_mean = _mean(low_rows[fwd]) if low_rows.height else None
    discrimination = (high_mean - low_mean) if (high_mean is not None and low_mean is not None) else None
    win_rate = _safe_float((high_rows[fwd] > 0).mean()) if sample else None
    # 每日多空差序列 t 统计（重叠样本按日聚合，不把重叠持有当独立样本）
    daily_diff = (
        valid.filter(pl.col("_liquid"))
        .with_columns(pl.when(pl.col("_hit") if rtype == "soft_rule" else pl.col("_kept"))
                      .then(pl.col(fwd)).otherwise(None).alias("_hi"),
                      pl.when(~(pl.col("_hit") if rtype == "soft_rule" else pl.col("_kept")))
                      .then(pl.col(fwd)).otherwise(None).alias("_lo"))
        .group_by("date").agg((pl.col("_hi").mean() - pl.col("_lo").mean()).alias("d"))
        .sort("date")["d"].to_list()
    )
    t_stat = _tstat(daily_diff) if sample else None
    # 换手与扣费
    if rtype == "soft_rule":
        sel = valid.filter(pl.col("_hit") & pl.col("_liquid"))
    else:
        sel = valid.filter(pl.col("_kept") & pl.col("_liquid"))
    daily_sets = [set(sel.filter(pl.col("date") == d)["symbol"].to_list())
                  for d in sel["date"].unique().sort().to_list()] if sel.height else []
    turnover = _turnover(daily_sets)
    cost = float(cfg.get("commission_pct", 0.00025)) * 2 + float(cfg.get("stamp_tax_pct", 0.001)) + float(cfg.get("slippage_pct", 0.002))
    # 5 日持有期的日均换手成本近似：turnover(日) * 成本 * horizon
    net_return = (high_mean - turnover * cost * horizon) if high_mean is not None else None

    rank_ic = icir = monotonicity = None
    layer_returns: list[float] | None = None
    if rtype == "soft_rule":
        ic_rows = valid.filter(pl.col("_liquid"))
        # 每日 RankIC：按日对 score 与 fwd 做 Spearman
        ics: list[float] = []
        for d in ic_rows["date"].unique().sort().to_list():
            day = ic_rows.filter(pl.col("date") == d)
            if day.height >= 3:
                ic = _spearman(day["_score"].to_list(), day[fwd].to_list())
                if ic is not None:
                    ics.append(ic)
        rank_ic = sum(ics) / len(ics) if ics else None
        if len(ics) >= 2:
            m = rank_ic or 0.0
            sd = math.sqrt(sum((v - m) ** 2 for v in ics) / (len(ics) - 1))
            icir = m / sd if sd > 1e-12 else None
        # 5 层分层：按日 score 百分位分桶后汇总平均收益
        ranked = ic_rows.with_columns(
            ((pl.col("_score").rank(method="average").over("date") / pl.col("_score").count().over("date")) * 5)
            .ceil().clip(1, 5).cast(pl.Int8).alias("_bucket")
        )
        buckets = ranked.group_by("_bucket").agg(pl.col(fwd).mean().alias("r")).sort("_bucket")
        layer_returns = [_safe_float(x) or 0.0 for x in buckets["r"].to_list()]
        if len(layer_returns) == 5:
            monotonicity = _spearman([float(i) for i in range(5)], layer_returns)
        elif discrimination is not None and abs(discrimination) > 1e-12:
            # 二值软规则（如单条件命中/不命中）分层退化：按多空方向给出 ±1 的单调性
            monotonicity = 1.0 if discrimination > 0 else -1.0
    elif rtype == "hard_rule":
        # 硬规则：保留组相对剔除组的区分度；分层无连续得分，设为符号一致 ±1
        monotonicity = 1.0 if discrimination and discrimination > 0 else (-1.0 if discrimination and discrimination < 0 else None)

    # 新进名单：每天相对前一日新进入的标的数量与后续收益
    newly_entered: list[float] = []
    if sel.height:
        sel_dates = sel["date"].unique().sort().to_list()
        sel_by_date = {d: sel.filter(pl.col("date") == d) for d in sel_dates}
        for prev_d, cur_d in itertools.pairwise(sel_dates):
            prev_syms = set(sel_by_date[prev_d]["symbol"].to_list())
            new_rows = sel_by_date[cur_d].filter(~pl.col("symbol").is_in(list(prev_syms)))
            if new_rows.height:
                newly_entered.extend([v for v in new_rows[fwd].to_list() if v is not None])

    horizons: dict[str, dict] = {}
    for h in cfg.get("horizons", [1, 5, 10, 20]):
        fh = f"fwd_{h}"
        if fh in valid.columns:
            hi = _mean(valid.filter(pl.col("_hit") & pl.col("_liquid"))[fh]) if rtype == "soft_rule" else _mean(valid.filter(pl.col("_kept") & pl.col("_liquid"))[fh])
            lo = _mean(valid.filter(~pl.col("_hit") & pl.col("_liquid"))[fh]) if rtype == "soft_rule" else _mean(valid.filter(~pl.col("_kept") & pl.col("_liquid"))[fh])
            horizons[str(h)] = {
                "high_mean": hi, "low_mean": lo,
                "discrimination": (hi - lo) if (hi is not None and lo is not None) else None,
            }

    result.update({
        "sample_count": sample,
        "high_mean": high_mean,
        "low_mean": low_mean,
        "selected_return": high_mean,
        "discrimination": discrimination,
        "win_rate": win_rate,
        "t_stat": t_stat,
        "rank_ic": rank_ic,
        "icir": icir,
        "monotonicity": monotonicity,
        "layer_returns": layer_returns,
        "turnover": turnover,
        "gross_return": high_mean,
        "net_return": net_return,
        "newly_entered_mean": (sum(newly_entered) / len(newly_entered)) if newly_entered else None,
        "newly_entered_samples": len(newly_entered),
        "horizons": horizons,
        "direction": 1,
    })
    return result


def required_t_threshold(cfg: dict, total_attempts: int) -> float:
    base = max(float(cfg.get("multiple_testing_base_t", 1.2)), float(cfg.get("min_t_stat", 0.5)))
    extra = 0.25 * math.log(max(1, total_attempts))
    # 双侧显著性正态分位数随累计尝试次数做 Bonferroni 收紧；不再被上限封顶。
    z = NormalDist().inv_cdf(1 - 0.05 / (2 * max(1, total_attempts)))
    return round(max(base + extra, z), 3)


def judge_candidate(
    rule: dict, metrics: dict, holdout: dict, cfg: dict, total_attempts: int,
    portfolio: dict | None = None,
) -> tuple[bool, list[str], dict]:
    """按准入门槛判定；返回 (passed, reasons, thresholds)。"""
    rtype = rule.get("type")
    if rtype == "risk_sell":
        return False, ["风控类不参与统计准入"], {}
    thresholds = {
        "min_samples": float(cfg.get("min_eval_samples", 30)),
        "min_discrimination": float(cfg.get("min_discrimination", 0.001)),
        "min_rank_ic": float(cfg.get("min_rank_ic", 0.005)),
        "min_icir": float(cfg.get("min_icir", 0.0)),
        "min_t_stat": float(cfg.get("min_t_stat", 0.5)),
        "min_monotonicity": float(cfg.get("min_monotonicity", 0.3)),
        "min_win_rate": float(cfg.get("min_win_rate", 0.48)),
        "min_net_return": float(cfg.get("min_net_return", 0.0)),
        "required_t": max(required_t_threshold(cfg, total_attempts), float(cfg.get("min_t_stat", 0.5))),
        "total_attempts": int(total_attempts),
        "min_portfolio_return": float(cfg.get("min_portfolio_return", -0.10)),
        "min_portfolio_sharpe": float(cfg.get("min_portfolio_sharpe", -1.0)),
    }
    reasons: list[str] = []
    s = int(metrics.get("sample_count") or 0)
    if s < thresholds["min_samples"]:
        reasons.append(f"样本量不足({s}<{int(thresholds['min_samples'])})")
    t = metrics.get("t_stat")
    if t is None or t < thresholds["required_t"]:
        reasons.append(f"t 统计量不显著({t if t is None else round(t, 2)}<{thresholds['required_t']})")
    if rtype == "hard_rule":
        d = metrics.get("discrimination")
        if d is None or d <= thresholds["min_discrimination"]:
            reasons.append(f"区分度不足({d})")
        net = metrics.get("net_return")
        if net is None or net < thresholds["min_net_return"]:
            reasons.append(f"扣费后收益不达标({net}<{thresholds['min_net_return']})")
        hd = holdout.get("discrimination")
        if hd is None or hd <= 0:
            reasons.append("留出窗口区分度未转正")
    elif rtype == "soft_rule":
        d = metrics.get("discrimination")
        if d is None or d <= thresholds["min_discrimination"]:
            reasons.append(f"区分度不足({d})")
        ic = metrics.get("rank_ic")
        if ic is None or ic < thresholds["min_rank_ic"]:
            reasons.append(f"RankIC 不足({ic})")
        icir = metrics.get("icir")
        # 二值软规则 IC 序列可能方差为 0，ICIR 无定义；仅当显式设置正门槛时才要求 ICIR 存在。
        if (icir is not None and icir < thresholds["min_icir"]) or (
            icir is None and thresholds["min_icir"] > 0
        ):
            reasons.append(f"ICIR 不足({icir})")
        mono = metrics.get("monotonicity")
        if mono is None or mono < thresholds["min_monotonicity"]:
            reasons.append(f"分层单调性不足({mono})")
        net = metrics.get("net_return")
        if net is None or net < thresholds["min_net_return"]:
            reasons.append(f"扣费后收益为负({net})")
        hd = holdout.get("discrimination")
        if hd is None or hd <= 0:
            reasons.append("留出窗口区分度未转正")
    elif rtype in ("buy_signal", "sell_signal"):
        pr = metrics.get("primary_return")
        if pr is None or pr <= 0:
            reasons.append(f"触发后主指标为负({pr})")
        wr = metrics.get("win_rate")
        if wr is None or wr < thresholds["min_win_rate"]:
            reasons.append(f"胜率不足({wr})")
        c = metrics.get("contrast")
        if c is None or c <= 0:
            reasons.append(f"未跑赢同池未命中组({c})")
        net = metrics.get("net_return")
        if net is None or net < thresholds["min_net_return"]:
            reasons.append(f"扣费后主指标不达标({net}<{thresholds['min_net_return']})")
        hp = holdout.get("primary_return")
        if hp is None or hp <= 0:
            reasons.append("留出窗口主指标为负或缺失")
        hnet = holdout.get("net_return")
        if hnet is not None and hnet < thresholds["min_net_return"]:
            reasons.append(f"留出窗口扣费后主指标不达标({hnet}<{thresholds['min_net_return']})")
    # 组合回测复核（开发窗口内以「生效规则 + 候选」跑带成本组合模拟）
    if portfolio is not None and rtype != "risk_sell":
        pm = portfolio.get("metrics") or {}
        if portfolio.get("status") != "ok":
            reasons.append(f"组合回测复核未执行({portfolio.get('reason') or '未知原因'})")
        else:
            pret = pm.get("total_return")
            if pret is None or float(pret) < thresholds["min_portfolio_return"]:
                reasons.append(f"组合回测复核收益不达标({pret}<{thresholds['min_portfolio_return']})")
            psh = pm.get("sharpe")
            if psh is None or float(psh) < thresholds["min_portfolio_sharpe"]:
                reasons.append(f"组合回测复核夏普不达标({psh}<{thresholds['min_portfolio_sharpe']})")
    return len(reasons) == 0, reasons, thresholds


def holdout_check_passed(rule: dict, metrics: dict, holdout: dict, cfg: dict) -> bool:
    """样本外留出窗口复核，与 judge_candidate 的留出判定口径保持一致。"""
    rtype = rule.get("type")
    if rtype == "risk_sell" or not isinstance(holdout, dict):
        return False
    if rtype in ("hard_rule", "soft_rule"):
        hd = holdout.get("discrimination")
        return hd is not None and hd > 0
    if rtype in ("buy_signal", "sell_signal"):
        hp = holdout.get("primary_return")
        if hp is None or hp <= 0:
            return False
        hnet = holdout.get("net_return")
        return hnet is None or hnet >= float(cfg.get("min_net_return", 0.0))
    return False
