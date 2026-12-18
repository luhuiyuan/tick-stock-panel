"""规则库分块流式计算：按交易日窗口滚动加载特征并增量累计评估指标。

全市场 5 年面板一次性物化在 4GB 环境下会 OOM；本模块每次只构造约 200 个
交易日的特征块（含 160 天滚动预热与 40 天未来收益窗口），算完即释放。
"""

from __future__ import annotations

import logging
import math
import os
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.rulebook.data import (
    add_forward_returns,
    build_features,
    daily_partition_files,
    load_adj_factors,
    load_raw_daily,
)
from app.rulebook.dsl import hard_rule_pass_expr, rule_fields, rule_hit_expr, rule_score_expr
from app.rulebook.evaluator import _spearman, _tstat

logger = logging.getLogger(__name__)


def _sanitize(obj):
    """递归把 NaN/Inf 转成 None，保证 JSON 可序列化。"""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize(v) for v in obj]
    return obj


CHUNK_TRADING_DAYS = 200
WARMUP_CALENDAR_DAYS = 170
FWD_CALENDAR_DAYS = 40


def list_trading_dates(data_dir: Path) -> list[date]:
    root = Path(data_dir) / "kline_daily"
    try:
        with os.scandir(root) as it:
            names = sorted(e.name for e in it if e.name.startswith("date=") and e.is_dir())
    except OSError:
        return []
    out: list[date] = []
    for name in names:
        try:
            out.append(date.fromisoformat(name[len("date=") :]))
        except ValueError:
            continue
    return out


def _needed_fields(rules: list[dict]) -> set[str]:
    needed: set[str] = set()
    for r in rules:
        if r.get("type") != "risk_sell":
            needed |= rule_fields(r)
    needed |= {"avg_amount_5d", "is_tradable"}
    return needed


def iter_feature_chunks(
    data_dir: Path,
    rules: list[dict],
    dates: list[date],
    *,
    chunk_days: int = CHUNK_TRADING_DAYS,
    horizons: list[int] | None = None,
):
    """按交易日分块 yield (chunk_start, chunk_end, features_df)。"""
    if not dates:
        return
    horizons = horizons or [1, 5, 10, 20]
    needed = _needed_fields(rules)
    adj = load_adj_factors(data_dir)
    for i in range(0, len(dates), chunk_days):
        chunk_dates = dates[i : i + chunk_days]
        c_start, c_end = chunk_dates[0], chunk_dates[-1]
        raw_start = c_start - timedelta(days=WARMUP_CALENDAR_DAYS)
        raw_end = c_end + timedelta(days=FWD_CALENDAR_DAYS)
        raw = load_raw_daily(data_dir, start=raw_start, end=raw_end)
        if raw.is_empty():
            continue
        try:
            feats = build_features(raw, needed, adj, compact=True)
            del raw
            feats = add_forward_returns(feats, horizons)
            drop_cols = [
                c
                for c in (
                    "next_open",
                    "next_raw_open",
                    "next_one_word_limit_up",
                    "next_limit_up_price",
                )
                if c in feats.columns
            ]
            if drop_cols:
                feats = feats.drop(drop_cols)
            feats = feats.filter((pl.col("date") >= c_start) & (pl.col("date") <= c_end))
            yield c_start, c_end, feats
        except Exception:
            logger.exception("rulebook feature chunk %s~%s failed", c_start, c_end)
            continue


