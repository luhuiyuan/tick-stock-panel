"""每日可操作池：全市场 − 全部启用过滤规则命中并集，附带剔除原因与后续 N 日表现。"""
from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl

from app.rulebook.data import add_forward_returns, build_features, load_adj_factors, load_raw_daily
from app.rulebook.dsl import snapshot_fields, snapshot_hit_expr
from app.rulebook.store import DAILY_SCHEMA, RulebookStore, now_iso
from app.rulebook.streaming import list_trading_dates

logger = logging.getLogger(__name__)
TRACK_HORIZON = 5
CN_TZ = ZoneInfo("Asia/Shanghai")


def _safe(v):
    if v is None:
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _round(v, nd=4):
    f = _safe(v)
    return round(f, nd) if f is not None else None


def _name_map(data_dir: Path) -> dict[str, str]:
    p = Path(data_dir) / "instruments" / "instruments.parquet"
    if not p.is_file():
        return {}
    try:
        df = pl.read_parquet(p)
        if "symbol" in df.columns and "name" in df.columns:
            return {str(s): str(n or "") for s, n in zip(df["symbol"].to_list(), df["name"].to_list(), strict=False)}
    except Exception:  # noqa: BLE001
        pass
    return {}


def _industry_map(data_dir: Path, day: str | None = None) -> dict[str, str]:
    root = Path(data_dir) / "qatdx"
    candidates: list[Path] = []
    hist = root / "industry_history"
    if hist.is_dir():
        archived = sorted(hist.glob("date=*/industry.parquet"))
        if day:
            exact = hist / f"date={day}" / "industry.parquet"
            if exact.is_file():
                candidates.append(exact)
            else:
                earlier = [p for p in archived if p.parent.name[len("date="):] <= day]
                if earlier:
                    candidates.append(earlier[-1])
        elif archived:
            candidates.append(archived[-1])
    candidates.append(root / "industry.parquet")
    for p in candidates:
        if not p.is_file():
            continue
        try:
            df = pl.read_parquet(p)
        except Exception:  # noqa: BLE001
            continue
        if {"symbol", "industry_name"} <= set(df.columns):
            return {str(s): str(n) for s, n in zip(df["symbol"].to_list(), df["industry_name"].to_list(), strict=False)}
    return {}


def _group_stats(returns: list[float | None]) -> dict:
    vals = [v for v in returns if v is not None]
    pending = sum(1 for v in returns if v is None)
    mean = (sum(vals) / len(vals)) if vals else None
    win_rate = (sum(1 for v in vals if v > 0) / len(vals)) if vals else None
    return {
        "samples": len(returns),
        "matured_count": len(vals),
        "pending_count": pending,
        "mean_return": mean,
        "win_rate": win_rate,
    }


def _load_target_panel(data_dir: Path, target: date, needed: set[str]) -> tuple[pl.DataFrame, date | None, list[date]]:
    """读取目标日附近窗口（280 自然日预热 + 45 自然日后续收益），构造特征并截取目标日。"""
    all_dates = list_trading_dates(data_dir)
    if not all_dates:
        return pl.DataFrame(), None, []
    start = target - timedelta(days=280)
    end = target + timedelta(days=45)
    raw = load_raw_daily(data_dir, start=start, end=end)
    if raw.is_empty():
        return pl.DataFrame(), None, all_dates
    feats = build_features(raw, set(needed) | {"avg_amount_5d", "is_tradable"}, load_adj_factors(data_dir), compact=True)
    del raw
    feats = add_forward_returns(feats, [TRACK_HORIZON])
    today = feats.filter(pl.col("date") == target)
    return today, target, all_dates


