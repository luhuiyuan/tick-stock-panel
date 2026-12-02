"""全市场 L0 波段预计算与过滤规则代价统计。

回答一个问题：「如果采纳某条过滤规则(如站稳60日线才做)，我会放走多少
赚钱机会、躲掉多少下跌？」

波段口径与 phase-lab「价格结构识别」页完全一致：
- swing 检测 = compute_smc_structure(swing_length=3, min_swing_atr=0.5,
  price_tolerance=0.001, break_buffer_atr=0.05)（本地无 ATR，与页面同样
  跳过 ATR 最小摆幅过滤）；
- 波段 = 相邻已确认摆动点之间的闭合段（compute_wave_structure L0，
  不含未确认尾段），state=UP/DOWN，net_return = end/start - 1。

过滤判定（波段级，与用户口径对齐）：
- 「站稳」= 截至波段启动日(含)已连续 N 个交易日满足条件（close > ma60
  等）；warmup 期均线缺失视为未站稳。
- 涨波段被放走(released) = 错过的赚钱机会；跌波段被放走 = 没躲掉的下跌，
  被保留(kept) = 规则帮你避开的下跌（规则的价值）。

GET 只读；显式 POST /rebuild 才重算（全市场后台任务）。
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
from datetime import date
from pathlib import Path

import polars as pl
import pyarrow.parquet as pq

from app.indicators.smc_adapter import compute_smc_structure
from app.indicators.structure_wave import compute_wave_structure
from app.services.fs_utils import atomic_write_parquet, atomic_write_text
from app.services.pipeline_jobs import (
    JobCancelledError,
    JobStore,
    is_cancelled,
    run_with_capacity,
)

logger = logging.getLogger(__name__)

RULE = "wave-research-v1"
ID = re.compile(r"[a-f0-9]{10}")
TIMEOUT_S = 3600
# 与 phase-lab 页面 build_waves 完全相同的摆动参数（口径一致）。
SWING_OPTIONS = {"min_swing_atr": 0.5, "price_tolerance": 0.001, "break_buffer_atr": 0.05}

# 内置过滤规则库（波段级可判定：连续 N 日站稳类）。
# field 指向波段表里的 consec_* 计数列；kept = consec >= n_days。
WAVE_RULES: list[dict] = [
    {
        "id": "flt_ma60_hold",
        "name": "站稳60日线",
        "field": "consec_above_ma60",
        "description": "60日线代表中期市场平均成本，启动前未站稳60日线的上涨更可能是弱市反弹。",
    },
    {
        "id": "flt_ma20_hold",
        "name": "站稳20日线",
        "field": "consec_above_ma20",
        "description": "启动前收盘价连续站在20日线上方，排除短期均线下的反抽。",
    },
    {
        "id": "flt_short_trend_up",
        "name": "短期趋势向上",
        "field": "consec_trend_up",
        "description": "启动前5日线连续在20日线上方，要求短期趋势已经走好。",
    },
]

_SCHEMA = {
    "symbol": pl.String,
    "name": pl.String,
    "state": pl.String,          # UP / DOWN
    "start_date": pl.Date,
    "end_date": pl.Date,
    "start_price": pl.Float64,
    "end_price": pl.Float64,
    "net_return": pl.Float64,    # 涨段为正、跌段为负
    "days": pl.UInt32,
    "confirmed_date": pl.Date,
    "consec_above_ma60": pl.UInt32,
    "consec_above_ma20": pl.UInt32,
    "consec_trend_up": pl.UInt32,
}


def _consec_expr(flag: str) -> pl.Expr:
    """以每日结尾的连续 True 计数（run-length 编码，向量化）。"""
    b = pl.col(flag)
    run_id = (~b).cast(pl.Int32).cum_sum()
    cs = b.cast(pl.Int32).cum_sum()
    first_cs = cs.first().over(run_id)
    return pl.when(b).then(cs - first_cs + 1).otherwise(0)


def stock_waves(frame: pl.DataFrame) -> list[dict]:
    """一只股票的 L0 波段 + 启动日连续站稳计数。

    frame: 该股全历史日线，含 date(str)/open/high/low/close/volume，已按日期排序。
    """
    if frame.height < 10:
        return []
    base = compute_smc_structure(
        frame, swing_length=3, with_trend_history=False, with_events=False, **SWING_OPTIONS
    )
    waves = compute_wave_structure(frame, base)
    segments = waves["L0"]["segments"]
    if not segments:
        return []
    # 启动日的连续站稳计数（向量化一次性算完整条序列，再按日取值）。
    state = frame.with_columns(
        (pl.col("close") > pl.col("close").rolling_mean(60)).fill_null(False).alias("b60"),
        (pl.col("close") > pl.col("close").rolling_mean(20)).fill_null(False).alias("b20"),
        (pl.col("close").rolling_mean(5) > pl.col("close").rolling_mean(20))
        .fill_null(False)
        .alias("bt"),
    ).with_columns(
        _consec_expr("b60").alias("c60"),
        _consec_expr("b20").alias("c20"),
        _consec_expr("bt").alias("ct"),
    )
    # 键统一为字符串：start_date 来自波段结构是 str，而 date 列在生产链路是 pl.Date。
    consec_by_date = dict(zip(
        state["date"].cast(pl.String).to_list(),
        zip(state["c60"].to_list(), state["c20"].to_list(), state["ct"].to_list()),
    ))
    out = []
    for seg in segments:
        counts = consec_by_date.get(seg["start_date"], (0, 0, 0))
        out.append({
            "state": seg["state"],
            "start_date": date.fromisoformat(seg["start_date"]),
            "end_date": date.fromisoformat(seg["end_date"]),
            "start_price": float(seg["start_price"]),
            "end_price": float(seg["end_price"]),
            "net_return": float(seg["net_return"]),
            "days": int(seg["duration"]),
            "confirmed_date": date.fromisoformat(seg["confirmed_date"]),
            "consec_above_ma60": int(counts[0]),
            "consec_above_ma20": int(counts[1]),
            "consec_trend_up": int(counts[2]),
        })
    return out


# 放走的机会按净涨跌分档（涨段）/按跌幅分档（跌段）。
GAIN_BUCKETS = ((0.0, 0.05, "<5%"), (0.05, 0.10, "5-10%"), (0.10, 0.30, "10-30%"), (0.30, None, "≥30%"))


def _bucket_label(ret: float) -> str:
    value = abs(ret)
    for low, high, label in GAIN_BUCKETS:
        if high is None or value < high:
            if value >= low:
                return label
    return GAIN_BUCKETS[-1][2]


def summarize_waves(
    segments: pl.DataFrame, *, date_from: date, date_to: date, n_days: int = 3
) -> dict:
    """过滤规则代价统计：分母(波段总数) + 每条规则的保留/放走对比与分档。"""
    table = segments.filter(pl.col("start_date").is_between(date_from, date_to))
    rows_out = []
    for state in ("UP", "DOWN"):
        pool = table.filter(pl.col("state") == state)
        total = pool.height
        for rule in WAVE_RULES:
            consec = pl.col(rule["field"])
            kept = pool.filter(consec >= n_days)
            released = pool.filter(consec < n_days)
            ret = pl.col("net_return")
            released_rets = released["net_return"].drop_nulls().to_list() if released.height else []
            kept_rets = kept["net_return"].drop_nulls().to_list() if kept.height else []
            buckets: dict[str, int] = {}
            for value in released_rets:
                label = _bucket_label(value)
                buckets[label] = buckets.get(label, 0) + 1
            rows_out.append({
                "rule_id": rule["id"],
                "rule_name": rule["name"],
                "state": state,
                "total": total,
                "kept_count": kept.height,
                "kept_share": kept.height / total if total else None,
                "kept_mean_return": sum(kept_rets) / len(kept_rets) if kept_rets else None,
                "released_count": released.height,
                "released_share": released.height / total if total else None,
                "released_mean_return": (
                    sum(released_rets) / len(released_rets) if released_rets else None
                ),
                "released_best_return": max(released_rets, default=None) if state == "UP" else None,
                "released_worst_return": min(released_rets, default=None) if state == "DOWN" else None,
                "released_buckets": buckets,
            })
    return {
        "n_days": n_days,
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "rules": [
            {"id": r["id"], "name": r["name"], "description": r["description"]}
            for r in WAVE_RULES
        ],
        "rows": rows_out,
    }


class WaveResearch:
    """One owner per data directory；rebuild 走后台 JobStore。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.folder = root / "wave_research"
        self.path = self.folder / "segments-v1.parquet"
        self.store = JobStore(store_dir=self.folder / "jobs")
        self._gate = threading.Lock()
        self._active: tuple[str, None] | None = None

    # ---- rebuild 任务 ----

    def start_rebuild(self) -> dict:
        with self._gate:
            if self._active:
                return {"job_id": self._active[0], "created": False}
            job, created = self.store.create(timeout_s=TIMEOUT_S)
            if not created:
                raise RuntimeError("波段重算任务已在途")
            self._active = job, None
            deadline = time.monotonic() + TIMEOUT_S
            try:
                threading.Thread(
                    target=self._run, args=(job, deadline), daemon=True
                ).start()
            except Exception:
                self._active = None
                self.store.fail(job, "无法启动波段重算任务")
                raise
            return {"job_id": job, "created": True}

    def status(self, job: str) -> dict | None:
        if not ID.fullmatch(job):
            raise ValueError("无效任务 ID")
        record = self.store.get(job)
        return dict(record) if record else None

    def meta(self) -> dict:
        try:
            blob = json.loads(pq.read_metadata(self.path).metadata[b"meta"].decode())
        except (FileNotFoundError, KeyError):
            return {"computed": False, "total": 0, "as_of": ""}
        return {"computed": True, **blob}

    def _run(self, job, deadline):
        def checkpoint():
            if is_cancelled(job):
                raise JobCancelledError(job)
            if time.monotonic() >= deadline:
                raise TimeoutError("波段重算任务达到总时限")

        def progress(percent, message):
            checkpoint()
            self.store.progress(job, "rebuild", percent, message)

        def calculate():
            progress(2, "读取全市场日线")
            segments, as_of = self._build(checkpoint, progress)
            progress(90, "校验并保存")
            meta = {"rule": RULE, "total": segments.height, "as_of": as_of}
            self.folder.mkdir(parents=True, exist_ok=True)
            # 历史遗留: 旧版本曾把 staging 目录整体 rename 成 .parquet, 读侧按单文件读会炸。
            if self.path.is_dir():
                shutil.rmtree(self.path)
            atomic_write_parquet(
                segments, self.path, metadata={"meta": json.dumps(meta)}
            )
            atomic_write_text(self.folder / "manifest.json", json.dumps(meta))
            checkpoint()
            self.store.succeed(job, meta, require_persisted=True)

        try:
            run_with_capacity(job, calculate, store=self.store, deadline=deadline)
        except JobCancelledError:
            self.store.fail(job, "波段重算任务已取消")
        except (ValueError, TimeoutError) as exc:
            self.store.fail(job, str(exc))
        except Exception:
            logger.exception("波段重算任务失败")
            self.store.fail(job, "波段重算失败")
        finally:
            with self._gate:
                self._active = None

    def _build(self, checkpoint, progress) -> tuple[pl.DataFrame, str]:
        enriched = self.root / "kline_daily_enriched"
        frame = (
            pl.scan_parquet(str(enriched / "**" / "*.parquet"), hive_partitioning=True)
            .select(
                "symbol",
                pl.col("date").cast(pl.Date),
                "open", "high", "low", "close", "volume",
            )
            .collect()
        )
        if frame.is_empty():
            raise ValueError("增强日线分区为空，无法计算波段")
        as_of = frame["date"].max().isoformat()
        names = self._names()
        parts: list[pl.DataFrame] = []
        grouped = frame.sort(["symbol", "date"]).partition_by("symbol", as_dict=True)
        total = len(grouped)
        done = 0
        for key, sub in grouped.items():
            symbol = key[0]
            checkpoint()
            try:
                rows = stock_waves(sub)
            except Exception:
                logger.exception("波段计算失败: %s", symbol)
                rows = []
            if rows:
                parts.append(pl.DataFrame(
                    [dict(r, symbol=symbol, name=names.get(symbol, "")) for r in rows],
                    schema=_SCHEMA,
                ))
            done += 1
            if done % 250 == 0 or done == total:
                progress(2 + 86 * done // total, f"计算波段 {done}/{total} 只")
        if not parts:
            raise ValueError("没有产出任何波段")
        segments = pl.concat(parts).sort(["symbol", "start_date"])
        return segments, as_of

    def _names(self) -> dict[str, str]:
        path = self.root / "instruments" / "instruments.parquet"
        if not path.is_file():
            return {}
        cols = set(pl.scan_parquet(path).collect_schema().names())
        if "name" not in cols:
            return {}
        table = pl.read_parquet(path, columns=["symbol", "name"]).unique(
            subset=["symbol"], keep="last"
        )
        return dict(zip(table["symbol"].to_list(), table["name"].fill_null("").to_list()))

    # ---- 只读查询 ----

    def summary(self, *, date_from: date, date_to: date, n_days: int = 3) -> dict:
        if not self.path.is_file():
            return {"computed": False, **summarize_waves(
                pl.DataFrame(schema=_SCHEMA), date_from=date_from, date_to=date_to, n_days=n_days
            )}
        segments = pl.read_parquet(self.path)
        return {
            "computed": True,
            **self.meta(),
            **summarize_waves(segments, date_from=date_from, date_to=date_to, n_days=n_days),
        }