class RuleStatsAccumulator:
    """增量累计 evaluate_rule 同口径的单规则统计。"""

    def __init__(
        self, rule: dict, cfg: dict, *, start: date | None, end: date | None, horizon: int = 5
    ):
        self.rule = rule
        self.cfg = cfg
        self.start = start
        self.end = end
        self.horizon = horizon
        self.rtype = rule.get("type")
        self.fwd = f"fwd_{horizon}"
        self.raw_hits = 0
        self.liquid_hits = 0
        self.tradable_hits = 0
        # signal accumulators
        self.sample = 0
        self.sum_ret = 0.0
        self.n_hit_valid = 0
        self.win_count = 0
        self.neg_win_count = 0
        self.wins_sum = 0.0
        self.wins_n = 0
        self.loss_sum = 0.0
        self.loss_n = 0
        self.nonhit_sum = 0.0
        self.nonhit_n = 0
        self.daily_hit: list[float] = []
        self.horizon_agg: dict[int, list[float]] = {}
        # rule accumulators
        self.high_sum = 0.0
        self.high_n = 0
        self.high_win = 0
        self.low_sum = 0.0
        self.low_n = 0
        self.daily_diff: list[float] = []
        self.sel_prev: set[str] | None = None
        self.turnover_changes: list[float] = []
        self.newly_sum = 0.0
        self.newly_n = 0
        self.ics: list[float] = []
        self.bucket_sum: dict[int, float] = {i: 0.0 for i in range(1, 6)}
        self.bucket_n: dict[int, int] = {i: 0 for i in range(1, 6)}
        self.rule_horizon: dict[int, list[float]] = {}

    def add(self, df: pl.DataFrame) -> None:
        if df.is_empty() or self.rtype == "risk_sell" or self.fwd not in df.columns:
            return
        w = df
        if self.start is not None:
            w = w.filter(pl.col("date") >= self.start)
        if self.end is not None:
            w = w.filter(pl.col("date") <= self.end)
        if w.is_empty():
            return
        if self.rtype == "hard_rule":
            kept = hard_rule_pass_expr(self.rule)
            w = w.with_columns(
                kept.fill_null(False).alias("_kept"),
                kept.fill_null(False).alias("_hit"),
                pl.lit(1.0).alias("_score"),
            )
        else:
            w = w.with_columns(
                rule_hit_expr(self.rule).fill_null(False).alias("_hit"),
                rule_score_expr(self.rule).fill_null(0.0).alias("_score"),
            )
        self.raw_hits += int(w.filter(pl.col("_hit")).height)
        min_amount = float(self.cfg.get("liquidity_min_amount", 0.0) or 0.0)
        if "avg_amount_5d" in w.columns and min_amount > 0:
            w = w.with_columns(
                (pl.col("avg_amount_5d").fill_null(0.0) >= min_amount).alias("_liquid")
            )
        else:
            w = w.with_columns(pl.lit(True).alias("_liquid"))
        self.liquid_hits += int(w.filter(pl.col("_hit") & pl.col("_liquid")).height)
        valid = w.filter(pl.col(self.fwd).is_not_null())
        self.tradable_hits += int(valid.filter(pl.col("_hit") & pl.col("_liquid")).height)
        if valid.is_empty():
            return
        horizons = list(self.cfg.get("horizons", [1, 5, 10, 20]))

        if self.rtype in ("buy_signal", "sell_signal"):
            hit_rows = valid.filter(pl.col("_hit") & pl.col("_liquid"))
            nonhit_rows = valid.filter(~pl.col("_hit") & pl.col("_liquid"))
            n = hit_rows.height
            if n:
                self.sample += n
                vals = hit_rows[self.fwd].to_list()
                self.sum_ret += sum(v for v in vals if v is not None)
                self.n_hit_valid += sum(1 for v in vals if v is not None)
                self.win_count += sum(1 for v in vals if v is not None and v > 0)
                self.neg_win_count += sum(1 for v in vals if v is not None and v < 0)
                wv = [v for v in vals if v is not None and v > 0]
                lv = [v for v in vals if v is not None and v < 0]
                self.wins_sum += sum(wv)
                self.wins_n += len(wv)
                self.loss_sum += sum(lv)
                self.loss_n += len(lv)
                dh = (
                    hit_rows.group_by("date")
                    .agg(pl.col(self.fwd).mean().alias("m"))
                    .sort("date")["m"]
                    .to_list()
                )
                self.daily_hit.extend([float(x) for x in dh if x is not None])
            if nonhit_rows.height:
                nv = [v for v in nonhit_rows[self.fwd].to_list() if v is not None]
                self.nonhit_sum += sum(nv)
                self.nonhit_n += len(nv)
            for h in horizons:
                fh = f"fwd_{h}"
                if fh in hit_rows.columns:
                    agg = self.horizon_agg.setdefault(h, [0.0, 0, 0])
                    vals = [v for v in hit_rows[fh].to_list() if v is not None]
                    agg[0] += sum(vals)
                    agg[1] += len(vals)
                    # 与整表 evaluate_rule 对齐：samples 为有效触发行数（主窗口 fwd 非空），
                    # 其他持有期尚未成熟的样本也计入 samples，均值只按非空值计算。
                    agg[2] += hit_rows.height
            return

        # 选股规则（hard/soft）
        sel_flag = pl.col("_hit") if self.rtype == "soft_rule" else pl.col("_kept")
        high = valid.filter(sel_flag & pl.col("_liquid"))
        low = valid.filter(~sel_flag & pl.col("_liquid"))
        if high.height:
            hv = [v for v in high[self.fwd].to_list() if v is not None]
            self.high_sum += sum(hv)
            self.high_n += len(hv)
            self.high_win += sum(1 for v in hv if v > 0)
        if low.height:
            lv = [v for v in low[self.fwd].to_list() if v is not None]
            self.low_sum += sum(lv)
            self.low_n += len(lv)
        v = valid.filter(pl.col("_liquid")).with_columns(
            pl.when(sel_flag).then(pl.col(self.fwd)).otherwise(None).alias("_hi"),
            pl.when(~sel_flag).then(pl.col(self.fwd)).otherwise(None).alias("_lo"),
        )
        dd = (
            v.group_by("date")
            .agg((pl.col("_hi").mean() - pl.col("_lo").mean()).alias("d"))
            .filter(pl.col("d").is_not_null())
            .sort("date")["d"]
            .to_list()
        )
        self.daily_diff.extend([float(x) for x in dd if x is not None])
        for h in horizons:
            fh = f"fwd_{h}"
            if fh not in v.columns:
                continue
            agg = self.rule_horizon.setdefault(h, [0.0, 0, 0.0, 0])
            hv = [x for x in v.filter(sel_flag)[fh].to_list() if x is not None]
            lv = [x for x in v.filter(~sel_flag)[fh].to_list() if x is not None]
            agg[0] += sum(hv)
            agg[1] += len(hv)
            agg[2] += sum(lv)
            agg[3] += len(lv)
        sel = valid.filter(sel_flag & pl.col("_liquid"))
        if sel.height:
            if self.rtype == "soft_rule":
                ic_rows = v.select("date", "_score", self.fwd).with_columns(
                    pl.col("_score").rank(method="average").over("date").alias("_sr"),
                    pl.col(self.fwd).rank(method="average").over("date").alias("_fr"),
                    pl.col("_score").count().over("date").alias("_cnt"),
                )
                ic = (
                    ic_rows.group_by("date")
                    .agg(pl.corr("_sr", "_fr").alias("ic"), pl.first("_cnt").alias("_cnt"))
                    .filter(
                        (pl.col("_cnt") >= 3)
                        & pl.col("ic").is_not_null()
                        & pl.col("ic").is_not_nan()
                    )["ic"]
                    .to_list()
                )
                self.ics.extend([float(x) for x in ic if x is not None and math.isfinite(float(x))])
                ranked = v.with_columns(
                    (
                        (
                            pl.col("_score").rank(method="average").over("date")
                            / pl.col("_score").count().over("date")
                        )
                        * 5
                    )
                    .ceil()
                    .clip(1, 5)
                    .cast(pl.Int8)
                    .alias("_bucket"),
                )
                b = ranked.group_by("_bucket").agg(
                    pl.col(self.fwd).sum().alias("s"), pl.col(self.fwd).count().alias("n")
                )
                for row in b.iter_rows(named=True):
                    bi = int(row["_bucket"])
                    if 1 <= bi <= 5:
                        self.bucket_sum[bi] += float(row["s"] or 0.0)
                        self.bucket_n[bi] += int(row["n"] or 0)
            # 换手/新进：按交易日序列增量
            day_frames = sel.sort(["date", "symbol"]).partition_by("date", maintain_order=True)
            for fr in day_frames:
                cur = set(fr["symbol"].to_list())
                if cur:
                    if self.sel_prev is not None:
                        self.turnover_changes.append(1.0 - len(self.sel_prev & cur) / len(cur))
                        new_rows = (
                            fr.filter(~pl.col("symbol").is_in(list(self.sel_prev)))
                            if self.sel_prev
                            else fr
                        )
                        if new_rows.height:
                            vals = [x for x in new_rows[self.fwd].to_list() if x is not None]
                            self.newly_sum += sum(vals)
                            self.newly_n += len(vals)
                    self.sel_prev = cur

    def finalize(self) -> dict:
        cfg = self.cfg
        rule = self.rule
        result: dict = {
            "rule_id": rule.get("id"),
            "type": self.rtype,
            "horizon": self.horizon,
            "window_start": str(self.start) if self.start else None,
            "window_end": str(self.end) if self.end else None,
            "data_note": cfg.get("data_note", ""),
            "data_limits": {
                "no_historical_st_or_delist": True,
                "limit_pct": "板块默认幅度（10%/20%/30%），不识别历史 ST 5%",
                "adjustment": "复权价用于指标与收益计算；绝对价格阈值使用不复权原始价；涨跌停使用不复权价",
            },
            "raw_hit_count": self.raw_hits,
            "feasible_ratio": round(self.tradable_hits / self.raw_hits, 4)
            if self.raw_hits
            else None,
            "liquid_hit_ratio": round(self.liquid_hits / self.raw_hits, 4)
            if self.raw_hits
            else None,
        }
        if self.rtype in ("buy_signal", "sell_signal"):
            mean_ret = (self.sum_ret / self.n_hit_valid) if self.n_hit_valid else None
            nonhit_mean = (self.nonhit_sum / self.nonhit_n) if self.nonhit_n else None
            win_rate = (self.win_count / self.n_hit_valid) if self.n_hit_valid else None
            avg_win = (self.wins_sum / self.wins_n) if self.wins_n else None
            avg_loss = (self.loss_sum / self.loss_n) if self.loss_n else None
            profit_factor = (
                abs(avg_win / avg_loss)
                if (avg_win is not None and avg_loss not in (None, 0))
                else None
            )
            if self.rtype == "sell_signal" and mean_ret is not None:
                primary = -mean_ret
                win_rate = (self.neg_win_count / self.n_hit_valid) if self.n_hit_valid else None
                contrast = (nonhit_mean - mean_ret) if nonhit_mean is not None else None
            else:
                primary = mean_ret
                contrast = (
                    (mean_ret - nonhit_mean)
                    if (mean_ret is not None and nonhit_mean is not None)
                    else None
                )
            t_stat = _tstat(self.daily_hit) if self.sample else None
            cost = (
                float(cfg.get("commission_pct", 0.00025)) * 2
                + float(cfg.get("stamp_tax_pct", 0.001))
                + float(cfg.get("slippage_pct", 0.002))
            )
            net = (primary - cost) if primary is not None else None
            horizons = {
                str(h): {
                    "mean_return": (agg[0] / agg[1] if agg[1] else None),
                    "samples": agg[2] if len(agg) > 2 else agg[1],
                }
                for h, agg in self.horizon_agg.items()
            }
            result.update(
                {
                    "sample_count": self.sample,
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
                    "direction": -1 if self.rtype == "sell_signal" else 1,
                }
            )
            return result

        high_mean = (self.high_sum / self.high_n) if self.high_n else None
        low_mean = (self.low_sum / self.low_n) if self.low_n else None
        discrimination = (
            (high_mean - low_mean) if (high_mean is not None and low_mean is not None) else None
        )
        win_rate = (self.high_win / self.high_n) if self.high_n else None
        t_stat = _tstat(self.daily_diff) if self.high_n else None
        turnover = (
            sum(self.turnover_changes) / len(self.turnover_changes)
            if self.turnover_changes
            else 0.0
        )
        cost = (
            float(cfg.get("commission_pct", 0.00025)) * 2
            + float(cfg.get("stamp_tax_pct", 0.001))
            + float(cfg.get("slippage_pct", 0.002))
        )
        net_return = (high_mean - turnover * cost * self.horizon) if high_mean is not None else None
        rank_ic = icir = monotonicity = None
        layer_returns: list[float] | None = None
        if self.rtype == "soft_rule":
            rank_ic = sum(self.ics) / len(self.ics) if self.ics else None
            if len(self.ics) >= 2:
                m = rank_ic or 0.0
                sd = math.sqrt(sum((v - m) ** 2 for v in self.ics) / (len(self.ics) - 1))
                icir = m / sd if sd > 1e-12 else None
            layer_returns = [
                self.bucket_sum[i] / self.bucket_n[i]
                for i in range(1, 6) if self.bucket_n[i] > 0
            ]
            if len(layer_returns) == 5:
                monotonicity = _spearman([float(i) for i in range(5)], layer_returns)
            elif discrimination is not None and abs(discrimination) > 1e-12:
                monotonicity = 1.0 if discrimination > 0 else -1.0
        elif self.rtype == "hard_rule":
            monotonicity = (
                1.0
                if discrimination and discrimination > 0
                else (-1.0 if discrimination and discrimination < 0 else None)
            )
        horizons: dict[str, dict] = {}
        for h, agg in self.rule_horizon.items():
            hi = agg[0] / agg[1] if agg[1] else None
            lo = agg[2] / agg[3] if agg[3] else None
            horizons[str(h)] = {
                "high_mean": hi,
                "low_mean": lo,
                "discrimination": (hi - lo) if (hi is not None and lo is not None) else None,
            }
        result.update(
            {
                "sample_count": self.high_n,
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
                "newly_entered_mean": (self.newly_sum / self.newly_n) if self.newly_n else None,
                "newly_entered_samples": self.newly_n,
                "horizons": horizons,
                "direction": 1,
            }
        )
        return _sanitize(result)


