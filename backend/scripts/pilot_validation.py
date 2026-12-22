"""试点策略真实数据验证脚本（可复现）。

用法（在 backend 目录）:
    uv run python scripts/pilot_validation.py

输出:
  - 标准输出打印事件统计/回测汇总
  - docs/待实现策略/pilot_validation_results.json 保存完整结果
不修改生产数据目录，不写入 rulebook。
"""
from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path
from statistics import NormalDist, mean, stdev
from tempfile import TemporaryDirectory

import polars as pl

from app.backtest.engine import BacktestEngine
from app.backtest.strategy import StrategyBacktestConfig, StrategyBacktestService
from app.indicators.pipeline import compute_enriched, invalidate_custom_signals
from app.parquet import scan_enriched_parquet
from app.services import resource_bundle
from app.strategy.engine import StrategyEngine
from app.strategy import custom_signals
from app.tickflow.repository import DataStore, KlineRepository

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
OUT_JSON = REPO_ROOT / "docs" / "待实现策略" / "pilot_validation_results.json"
TOP_N = 300
HORIZONS = (1, 3, 5, 10, 20)
SIGNALS = [
    "csg_p020_water_resonance_buy",
    "csg_p020_break_ma60_exit",
    "csg_p024_rsi_reclaim_20",
    "csg_p024_rsi_fall_below_80",
    "csg_p092_macd_boll_resonance_buy",
    "csg_p092_macd_boll_resonance_exit",
    "csg_p142_limit_up_pullback_buy",
    "csg_p142_break_limit_up_low_exit",
    "csg_p304_trend_pullback_buy",
    "csg_p304_below_ema200",
]
STRATEGIES = [
    "p020_ma60_macd_resonance",
    "p024_rsi7_zone_reversal",
    "p092_macd_boll_resonance",
    "p142_limit_up_pullback",
    "p304_ha_ema200_stochrsi",
]
FULL_START = date(2022, 10, 10)
FULL_END = date(2026, 12, 18)
HOLDOUT_START = date(2026, 6, 18)
PILOT_PREFIXES = ("p020_", "p024_", "p092_", "p142_", "p304_")


def _prepare_definition_dir() -> tuple[TemporaryDirectory, Path]:
    """在临时数据目录中通过项目快照导入试点信号和策略，不写入生产 data/。"""
    from app.config import settings

    tmp = TemporaryDirectory(prefix="pilot-validation-")
    root = Path(tmp.name)
    settings.data_dir = root
    custom_signals.seed_if_empty(root)
    for kind in ("signal", "strategy"):
        preview = resource_bundle.inspect_project_definitions()
        ids = {
            entry["id"] for entry in preview["entries"]
            if entry["kind"] == kind
            and entry["action"] == "create"
            and not entry["issues"]
            and (kind != "signal" or entry["id"].startswith(PILOT_PREFIXES))
        }
        if ids:
            resource_bundle.apply_project_definitions(
                kind, sorted(ids), preview["revision"], refresh=lambda: None,
            )
    invalidate_custom_signals()
    return tmp, root


def _build_panel() -> pl.DataFrame:
    lf = scan_enriched_parquet(DATA_DIR / "kline_daily" / "date=*" / "part.parquet")
    rank = (
        lf.group_by("symbol").agg(pl.col("amount").mean().alias("avg_amt"))
        .sort("avg_amt", descending=True).head(TOP_N)
    )
    syms = rank.collect()["symbol"].to_list()
    raw = lf.filter(pl.col("symbol").is_in(syms)).collect().sort(["symbol", "date"])
    factors = pl.read_parquet(DATA_DIR / "adj_factor" / "all.parquet").filter(
        pl.col("symbol").is_in(syms)
    )
    inst = pl.read_parquet(DATA_DIR / "instruments" / "instruments.parquet").filter(
        pl.col("symbol").is_in(syms)
    )
    invalidate_custom_signals()
    return compute_enriched(raw, factors=factors, instruments=inst)


def _event_stats(panel: pl.DataFrame) -> dict:
    df = panel.sort(["symbol", "date"])
    exprs = [
        (pl.col("close").shift(-h).over("symbol") / pl.col("close") - 1).alias(f"fwd_{h}")
        for h in HORIZONS
    ]
    plow = [pl.col("low").shift(-i).over("symbol") for i in range(1, 21)]
    phigh = [pl.col("high").shift(-i).over("symbol") for i in range(1, 21)]
    exprs += [
        (pl.min_horizontal(*plow) / pl.col("close") - 1).alias("mae20"),
        (pl.max_horizontal(*phigh) / pl.col("close") - 1).alias("mfe20"),
    ]
    df = df.with_columns(exprs)
    baseline = df.group_by("date").agg([
        pl.col(f"fwd_{h}").mean().alias(f"base_{h}") for h in HORIZONS
    ])
    out = {}
    for sig in SIGNALS:
        ev = df.filter(pl.col(sig).fill_null(False)).join(baseline, on="date", how="left")
        rec = {"count": ev.height, "days": int(ev["date"].n_unique()) if ev.height else 0}
        if ev.height:
            for h in HORIZONS:
                r = ev[f"fwd_{h}"].drop_nulls()
                rec[f"h{h}"] = {
                    "mean": float(r.mean()) if r.len() else None,
                    "win": float((r > 0).mean()) if r.len() else None,
                    "base": float(ev[f"base_{h}"].mean()),
                    "excess": float(ev[f"fwd_{h}"].mean() - ev[f"base_{h}"].mean()),
                    "n": int(r.len()),
                }
            rec["mae20"] = float(ev["mae20"].mean())
            rec["mfe20"] = float(ev["mfe20"].mean())
            rec["unknown_ratio"] = float(df[sig].null_count() / df.height)
        out[sig] = rec
    return out