def run_daily(
    data_dir: Path,
    *,
    as_of: str | date | None = None,
    rebuild: bool = False,
) -> dict:
    """生成并保存目标交易日可操作池；非交易日或数据未更新时不覆盖既有结果。"""
    data_dir = Path(data_dir)
    store = RulebookStore(data_dir)
    store.ensure_initialized()
    store.archive_legacy_daily_files()
    cfg = store.load_settings()
    all_dates = list_trading_dates(data_dir)
    if not all_dates:
        return {"status": "no_data", "message": "本地日线数据为空"}

    if as_of is not None:
        try:
            target = as_of if isinstance(as_of, date) else date.fromisoformat(str(as_of)[:10])
        except ValueError as e:
            raise ValueError("日期格式应为 YYYY-MM-DD") from e
        if target not in set(all_dates):
            existing_day = store.list_daily_days()[-1] if store.list_daily_days() else None
            return {
                "status": "non_trading_day",
                "message": f"{target.isoformat()} 不是本地日线交易日，不重写既有结果",
                "date": existing_day,
            }
    else:
        target = all_dates[-1]

    existing = store.load_daily(target.isoformat())
    today_cn = datetime.now(CN_TZ).date()
    if rebuild and existing is not None and target != today_cn:
        # 非交易日或本地日线尚未更新到今日：不覆盖既有结果
        return {**existing, "status": "unchanged", "message": "非交易日或本地日线未更新至今日，保留既有结果"}
    if not rebuild and existing is not None:
        return {**existing, "status": "unchanged"}

    active = [
        r for r in store.list_rules(include_all=False)
        if not r.get("legacy") and r.get("signal_snapshot")
    ]
    needed: set[str] = set()
    compiled: list[tuple[dict, pl.Expr]] = []
    for r in active:
        try:
            expr = snapshot_hit_expr(r["signal_snapshot"])
            needed |= snapshot_fields(r["signal_snapshot"])
            compiled.append((r, expr))
        except Exception as e:  # noqa: BLE001
            logger.warning("daily pool skip invalid active filter %s: %s", r.get("rule_id"), e)

    today, _, all_dates = _load_target_panel(data_dir, target, needed)
    if today.is_empty():
        return {"status": "no_data", "message": f"{target.isoformat()} 无可用日线数据"}

    names = _name_map(data_dir)
    industry = _industry_map(data_dir, target.isoformat())
    hit_cols = []
    for i, (_r, expr) in enumerate(compiled):
        hit_cols.append(expr.fill_null(False).cast(pl.Boolean).alias(f"_h{i}"))
    today_eval = today.with_columns(hit_cols) if hit_cols else today

    universe_rows = today_eval.sort("symbol").to_dicts()
    pool: list[dict] = []
    rejected: list[dict] = []
    groups = []
    for r, _expr in compiled:
        groups.append({
            "rule_id": r["rule_id"], "name": r.get("signal_snapshot", {}).get("signal", {}).get("name")
            or r.get("signal_id"), "signal_id": r.get("signal_id"),
            "count": 0, "symbols": [],
        })

    # 逐条启用后的池子规模（按规则在状态列表中的顺序）
    cumulative_removed: set[str] = set()
    stacked: list[dict] = []
    per_rule_sets: list[set[str]] = []
    for i, (r, _expr) in enumerate(compiled):
        hit_set = {str(row["symbol"]) for row in universe_rows if bool(row.get(f"_h{i}"))}
        per_rule_sets.append(hit_set)
        overlap = len(hit_set & cumulative_removed)
        cumulative_removed |= hit_set
        stacked.append({
            "rule_id": r["rule_id"],
            "name": groups[i]["name"],
            "signal_id": r.get("signal_id"),
            "individual_removed": len(hit_set),
            "individual_removal_ratio": (len(hit_set) / len(universe_rows)) if universe_rows else None,
            "overlap_with_previous": overlap,
            "cumulative_removed": len(cumulative_removed),
            "pool_size": len(universe_rows) - len(cumulative_removed),
            "pool_ratio": ((len(universe_rows) - len(cumulative_removed)) / len(universe_rows)) if universe_rows else None,
        })

    for row in universe_rows:
        sym = str(row["symbol"])
        reasons = []
        for i, (r, _expr) in enumerate(compiled):
            if sym in per_rule_sets[i]:
                meta = groups[i]
                reasons.append({
                    "rule_id": r["rule_id"], "rule_name": meta["name"],
                    "signal_id": r.get("signal_id"),
                })
                meta["count"] += 1
                meta["symbols"].append(sym)
        base = {
            "symbol": sym,
            "name": names.get(sym, ""),
            "industry": industry.get(sym, ""),
            "close": _round(row.get("raw_close") if row.get("raw_close") is not None else row.get("close"), 3),
            "change_pct": _round(row.get("change_pct"), 4),
            "fwd_5_return": _round(row.get("fwd_5"), 4),
            "fwd_5_mature": row.get("fwd_5") is not None,
        }
        if reasons:
            rejected.append({**base, "reasons": reasons, "reason_text": "、".join(x["rule_name"] for x in reasons)})
        else:
            pool.append(base)

    rejected_returns = [r["fwd_5_return"] for r in rejected]
    pool_returns = [r["fwd_5_return"] for r in pool]
    rejected_stats = _group_stats(rejected_returns)
    pool_stats = _group_stats(pool_returns)
    disc = (
        pool_stats["mean_return"] - rejected_stats["mean_return"]
        if (pool_stats["mean_return"] is not None and rejected_stats["mean_return"] is not None)
        else None
    )
    payload = {
        "schema": DAILY_SCHEMA,
        "status": "ok",
        "date": target.isoformat(),
        "generated_at": now_iso(),
        "track_horizon": TRACK_HORIZON,
        "universe_count": len(universe_rows),
        "pool_count": len(pool),
        "rejected_count": len(rejected),
        "pool_ratio": (len(pool) / len(universe_rows)) if universe_rows else None,
        "active_rules": [
            {"rule_id": r["rule_id"], "name": groups[i]["name"], "signal_id": r.get("signal_id")}
            for i, (r, _e) in enumerate(compiled)
        ],
        "pool": pool,
        "rejected": rejected,
        "rejected_groups": groups,
        "stacked": stacked,
        "rejected_return_stats": {
            "horizon": TRACK_HORIZON,
            "rejected": rejected_stats,
            "pool": pool_stats,
            "discrimination": disc,
            "note": f"后续 {TRACK_HORIZON} 个交易日绝对收益（T+1 开盘买入至 T+{TRACK_HORIZON} 收盘）；未成熟样本标注为待成熟，不计入均值。",
        },
        "data_note": cfg.get("data_note", ""),
    }
    store.save_daily(target.isoformat(), payload)
    store.append_audit({
        "ts": payload["generated_at"], "action": "run_daily_pool", "date": payload["date"],
        "pool_count": payload["pool_count"], "rejected_count": payload["rejected_count"],
    })
    return payload


