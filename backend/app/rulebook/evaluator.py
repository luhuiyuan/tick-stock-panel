"""过滤规则评估：剔除组 vs 保留组、误杀成本、月度稳定性、池子影响、边际贡献与冗余判定。"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date

import numpy as np
import polars as pl

from app.rulebook.defaults import DEFAULT_SETTINGS


def _safe_float(x) -> float | None:
    if x is None:
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def sanitize(obj):
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: sanitize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize(v) for v in obj]
    if isinstance(obj, (np.floating,)):
        return sanitize(float(obj))
    if isinstance(obj, (np.integer,)):
        return int(obj)
    return obj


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


class FilterWindowAccumulator:
    """单窗口流式累计。

    candidate_expr: 候选规则命中表达式（True=剔除）。
    active_exprs: 已启用规则 {rule_id: 表达式}（不含候选自身，用于重叠率与边际贡献）。
    """

    def __init__(
        self,
        candidate_expr: pl.Expr,
        active_exprs: dict[str, pl.Expr],
        cfg: dict,
        *,
        start: date | None,
        end: date | None,
        horizons: list[int],
        main_horizon: int,
    ):
        self.candidate_expr = candidate_expr
        self.active_exprs = active_exprs
        self.cfg = cfg
        self.start = start
        self.end = end
        self.horizons = horizons
        self.main_horizon = main_horizon
        self.main_col = f"fwd_{main_horizon}"
        # horizon -> sums/counts
        self.h: dict[int, dict] = {
            h: {"removed_sum": 0.0, "removed_n": 0, "kept_sum": 0.0, "kept_n": 0}
            for h in horizons
        }
        self.daily_rows: list[dict] = []
        self.overlap_counts: dict[str, int] = {rid: 0 for rid in active_exprs}
        self.candidate_hits = 0
        # 边际（在其余启用规则保留组内）：候选再剔除组 vs 仍保留组
        self.marginal_hit_sum = 0.0
        self.marginal_hit_n = 0
        self.marginal_keep_sum = 0.0
        self.marginal_keep_n = 0
        # 误杀成本
        self.removed_values: list[np.ndarray] = []
        self.strong_gain_n = 0
        self.strong_gain_sum = 0.0
        self.main_valid_n = 0

    def add(self, df: pl.DataFrame) -> None:
        if df.is_empty() or self.main_col not in df.columns:
            return
        w = df
        if self.start is not None:
            w = w.filter(pl.col("date") >= self.start)
        if self.end is not None:
            w = w.filter(pl.col("date") <= self.end)
        if w.is_empty():
            return
        active_ids = list(self.active_exprs)
        exprs = [self.candidate_expr.fill_null(False).cast(pl.Boolean).alias("_hit")]
        for i, rid in enumerate(active_ids):
            exprs.append(self.active_exprs[rid].fill_null(False).cast(pl.Boolean).alias(f"_a{i}"))
        w = w.with_columns(exprs)
        if active_ids:
            active_union = pl.any_horizontal([pl.col(f"_a{i}") for i in range(len(active_ids))])
        else:
            active_union = pl.lit(False)

        # 多窗口：剔除组 / 保留组平均绝对收益
        for h in self.horizons:
            fwd = f"fwd_{h}"
            if fwd not in w.columns:
                continue
            acc = self.h[h]
            agg = w.filter(pl.col(fwd).is_not_null()).select(
                pl.when(pl.col("_hit")).then(pl.col(fwd)).otherwise(None).sum().alias("rs"),
                pl.col("_hit").sum().alias("rn"),
                pl.when(~pl.col("_hit")).then(pl.col(fwd)).otherwise(None).sum().alias("ks"),
                (~pl.col("_hit")).sum().alias("kn"),
            ).to_dicts()[0]
            acc["removed_sum"] += float(agg["rs"] or 0.0)
            acc["removed_n"] += int(agg["rn"] or 0)
            acc["kept_sum"] += float(agg["ks"] or 0.0)
            acc["kept_n"] += int(agg["kn"] or 0)

        valid = w.filter(pl.col(self.main_col).is_not_null())
        if valid.is_empty():
            return
        self.main_valid_n += valid.height
        self.candidate_hits += int(valid.filter(pl.col("_hit")).height)

        # 日度聚合（月度稳定性、每日剔除比例、池子规模）
        with_active = valid.with_columns(
            active_union.alias("_active_hit"),
        ).with_columns(
            (pl.col("_active_hit") | pl.col("_hit")).alias("_combined_hit"),
            (~pl.col("_active_hit")).alias("_active_kept"),
        )
        daily = with_active.group_by("date").agg(
            pl.len().alias("total"),
            pl.col("_hit").sum().alias("hit_n"),
            pl.when(pl.col("_hit")).then(pl.col(self.main_col)).otherwise(None).sum().alias("hit_sum"),
            pl.when(~pl.col("_hit")).then(pl.col(self.main_col)).otherwise(None).sum().alias("kept_sum"),
            (~pl.col("_hit")).sum().alias("kept_n"),
            pl.col("_active_hit").sum().alias("active_hit_n"),
            pl.col("_active_kept").sum().alias("active_kept_n"),
            (~pl.col("_combined_hit")).sum().alias("combined_kept_n"),
        ).sort("date")
        self.daily_rows.extend(daily.to_dicts())

        # 与每条启用规则的命中重叠计数
        for i, rid in enumerate(active_ids):
            n = int(valid.filter(pl.col("_hit") & pl.col(f"_a{i}")).height)
            self.overlap_counts[rid] += n

        # 边际贡献：在已启用规则保留组内，再看候选剔除/不剔除的收益
        active_kept = with_active.filter(pl.col("_active_kept"))
        if active_kept.height:
            m = active_kept.select(
                pl.when(pl.col("_hit")).then(pl.col(self.main_col)).otherwise(None).sum().alias("hs"),
                pl.col("_hit").sum().alias("hn"),
                pl.when(~pl.col("_hit")).then(pl.col(self.main_col)).otherwise(None).sum().alias("ks"),
                (~pl.col("_hit")).sum().alias("kn"),
            ).to_dicts()[0]
            self.marginal_hit_sum += float(m["hs"] or 0.0)
            self.marginal_hit_n += int(m["hn"] or 0)
            self.marginal_keep_sum += float(m["ks"] or 0.0)
            self.marginal_keep_n += int(m["kn"] or 0)

        # 误杀成本：保留剔除组主窗口收益样本
        removed = valid.filter(pl.col("_hit")).select(self.main_col).to_series().to_numpy()
        if removed.size:
            self.removed_values.append(np.asarray(removed, dtype=np.float64))
        threshold = float(self.cfg.get("strong_gain_threshold", 0.10))
        sg = valid.filter(pl.col("_hit") & (pl.col(self.main_col) >= threshold)).select(self.main_col)
        if sg.height:
            self.strong_gain_n += sg.height
            self.strong_gain_sum += float(sg.to_series().sum())

    def _horizon_metrics(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for h in self.horizons:
            acc = self.h[h]
            rmean = acc["removed_sum"] / acc["removed_n"] if acc["removed_n"] else None
            kmean = acc["kept_sum"] / acc["kept_n"] if acc["kept_n"] else None
            disc = (kmean - rmean) if (kmean is not None and rmean is not None) else None
            out[str(h)] = {
                "horizon": h,
                "removed_mean": rmean,
                "kept_mean": kmean,
                "discrimination": disc,
                "removed_samples": acc["removed_n"],
                "kept_samples": acc["kept_n"],
            }
        return out

    def finalize(self, *, window_label: str, data_note: str = "") -> dict:
        horizons = self._horizon_metrics()
        main = horizons.get(str(self.main_horizon)) or {}
        total_rows = len(self.daily_rows)
        total_universe = sum(int(r.get("total") or 0) for r in self.daily_rows)
        total_removed = sum(int(r.get("hit_n") or 0) for r in self.daily_rows)
        avg_removal = (total_removed / total_universe) if total_universe else None
        max_removal = None
        if self.daily_rows:
            ratios = [int(r.get("hit_n") or 0) / int(r["total"]) for r in self.daily_rows if int(r.get("total") or 0) > 0]
            max_removal = max(ratios) if ratios else None

        # t 统计：每日 (保留组均值 - 剔除组均值)
        daily_diffs: list[float] = []
        for r in self.daily_rows:
            hn, kn = int(r.get("hit_n") or 0), int(r.get("kept_n") or 0)
            if hn and kn:
                rm = float(r.get("hit_sum") or 0.0) / hn
                km = float(r.get("kept_sum") or 0.0) / kn
                daily_diffs.append(km - rm)
        t_stat = _tstat(daily_diffs)

        # 月度稳定性：按自然月汇总后计算 保留均值 − 剔除均值
        monthly: dict[str, dict] = defaultdict(lambda: {"rsum": 0.0, "rn": 0, "ksum": 0.0, "kn": 0})
        for r in self.daily_rows:
            d = r.get("date")
            key = d.strftime("%Y-%m") if isinstance(d, date) else str(d)[:7]
            m = monthly[key]
            m["rsum"] += float(r.get("hit_sum") or 0.0)
            m["rn"] += int(r.get("hit_n") or 0)
            m["ksum"] += float(r.get("kept_sum") or 0.0)
            m["kn"] += int(r.get("kept_n") or 0)
        month_rows = []
        for key in sorted(monthly):
            m = monthly[key]
            if m["rn"] and m["kn"]:
                rm, km = m["rsum"] / m["rn"], m["ksum"] / m["kn"]
                month_rows.append({"month": key, "discrimination": km - rm,
                                   "removed_mean": rm, "kept_mean": km,
                                   "removed_samples": m["rn"]})
        neg_months = sum(1 for m in month_rows if m["discrimination"] < 0)
        neg_ratio = (neg_months / len(month_rows)) if month_rows else None

        # 误杀机会成本
        removed_all = np.concatenate(self.removed_values) if self.removed_values else np.array([], dtype=np.float64)
        false_kill: dict = {
            "removed_samples": int(removed_all.size),
            "strong_gain_threshold": float(self.cfg.get("strong_gain_threshold", 0.10)),
            "strong_gain_count": self.strong_gain_n,
            "strong_gain_ratio": (self.strong_gain_n / int(removed_all.size)) if removed_all.size else None,
            "strong_gain_mean_return": (self.strong_gain_sum / self.strong_gain_n) if self.strong_gain_n else None,
        }
        top_pct = float(self.cfg.get("false_kill_top_pct", 0.10))
        if removed_all.size:
            cutoff = float(np.quantile(removed_all, max(0.0, 1.0 - top_pct)))
            top_vals = removed_all[removed_all >= cutoff]
            false_kill.update({
                "top_pct": top_pct,
                "top_decile_cutoff": cutoff,
                "top_decile_mean_return": float(np.mean(top_vals)) if top_vals.size else None,
                "top_decile_count": int(top_vals.size),
            })
        else:
            false_kill.update({"top_pct": top_pct, "top_decile_cutoff": None,
                               "top_decile_mean_return": None, "top_decile_count": 0})

        # 池子影响（叠加其余启用规则）
        active_pool_sizes = [int(r.get("active_kept_n") or 0) for r in self.daily_rows]
        combined_pool_sizes = [int(r.get("combined_kept_n") or 0) for r in self.daily_rows]
        active_removed = sum(int(r.get("active_hit_n") or 0) for r in self.daily_rows)
        combined_removed = total_universe - sum(int(r.get("combined_kept_n") or 0) for r in self.daily_rows)
        pool = {
            "avg_universe_size": (total_universe / total_rows) if total_rows else None,
            "active_avg_pool_size": (sum(active_pool_sizes) / total_rows) if total_rows else None,
            "active_avg_removal_ratio": (active_removed / total_universe) if total_universe else None,
            "combined_avg_pool_size": (sum(combined_pool_sizes) / total_rows) if total_rows else None,
            "combined_min_pool_size": min(combined_pool_sizes) if combined_pool_sizes else None,
            "combined_max_pool_size": max(combined_pool_sizes) if combined_pool_sizes else None,
            "combined_avg_pool_ratio": (sum(combined_pool_sizes) / total_universe) if total_universe else None,
            "combined_avg_removal_ratio": (combined_removed / total_universe) if total_universe else None,
            "pool_delta": ((sum(active_pool_sizes) - sum(combined_pool_sizes)) / total_rows) if total_rows else None,
        }

        # 边际贡献与重叠/冗余
        marginal_keep_mean = (self.marginal_keep_sum / self.marginal_keep_n) if self.marginal_keep_n else None
        marginal_hit_mean = (self.marginal_hit_sum / self.marginal_hit_n) if self.marginal_hit_n else None
        if self.active_exprs:
            marginal_disc = (
                marginal_keep_mean - marginal_hit_mean
                if (marginal_keep_mean is not None and marginal_hit_mean is not None) else None
            )
            marginal_removed_ratio = (
                self.marginal_hit_n / (self.marginal_hit_n + self.marginal_keep_n)
                if (self.marginal_hit_n + self.marginal_keep_n) else None
            )
        else:
            # 没有已启用规则时，边际即规则自身区分度
            marginal_disc = main.get("discrimination")
            marginal_removed_ratio = avg_removal
        overlap = {
            rid: (n / self.candidate_hits if self.candidate_hits else None)
            for rid, n in self.overlap_counts.items()
        }
        max_overlap = max((v for v in overlap.values() if v is not None), default=None)
        max_overlap_rule = None
        if max_overlap is not None:
            for rid, v in overlap.items():
                if v is not None and v == max_overlap:
                    max_overlap_rule = rid
                    break
        redundancy = {
            "overlap_by_rule": overlap,
            "max_overlap": max_overlap,
            "max_overlap_rule": max_overlap_rule,
            "marginal_discrimination": marginal_disc,
            "marginal_removed_ratio": marginal_removed_ratio,
            "marginal_kept_mean": marginal_keep_mean,
            "marginal_removed_mean": marginal_hit_mean,
            "marginal_pool_delta": pool["pool_delta"],
        }

        result = {
            "window": window_label,
            "window_start": str(self.start) if self.start else None,
            "window_end": str(self.end) if self.end else None,
            "main_horizon": self.main_horizon,
            "universe_samples": self.main_valid_n,
            "candidate_hits": self.candidate_hits,
            "horizons": horizons,
            "main": main,
            "t_stat": t_stat,
            "removal": {
                "avg_removal_ratio": avg_removal,
                "max_removal_ratio": max_removal,
                "trading_days": total_rows,
                "avg_universe_size": pool["avg_universe_size"],
            },
            "monthly": {
                "months": month_rows,
                "negative_months": neg_months,
                "month_count": len(month_rows),
                "negative_month_ratio": neg_ratio,
            },
            "false_kill": false_kill,
            "pool": pool,
            "redundancy": redundancy,
            "data_note": data_note,
            "data_limits": {
                "no_historical_st_or_delist": True,
                "no_historical_suspension_status": True,
                "no_historical_new_listing_status": True,
                "adjustment": "复权价用于指标与收益计算；绝对价格阈值使用不复权原始价；涨跌停使用不复权价",
            },
        }
        return sanitize(result)


def judge_filter_candidate(
    dev: dict | None,
    holdout: dict | None,
    cfg: dict | None = None,
    *,
    active_rule_ids: set[str] | None = None,
) -> tuple[bool, list[str], dict]:
    """按配置门槛判定过滤规则是否准入；返回 (passed, reasons, checks)。仅检查，不自动启用。"""
    cfg = {**DEFAULT_SETTINGS, **(cfg or {})}
    reasons: list[str] = []
    checks: dict = {}
    if not dev or not holdout:
        return False, ["评估结果缺失"], checks

    main = dev.get("main") or {}
    samples = int(main.get("removed_samples") or 0)
    min_samples = int(cfg.get("min_eval_samples", 100))
    checks["samples"] = {"value": samples, "threshold": min_samples, "passed": samples >= min_samples}
    if samples < min_samples:
        reasons.append(f"开发窗口有效剔除样本不足（{samples} < {min_samples}）")

    disc = main.get("discrimination")
    min_disc = float(cfg.get("min_discrimination", 0.0))
    passed_disc = disc is not None and disc >= min_disc
    checks["discrimination"] = {"value": disc, "threshold": min_disc, "passed": passed_disc}
    if not passed_disc:
        reasons.append(f"开发窗口主持有期区分度未达标（{disc} < {min_disc}，区分度=保留组均值−剔除组均值）")

    neg_ratio = (dev.get("monthly") or {}).get("negative_month_ratio")
    max_neg = float(cfg.get("max_negative_month_ratio", 0.4))
    if neg_ratio is None:
        checks["monthly_stability"] = {"value": None, "threshold": max_neg, "passed": False}
        reasons.append("开发窗口无有效月度区分度数据，无法判断稳定性")
    else:
        ok = neg_ratio <= max_neg
        checks["monthly_stability"] = {"value": neg_ratio, "threshold": max_neg, "passed": ok}
        if not ok:
            reasons.append(f"按月稳定性不足：负区分度月份占比 {neg_ratio:.2%} > {max_neg:.2%}")

    h_disc = (holdout.get("main") or {}).get("discrimination")
    h_samples = int((holdout.get("main") or {}).get("removed_samples") or 0)
    ok_hold = h_disc is not None and h_disc > 0 and h_samples > 0
    checks["holdout"] = {"value": h_disc, "threshold": 0.0, "samples": h_samples, "passed": ok_hold}
    if not ok_hold:
        reasons.append(f"留出窗口未通过：区分度 {h_disc}（需为正且样本有效，样本 {h_samples}）")

    avg_removal = (dev.get("removal") or {}).get("avg_removal_ratio")
    max_removal = float(cfg.get("max_removal_ratio", 0.6))
    ok_removal = avg_removal is not None and avg_removal <= max_removal
    checks["removal_ratio"] = {"value": avg_removal, "threshold": max_removal, "passed": ok_removal}
    if not ok_removal:
        reasons.append(f"剔除比例超限：日均剔除 {avg_removal} > {max_removal:.0%}")

    pool = dev.get("pool") or {}
    avg_pool = pool.get("combined_avg_pool_size")
    min_pool = int(cfg.get("min_pool_size", 200))
    pool_ratio = pool.get("combined_avg_pool_ratio")
    min_pool_ratio = float(cfg.get("min_pool_ratio", 0.05))
    ok_pool_size = avg_pool is not None and avg_pool >= min_pool
    ok_pool_ratio = pool_ratio is not None and pool_ratio >= min_pool_ratio
    checks["pool_size"] = {"value": avg_pool, "threshold": min_pool, "passed": ok_pool_size}
    checks["pool_ratio"] = {"value": pool_ratio, "threshold": min_pool_ratio, "passed": ok_pool_ratio}
    if not ok_pool_size:
        reasons.append(f"叠加已启用规则后日均池子规模过窄（{avg_pool} < {min_pool}）")
    if not ok_pool_ratio:
        reasons.append(f"叠加后日均池子占全市场比例过低（{pool_ratio} < {min_pool_ratio:.1%}）")

    redundancy = dev.get("redundancy") or {}
    max_overlap = redundancy.get("max_overlap")
    overlap_rule = redundancy.get("max_overlap_rule")
    marginal_disc = redundancy.get("marginal_discrimination")
    red_th = float(cfg.get("redundancy_threshold", 0.8))
    redundant = (
        max_overlap is not None and max_overlap >= red_th
        and (marginal_disc is None or marginal_disc <= min_disc)
    )
    checks["redundancy"] = {
        "value": max_overlap, "threshold": red_th,
        "marginal_discrimination": marginal_disc, "with_rule": overlap_rule,
        "passed": not redundant,
    }
    if redundant:
        reasons.append(
            f"与已启用规则 {overlap_rule} 命中重叠率 {max_overlap:.2%} 且边际区分度未改善（{marginal_disc}），判定冗余"
        )

    warnings: list[str] = []
    fk = dev.get("false_kill") or {}
    if fk.get("top_decile_mean_return") is not None and fk.get("top_decile_mean_return") > 0:
        warnings.append(
            f"误杀风险：剔除组内后续涨幅前 {fk.get('top_pct', 0.1):.0%} 样本平均收益 "
            f"{fk.get('top_decile_mean_return'):.2%}，可能系统性错过强势标的"
        )
    checks["warnings"] = warnings
    return len(reasons) == 0, reasons, checks