def _yearly_returns(eq: list[dict]) -> dict:
    if not eq:
        return {}
    by: dict[str, list[tuple[str, float]]] = {}
    for p in eq:
        d = str(p.get("date") or p.get("time") or p.get("timestamp"))[:10]
        by.setdefault(d[:4], []).append((d, float(p.get("equity", p.get("value", 0)))))
    out, prev = {}, None
    for y in sorted(by):
        pts = sorted(by[y])
        start_val = pts[0][1] if prev is None else prev
        out[y] = round(pts[-1][1] / start_val - 1, 4) if start_val else None
        prev = pts[-1][1]
    return out


def _run_strategies(panel: pl.DataFrame, definition_dir: Path) -> dict:
    repo = KlineRepository(DataStore(DATA_DIR))
    engine = BacktestEngine(repo)

    def _fake_load_panel(symbols, start, end, feature_plan, asset_type="stock", **kw):
        df = panel.filter((pl.col("date") >= start) & (pl.col("date") <= end))
        if symbols:
            df = df.filter(pl.col("symbol").is_in(symbols))
        return df

    engine.load_panel_for_backtest = _fake_load_panel
    strat_engine = StrategyEngine(
        strategy_dirs=[definition_dir / "strategies" / sub for sub in ("custom", "ai", "composite")]
    )
    svc = StrategyBacktestService(engine, strat_engine)

    def run(sid: str, start: date, end: date, cost_mult: float) -> dict:
        cfg = StrategyBacktestConfig(
            strategy_id=sid, symbols=None, start=start, end=end,
            mode="position", max_positions=10, holding_days=20,
            fees_pct=0.0002 * cost_mult, slippage_bps=5.0 * cost_mult,
            commission_pct=0.00025 * cost_mult, stamp_tax_pct=0.0005 * cost_mult,
            price_basis="qfq",
        )
        r = svc.run(cfg)
        if r.error:
            return {"error": r.error}
        pnls = [float(t["pnl_pct"]) for t in r.trades if t.get("pnl_pct") is not None]
        tstat = pval = None
        if len(pnls) >= 3 and stdev(pnls) > 0:
            tstat = mean(pnls) / (stdev(pnls) / math.sqrt(len(pnls)))
            pval = float(2 * (1 - NormalDist().cdf(abs(tstat))))
        return {
            "error": None,
            "n_trades": len(r.trades),
            "stats": {
                k: r.stats.get(k) for k in (
                    "total_return", "annual_return", "max_drawdown", "sharpe",
                    "sortino", "calmar", "win_rate", "profit_factor",
                    "avg_holding_days", "final_equity", "avg_exposure",
                )
            },
            "yearly_returns": _yearly_returns(r.equity_curve),
            "tstat": tstat, "p_value": pval,
        }

    results = {}
    for sid in STRATEGIES:
        full = run(sid, FULL_START, FULL_END, 1.0)
        stress = run(sid, FULL_START, FULL_END, 2.0)
        hold = run(sid, HOLDOUT_START, FULL_END, 1.0)
        results[sid] = {"full": full, "cost_2x": stress, "holdout_6m": hold}
        print(
            sid,
            "full_ret=", full.get("stats", {}).get("total_return"),
            "sharpe=", full.get("stats", {}).get("sharpe"),
            "trades=", full.get("n_trades"),
            "2x_ret=", stress.get("stats", {}).get("total_return"),
            "holdout_ret=", hold.get("stats", {}).get("total_return"),
            flush=True,
        )

    pairs = sorted(
        [(sid, results[sid]["full"]["p_value"]) for sid in STRATEGIES
         if results[sid]["full"].get("p_value") is not None],
        key=lambda x: x[1],
    )
    m, qvals, prev = len(pairs), {}, 1.0
    for rank in range(m, 0, -1):
        sid, p = pairs[rank - 1]
        prev = min(prev, p * m / rank)
        qvals[sid] = prev
    for sid in STRATEGIES:
        results[sid]["bh_fdr_q"] = qvals.get(sid)
    return results


def main() -> None:
    tmp, definition_dir = _prepare_definition_dir()
    try:
        panel = _build_panel()
        print("panel", panel.shape, panel["date"].min(), panel["date"].max(), flush=True)
        payload = {
            "_meta": {
                "panel": {
                    "symbols": TOP_N, "rows": panel.height,
                    "start": str(panel["date"].min()), "end": str(panel["date"].max()),
                    "universe": "全区间日均成交额前300只",
                },
                "config": {
                    "start": str(FULL_START), "end": str(FULL_END),
                    "holdout": f"{HOLDOUT_START}..{FULL_END}",
                    "mode": "position", "max_positions": 10, "holding_days": 20,
                    "fees_pct": 0.0002, "commission_pct": 0.00025,
                    "stamp_tax_pct": 0.0005, "slippage_bps": 5.0,
                    "price_basis": "qfq",
                },
                "cost_stress": "全部交易成本×2",
                "parameter_trials_per_strategy": 1,
                "multiple_testing": "t统计量(pnl_pct; 正态近似双侧p) + BH-FDR(5个策略)",
            },
            "events": _event_stats(panel),
            "strategies": _run_strategies(panel, definition_dir),
        }
        OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
        OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print("saved", OUT_JSON)
    finally:
        tmp.cleanup()


if __name__ == "__main__":
    main()