def get_daily(
    store: RulebookStore,
    *,
    day: str | None = None,
    reason: str | None = None,
    symbol: str | None = None,
    sort_by: str | None = None,
) -> dict | None:
    days = store.list_daily_days()
    target = day if day else (days[-1] if days else None)
    if not target:
        return None
    data = store.load_daily(target)
    if data is None:
        return None
    data = dict(data)
    data["available_dates"] = days
    if reason:
        data["rejected"] = [r for r in data.get("rejected") or []
                            if any(x.get("rule_id") == reason or x.get("signal_id") == reason or x.get("rule_name") == reason
                                   for x in r.get("reasons") or [])]
    if symbol:
        rejected_hit = [r for r in data.get("rejected") or [] if r.get("symbol") == symbol]
        pool_hit = [r for r in data.get("pool") or [] if r.get("symbol") == symbol]
        data["rejected"] = rejected_hit
        data["symbol_query"] = {
            "symbol": symbol,
            "in_pool": bool(pool_hit),
            "reasons": rejected_hit[0].get("reasons") if rejected_hit else [],
        }
    if sort_by == "return_desc":
        data["rejected"] = sorted(data.get("rejected") or [],
                                  key=lambda r: (r.get("fwd_5_return") is None, -(r.get("fwd_5_return") or 0)))
    elif sort_by == "return_asc":
        data["rejected"] = sorted(data.get("rejected") or [],
                                  key=lambda r: (r.get("fwd_5_return") is None, r.get("fwd_5_return") or 0))
    elif sort_by == "symbol":
        data["rejected"] = sorted(data.get("rejected") or [], key=lambda r: r.get("symbol") or "")
    return data


def pool_trend(store: RulebookStore, *, limit: int = 120) -> dict:
    """历史每日池子规模趋势。"""
    days = store.list_daily_days()[-max(1, limit):]
    points = []
    for d in days:
        payload = store.load_daily(d)
        if not isinstance(payload, dict):
            continue
        stats = payload.get("rejected_return_stats") or {}
        points.append({
            "date": payload.get("date") or d,
            "pool_count": payload.get("pool_count"),
            "rejected_count": payload.get("rejected_count"),
            "universe_count": payload.get("universe_count"),
            "pool_ratio": payload.get("pool_ratio"),
            "rejected_mean_return": (stats.get("rejected") or {}).get("mean_return"),
            "pool_mean_return": (stats.get("pool") or {}).get("mean_return"),
            "discrimination": stats.get("discrimination"),
        })
    return {"points": points}