class HitCorrelationAccumulator:
    """累计候选与同类生效规则逐日命中次数，用于分块计算命中相关性。"""

    def __init__(self, candidate: dict, active: list[dict], start: date, end: date, cfg: dict):
        self.candidate = candidate
        self.start = start
        self.end = end
        self.min_amount = float(cfg.get("liquidity_min_amount", 0.0) or 0.0)
        same_kind = "rule" if candidate.get("type") in ("hard_rule", "soft_rule") else "signal"
        self.others = []
        seen = set()
        for r in active:
            rid = r.get("id")
            if rid == candidate.get("id") or rid in seen or r.get("status") != "active":
                continue
            rk = "rule" if r.get("type") in ("hard_rule", "soft_rule") else "signal"
            if rk != same_kind or r.get("type") == "risk_sell":
                continue
            seen.add(rid)
            self.others.append(r)
        self.daily: dict[str, dict[date, float]] = {"__cand__": {}}
        for r in self.others:
            self.daily[r["id"]] = {}

    def add(self, df: pl.DataFrame) -> None:
        if df.is_empty():
            return
        w = df.filter((pl.col("date") >= self.start) & (pl.col("date") <= self.end))
        if w.is_empty():
            return
        if self.min_amount > 0 and "avg_amount_5d" in w.columns:
            w = w.filter(pl.col("avg_amount_5d").fill_null(0) >= self.min_amount)
        if w.is_empty():
            return
        exprs = [rule_hit_expr(self.candidate).cast(pl.Int8).fill_null(0).alias("_cand_hit")]
        for i, r in enumerate(self.others):
            exprs.append(rule_hit_expr(r).cast(pl.Int8).fill_null(0).alias(f"_h{i}"))
        w = w.with_columns(exprs)
        agg = w.group_by("date").agg(
            [pl.col("_cand_hit").sum().alias("c")]
            + [pl.col(f"_h{i}").sum().alias(f"h{i}") for i in range(len(self.others))]
        )
        for row in agg.iter_rows(named=True):
            d = row["date"]
            self.daily["__cand__"][d] = float(row["c"] or 0)
            for i, r in enumerate(self.others):
                self.daily[r["id"]][d] = float(row[f"h{i}"] or 0)

    def result(self) -> tuple[float | None, str | None]:
        cand = self.daily.get("__cand__") or {}
        best: tuple[float | None, str | None] = (None, None)
        if len(cand) < 3:
            return best
        for r in self.others:
            other = self.daily.get(r["id"]) or {}
            common = sorted(set(cand) & set(other))
            if len(common) < 3:
                continue
            xs = [cand[d] for d in common]
            ys = [other[d] for d in common]
            corr = _spearman(xs, ys)
            if corr is not None and math.isfinite(corr) and (best[0] is None or corr > best[0]):
                best = (float(corr), r["id"])
        return best


def data_version_for_range(data_dir: Path, start: date, end: date) -> dict:
    import contextlib
    import hashlib
    import json

    from app.rulebook.data import load_adj_factors

    summary: dict = {
        "data_start": str(start),
        "data_end": str(end),
        "rows": 0,
        "symbols": 0,
        "adj_factor_rows": 0,
        "industry_snapshot_date": None,
    }
    try:
        parts = daily_partition_files(Path(data_dir), start=start, end=end)
        if parts:
            lf = pl.scan_parquet(parts, extra_columns="ignore")
            row = (
                lf.select(pl.len().alias("n"), pl.col("symbol").n_unique().alias("syms"))
                .collect()
                .row(0, named=True)
            )
            summary["rows"] = int(row["n"] or 0)
            summary["symbols"] = int(row["syms"] or 0)
    except Exception:  # noqa: BLE001
        pass
    with contextlib.suppress(Exception):
        summary["adj_factor_rows"] = int(load_adj_factors(Path(data_dir)).height)
    root = Path(data_dir) / "qatdx"
    snapshots = [root / "industry.parquet"]
    hist = root / "industry_history"
    if hist.is_dir():
        snapshots.extend(sorted(hist.glob("date=*/industry.parquet")))
    existing = [p for p in snapshots if p.is_file()]
    if existing:
        latest = existing[-1]
        if latest.parent.name.startswith("date="):
            summary["industry_snapshot_date"] = latest.parent.name[len("date=") :]
        else:
            summary["industry_snapshot_date"] = "current"
    raw = json.dumps(summary, sort_keys=True, ensure_ascii=False)
    summary["digest"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return summary
