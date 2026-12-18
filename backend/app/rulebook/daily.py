"""每日清单、未入池统计与持续运行的模拟组合（独立账本，JSON 持久化）。"""
from __future__ import annotations

import itertools
import math
import threading
from datetime import date
from pathlib import Path

import polars as pl

from app.rulebook.defaults import WEIGHT_INIT
from app.rulebook.dsl import hard_rule_pass_expr, rule_hit_expr, rule_score_expr
from app.rulebook.store import RulebookStore, now_iso

LOT_SIZE = 100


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
    """读取行业快照：优先当日归档，其次最近一期归档，最后回退当前快照。"""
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


def _risk_params(rules: list[dict], cfg: dict) -> dict:
    params = {
        "stop_loss_pct": float(cfg.get("risk_stop_loss_pct", 0.05)),
        "take_profit_pct": float(cfg.get("risk_take_profit_pct", 0.10)),
        "max_hold_days": int(cfg.get("risk_max_hold_days", 10)),
    }
    for r in rules:
        if r.get("type") == "risk_sell" and r.get("status") == "active":
            p = r.get("params") or {}
            params["stop_loss_pct"] = float(p.get("stop_loss_pct", params["stop_loss_pct"]))
            params["take_profit_pct"] = float(p.get("take_profit_pct", params["take_profit_pct"]))
            params["max_hold_days"] = int(p.get("max_hold_days", params["max_hold_days"]))
    return params


def _signal_risk_overrides(rule: dict | None) -> dict:
    """买入信号 params 中声明的止损/止盈/持有期覆盖（只取合法键）。"""
    if not rule:
        return {}
    params = rule.get("params") or {}
    out: dict = {}
    for key in ("stop_loss_pct", "take_profit_pct"):
        if params.get(key) is not None:
            try:
                v = float(params[key])
                if 0 < v < 5:
                    out[key] = v
            except (TypeError, ValueError):
                pass
    if params.get("max_hold_days") is not None:
        try:
            v = int(params["max_hold_days"])
            if v >= 1:
                out["max_hold_days"] = v
        except (TypeError, ValueError):
            pass
    return out


def _effective_risk(risk: dict, override: dict | None) -> dict:
    merged = dict(risk)
    for key in ("stop_loss_pct", "take_profit_pct", "max_hold_days"):
        if override and override.get(key) is not None:
            merged[key] = override[key]
    return merged


_DAILY_LOCKS: dict[str, threading.RLock] = {}
_DAILY_LOCKS_GUARD = threading.Lock()


def _daily_lock(data_dir: Path) -> threading.RLock:
    key = str(Path(data_dir).resolve())
    with _DAILY_LOCKS_GUARD:
        return _DAILY_LOCKS.setdefault(key, threading.RLock())


def _settle_orders(portfolio: dict, today: pl.DataFrame, cfg: dict, day: str) -> None:
    """在 day 开盘按不复权开盘价结算上一交易日挂单；涨跌停/停牌不可成交。"""
    row_by_symbol = {r["symbol"]: r for r in today.to_dicts()}
    commission = float(cfg.get("commission_pct", 0.00025))
    min_comm = float(cfg.get("min_commission", 5.0))
    stamp = float(cfg.get("stamp_tax_pct", 0.001))
    slip = float(cfg.get("slippage_pct", 0.002))
    positions = portfolio.setdefault("positions", {})
    trades = portfolio.setdefault("trades", [])
    initial_cash = float(portfolio.get("initial_cash", 1_000_000.0))
    cash = float(portfolio.get("cash", initial_cash))

    # 卖出挂单（T+1：买入当日不可卖）
    still_sells = []
    for order in portfolio.get("pending_sells", []):
        sym = order["symbol"]
        pos = positions.get(sym)
        if not pos:
            continue
        if str(pos.get("buy_date") or "") >= day:
            still_sells.append(order)
            continue
        row = row_by_symbol.get(sym)
        if row is None:
            trades.append({"date": day, "symbol": sym, "side": "sell", "qty": 0, "price": None,
                           "fee": 0.0, "pnl": None, "status": "unfilled",
                           "reason": f"{order.get('reason', '')}：停牌无行情不可卖出"})
            continue
        raw_open = _safe(row.get("raw_open"))
        limit_down = _safe(row.get("limit_down_price"))
        raw_high = _safe(row.get("raw_high"))
        one_word_down = (
            raw_open is not None and limit_down is not None and raw_high is not None
            and raw_open <= limit_down + 0.005 and raw_high <= limit_down + 0.005
        )
        if raw_open is None or raw_open <= 0 or one_word_down:
            trades.append({"date": day, "symbol": sym, "side": "sell", "qty": 0, "price": raw_open,
                           "fee": 0.0, "pnl": None, "status": "unfilled",
                           "reason": f"{order.get('reason', '')}：跌停/无开盘价不可卖出"})
            continue
        qty = int(pos["qty"])
        price = round(raw_open * (1 - slip), 4)
        amount = price * qty
        fee = max(min_comm, amount * commission) + amount * stamp
        avg_cost = float(pos.get("avg_cost", 0.0))
        pnl = amount - fee - avg_cost * qty
        cash += amount - fee
        trades.append({"date": day, "symbol": sym, "side": "sell", "qty": qty, "price": price,
                       "fee": round(fee, 2), "pnl": round(pnl, 2), "status": "filled",
                       "reason": order.get("reason", "卖出信号")})
        positions.pop(sym, None)
    portfolio["pending_sells"] = still_sells

    # 买入挂单
    still_buys = []
    max_positions = int(cfg.get("max_positions", 10))
    single_cap = float(cfg.get("single_position_cap", 0.10))
    participation = float(cfg.get("amount_participation", 0.02))
    for order in portfolio.get("pending_buys", []):
        sym = order["symbol"]
        if sym in positions:
            continue
        row = row_by_symbol.get(sym)
        if len(positions) >= max_positions:
            trades.append({"date": day, "symbol": sym, "side": "buy", "qty": 0, "price": None,
                           "fee": 0.0, "pnl": None, "status": "unfilled", "reason": "最大持仓数已满"})
            continue
        if row is None:
            trades.append({"date": day, "symbol": sym, "side": "buy", "qty": 0, "price": None,
                           "fee": 0.0, "pnl": None, "status": "unfilled", "reason": "停牌无行情不可买入"})
            continue
        raw_open = _safe(row.get("raw_open"))
        limit_up = _safe(row.get("limit_up_price"))
        one_word_up = bool(row.get("one_word_limit_up"))
        if raw_open is None or raw_open <= 0 or one_word_up or (limit_up is not None and raw_open >= limit_up - 0.005):
            trades.append({"date": day, "symbol": sym, "side": "buy", "qty": 0, "price": raw_open,
                           "fee": 0.0, "pnl": None, "status": "unfilled", "reason": "涨停/无开盘价不可买入"})
            continue
        equity = cash + _positions_value(positions, row_by_symbol)
        target_w = min(float(order.get("suggested_weight", 0.0)), single_cap)
        target_amount = target_w * equity
        # 现金底仓约束
        cash_floor = equity * float(cfg.get("cash_floor", 0.05))
        target_amount = min(target_amount, max(0.0, cash - cash_floor))
        # 流动性/成交额占比约束
        day_amount = _safe(row.get("amount")) or 0.0
        if participation > 0 and day_amount > 0:
            target_amount = min(target_amount, day_amount * participation)
        price = raw_open * (1 + slip)
        qty = int(target_amount // (price * LOT_SIZE)) * LOT_SIZE
        if qty <= 0:
            trades.append({"date": day, "symbol": sym, "side": "buy", "qty": 0, "price": round(price, 4),
                           "fee": 0.0, "pnl": None, "status": "unfilled", "reason": "资金/流动性不足一手"})
            continue
        amount = price * qty
        fee = max(min_comm, amount * commission)
        if amount + fee > cash:
            qty = int((cash - fee) // (price * LOT_SIZE)) * LOT_SIZE
            if qty <= 0:
                trades.append({"date": day, "symbol": sym, "side": "buy", "qty": 0, "price": round(price, 4),
                               "fee": 0.0, "pnl": None, "status": "unfilled", "reason": "现金不足"})
                continue
            amount = price * qty
            fee = max(min_comm, amount * commission)
        cash -= amount + fee
        positions[sym] = {"qty": qty, "avg_cost": round((amount + fee) / qty, 4), "buy_date": day,
                          "risk_override": order.get("risk_override") or {},
                          "name": order.get("name", "")}
        trades.append({"date": day, "symbol": sym, "side": "buy", "qty": qty, "price": round(price, 4),
                       "fee": round(fee, 2), "pnl": None, "status": "filled",
                       "reason": order.get("reason", "买入信号")})
    portfolio["pending_buys"] = still_buys
    portfolio["cash"] = round(cash, 2)


def _positions_value(positions: dict, rows: dict[str, dict]) -> float:
    total = 0.0
    for sym, pos in positions.items():
        row = rows.get(sym) or {}
        close = _safe(row.get("raw_close"))
        if close is None:
            close = float(pos.get("last_price") or pos.get("avg_cost") or 0.0)
        else:
            pos["last_price"] = close
        total += close * int(pos.get("qty", 0))
    return total


def _mark_value(positions: dict, rows: dict[str, dict], day: str) -> float:
    return _positions_value(positions, rows)


def run_daily(data_dir: Path, *, as_of: str | date | None = None, persist: bool = True) -> dict:
    # 同一数据目录的每日任务串行执行，防止 load→settle→save 并发覆盖模拟组合账本。
    with _daily_lock(Path(data_dir)):
        return _run_daily_impl(Path(data_dir), as_of=as_of, persist=persist)


def _run_daily_impl(data_dir: Path, *, as_of: str | date | None = None, persist: bool = True) -> dict:
    from app.rulebook.service import RulebookService, _parse_day, load_daily_panel

    svc = RulebookService(data_dir)
    store = svc.store
    cfg = store.load_settings()
    rules = store.list_rules()
    active = [r for r in rules if r.get("status") == "active"]
    as_of_day = _parse_day(as_of)
    today, day, _max_date, dates = load_daily_panel(data_dir, rules, as_of=as_of_day)
    if today.is_empty() or day is None or not dates:
        return {"status": "no_data", "message": "本地日线数据为空，请先回补 QAtdx 历史行情后重试", "date": None}
    # 非交易日（周末/节假日）或盘后数据尚未更新时，不重写既有 payload、不重复推送飞书。
    if as_of_day is None:
        from app.market_time import cn_today

        if day != cn_today().isoformat():
            existing = store.load_daily(day)
            if existing is not None:
                return existing
    names = _name_map(data_dir)
    industries = _industry_map(data_dir, day)
    settings_pool_threshold = float(cfg.get("pool_threshold", 0.5))
    top_n = int(cfg.get("top_n", 50))
    buy_threshold = float(cfg.get("buy_threshold", 1.0))
    sell_threshold = float(cfg.get("sell_threshold", 1.0))

    hard_rules = [r for r in active if r.get("type") == "hard_rule"]
    soft_rules = [r for r in active if r.get("type") == "soft_rule"]
    buy_rules = [r for r in active if r.get("type") == "buy_signal"]
    sell_rules = [r for r in active if r.get("type") == "sell_signal"]
    [r for r in active if r.get("type") == "risk_sell"]

    # ── 组合：先结算昨日挂单 ──
    portfolio = store.load_portfolio(cfg)
    is_rerun = portfolio.get("last_run_date") == day
    if not is_rerun:
        _settle_orders(portfolio, today, cfg, day)
    row_by_symbol = {r["symbol"]: r for r in today.to_dicts()}

    # ── 选池 ──
    df = today.with_columns(pl.lit(True).alias("_hard_ok"), pl.lit(0.0).alias("_soft_score"))
    hard_fails: dict[str, list[str]] = {s: [] for s in df["symbol"].to_list()}
    for r in hard_rules:
        expr = hard_rule_pass_expr(r)
        passed = df.select(expr.alias("_p"))["_p"].fill_null(False).to_list()
        df = df.with_columns(pl.Series("_p", passed))
        df = df.with_columns((pl.col("_hard_ok") & pl.col("_p")).alias("_hard_ok"))
        for s, ok in zip(df["symbol"].to_list(), passed, strict=False):
            if not ok:
                hard_fails.setdefault(s, []).append(r.get("name") or r["id"])
    soft_details: dict[str, list[dict]] = {s: [] for s in df["symbol"].to_list()}
    for r in soft_rules:
        raw_score = df.select(rule_score_expr(r).alias("_rs"))["_rs"].fill_null(0.0).to_list()
        hit = df.select(rule_hit_expr(r).alias("_h"))["_h"].fill_null(False).to_list()
        w = float(r.get("weight", WEIGHT_INIT))
        df = df.with_columns(pl.Series("_rs", [float(v) * w for v in raw_score]))
        df = df.with_columns((pl.col("_soft_score") + pl.col("_rs")).alias("_soft_score"))
        for s, rs, h in zip(df["symbol"].to_list(), raw_score, hit, strict=False):
            if h:
                soft_details[s].append({"rule_id": r["id"], "name": r.get("name"), "weight": w,
                                        "raw_score": round(float(rs), 2), "contribution": round(float(rs) * w, 2)})
    eff_threshold = settings_pool_threshold if soft_rules else 0.0
    # 只有通过硬规则且软规则分达标的股票参与 top_n 排名，
    # 避免被硬规则剔除的高分股占用入池名额导致池子不足 N 只。
    eligible = (
        df.filter(pl.col("_hard_ok") & (pl.col("_soft_score") >= eff_threshold))
        .sort(["_soft_score", "symbol"], descending=[True, False])
        .with_row_index("_rank")
    )
    rank_map = {r["symbol"]: int(r["_rank"]) + 1 for r in eligible.to_dicts()}
    ranked = df.sort(["_soft_score", "symbol"], descending=[True, False])
    rows_by_symbol = {r["symbol"]: r for r in ranked.to_dicts()}
    pool: list[dict] = []
    not_in_pool: list[dict] = []
    pool_candidates = []
    for r in ranked.to_dicts():
        sym = r["symbol"]
        score = float(r.get("_soft_score") or 0.0)
        reasons: list[str] = []
        category = None
        rank = rank_map.get(sym)
        if not r.get("_hard_ok"):
            category = "hard_rule"
            reasons.extend([f"触发硬规则：{x}" for x in hard_fails.get(sym, [])] or ["未通过硬规则"])
        elif score < eff_threshold:
            category = "soft_threshold"
            reasons.append(f"软规则加权分不足({round(score, 2)}<{eff_threshold})")
        elif top_n > 0 and rank is not None and rank > top_n:
            category = "top_n"
            reasons.append(f"排名未进前 {top_n}")
        if category is None:
            pool_candidates.append(r)
        else:
            rec = {
                "symbol": sym, "name": names.get(sym, ""), "close": _round(r.get("close"), 2),
                "score": round(score, 2), "reason_category": category, "reasons": reasons,
                "fwd_1": _round(r.get("fwd_1")), "fwd_5": _round(r.get("fwd_5")),
                "fwd_10": _round(r.get("fwd_10")), "fwd_20": _round(r.get("fwd_20")),
                "returns_status": {str(h): ("待定" if r.get(f"fwd_{h}") is None else "已成熟") for h in cfg.get("horizons", [1, 5, 10, 20])},
            }
            not_in_pool.append(rec)
    # 未入池统计
    stats: dict = {
        "count": len(not_in_pool),
        "by_category": {c: sum(1 for x in not_in_pool if x["reason_category"] == c) for c in ("hard_rule", "soft_threshold", "top_n")},
        "horizons": {},
    }
    for h in cfg.get("horizons", [1, 5, 10, 20]):
        vals = [x[f"fwd_{h}"] for x in not_in_pool if x.get(f"fwd_{h}") is not None]
        vals_sorted = sorted(vals)
        med = None
        if vals_sorted:
            m = len(vals_sorted) // 2
            med = vals_sorted[m] if len(vals_sorted) % 2 else (vals_sorted[m - 1] + vals_sorted[m]) / 2
        stats["horizons"][str(h)] = {
            "matured": len(vals),
            "pending": len(not_in_pool) - len(vals),
            "mean": _round(sum(vals) / len(vals)) if vals else None,
            "median": _round(med) if med is not None else None,
            "win_rate": _round(sum(1 for v in vals if v > 0) / len(vals)) if vals else None,
        }
    pool_set = {r["symbol"] for r in pool_candidates}
    for r in pool_candidates:
        sym = r["symbol"]
        pool.append({
            "symbol": sym, "name": names.get(sym, ""), "close": _round(r.get("close"), 2),
            "score": round(float(r.get("_soft_score") or 0.0), 2),
            "soft_details": soft_details.get(sym, []),
            "hard_passed": True,
            "fwd_1": _round(r.get("fwd_1")), "fwd_5": _round(r.get("fwd_5")),
            "fwd_10": _round(r.get("fwd_10")), "fwd_20": _round(r.get("fwd_20")),
        })

    # ── 池内信号与建议仓位 ──
    holdings = portfolio.setdefault("positions", {})
    nav_hist = portfolio.setdefault("nav", [])
    last_nav_entry = nav_hist[-1] if nav_hist else None
    float(last_nav_entry.get("nav")) if last_nav_entry and last_nav_entry.get("date") != day else None
    # 当前权益（用今日收盘价）
    equity_now = float(portfolio.get("cash", cfg.get("initial_cash", 1_000_000.0))) + _positions_value(holdings, row_by_symbol)
    peak = max([float(x.get("nav", 0.0)) for x in nav_hist if x.get("date") != day] + [equity_now])
    drawdown = 1.0 - equity_now / peak if peak > 0 else 0.0
    max_exposure = float(cfg.get("max_exposure", 0.8))
    if drawdown > float(cfg.get("drawdown_brake", 0.15)):
        max_exposure *= 0.5
    max_positions = int(cfg.get("max_positions", 10))
    single_cap = float(cfg.get("single_position_cap", 0.10))
    vol_target = float(cfg.get("vol_target", 0.25))
    industry_cap = float(cfg.get("industry_cap", 0.30))
    cash_floor = float(cfg.get("cash_floor", 0.05))

    signals_out: list[dict] = []
    new_orders: list[dict] = []
    # 当前行业暴露
    used_industry: dict[str, float] = {}
    for s, pos in holdings.items():
        ind = industries.get(s, "_unknown")
        close = _safe((row_by_symbol.get(s) or {}).get("raw_close")) or float(pos.get("last_price") or 0.0)
        used_industry[ind] = used_industry.get(ind, 0.0) + close * int(pos.get("qty", 0)) / max(equity_now, 1.0)
    planned_exposure = sum(
        (_safe((row_by_symbol.get(s) or {}).get("raw_close")) or 0.0) * int(p.get("qty", 0)) / max(equity_now, 1.0)
        for s, p in holdings.items()
    )
    planned_count = len(holdings)
    for sym in sorted(pool_set):
        row = rows_by_symbol[sym]
        fired = []
        for r in buy_rules:
            try:
                hit = bool(today.filter(pl.col("symbol") == sym).select(rule_hit_expr(r).alias("h")).item())
            except Exception:  # noqa: BLE001
                hit = False
            if hit:
                fired.append({"rule_id": r["id"], "name": r.get("name"), "weight": float(r.get("weight", 1.0))})
        total_score = sum(f["weight"] for f in fired)
        triggered = total_score >= buy_threshold
        suggested = 0.0
        after = 0.0
        skip_reason = ""
        if triggered and sym in holdings:
            skip_reason = "已持仓"
        elif triggered:
            base = max_exposure / max(1, max_positions)
            strength = min(2.0, total_score / max(buy_threshold, 1e-9))
            suggested = min(single_cap, base * strength)
            vol = _safe(row.get("annual_vol_20d"))
            if vol is not None and vol > 0 and vol > vol_target:
                suggested *= min(1.0, vol_target / vol)
            # 组合回撤制动 + 总仓上限
            room = max(0.0, max_exposure - planned_exposure)
            if suggested > room:
                suggested = room
            # 现金底仓
            cash_room = max(0.0, (1.0 - cash_floor) - planned_exposure)
            suggested = min(suggested, cash_room)
            # 最大持仓数
            if planned_count >= max_positions:
                skip_reason = "最大持仓数已满"
                suggested = 0.0
            # 行业集中度（仅当前快照可用；无行业数据时跳过并标注）
            ind = industries.get(sym)
            if suggested > 0 and ind is not None and industry_cap > 0:
                ind_room = max(0.0, industry_cap - used_industry.get(ind, 0.0))
                if suggested > ind_room:
                    suggested = ind_room
                if suggested <= 1e-6:
                    skip_reason = "行业集中度上限"
            if suggested > 0:
                after = suggested
                used_industry[ind or "_unknown"] = used_industry.get(ind or "_unknown", 0.0) + suggested
                planned_exposure += suggested
                planned_count += 1
                buy_rule_map = {r["id"]: r for r in buy_rules}
                risk_override: dict = {}
                # 权重更高/后触发的信号覆盖先前的同名字段；未声明的字段沿用全局风控
                for f in sorted(fired, key=lambda x: x.get("weight", 0.0)):
                    risk_override.update(_signal_risk_overrides(buy_rule_map.get(f["rule_id"])))
                new_orders.append({
                    "symbol": sym, "name": names.get(sym, ""), "suggested_weight": round(suggested, 4),
                    "score": round(total_score, 2), "signals": [f["rule_id"] for f in fired],
                    "risk_override": risk_override,
                    "created_date": day, "reason": "买入信号加权达标",
                })
        signals_out.append({
            "symbol": sym, "name": names.get(sym, ""), "close": _round(row.get("close"), 2),
            "fired": fired, "total_score": round(total_score, 2), "triggered": triggered,
            "suggested_weight": round(suggested, 4), "after_constraints_weight": round(after, 4),
            "skip_reason": skip_reason,
        })

    # ── 持仓卖出/风控检查（生成次日挂单） ──
    pending_sells = portfolio.setdefault("pending_sells", [])
    already_sell = {o["symbol"] for o in pending_sells}
    risk = _risk_params(rules, cfg)
    buy_dates = [str(d) for d in dates]
    for sym, pos in list(holdings.items()):
        if sym in already_sell:
            continue
        row = row_by_symbol.get(sym)
        if row is None:
            continue
        close = _safe(row.get("raw_close"))
        if close is None:
            continue
        reason = None
        # 普通卖出信号加权
        sell_score = 0.0
        for r in sell_rules:
            try:
                hit = bool(today.filter(pl.col("symbol") == sym).select(rule_hit_expr(r).alias("h")).item())
            except Exception:  # noqa: BLE001
                hit = False
            if hit:
                sell_score += float(r.get("weight", 1.0))
        if sell_rules and sell_score >= sell_threshold:
            reason = f"卖出信号加权达标({round(sell_score, 2)})"
        eff_risk = _effective_risk(risk, pos.get("risk_override"))
        avg_cost = float(pos.get("avg_cost", 0.0))
        if avg_cost > 0:
            if close <= avg_cost * (1 - eff_risk["stop_loss_pct"]):
                reason = f"止损触发({eff_risk['stop_loss_pct'] * 100:.1f}%)"
            elif close >= avg_cost * (1 + eff_risk["take_profit_pct"]):
                reason = f"止盈触发({eff_risk['take_profit_pct'] * 100:.1f}%)"
        buy_date = str(pos.get("buy_date") or day)
        held_days = sum(1 for d in buy_dates if buy_date < d <= day)
        if held_days >= eff_risk["max_hold_days"]:
            reason = f"持有到期({eff_risk['max_hold_days']}日)"
        if reason:
            pending_sells.append({"symbol": sym, "reason": reason, "created_date": day})

    # ── 生成次日买入挂单 ──
    portfolio["pending_buys"] = new_orders

    # ── 记录净值（同一天重跑则覆盖） ──
    positions_value = _positions_value(holdings, row_by_symbol)
    nav = float(portfolio.get("cash", 0.0)) + positions_value
    nav_hist = [x for x in nav_hist if x.get("date") != day]
    nav_hist.append({"date": day, "nav": round(nav, 2), "cash": round(float(portfolio.get("cash", 0.0)), 2),
                     "market_value": round(positions_value, 2)})
    nav_hist.sort(key=lambda x: x["date"])
    portfolio["nav"] = nav_hist
    portfolio["last_run_date"] = day
    portfolio["last_close_date"] = day

    payload = {
        "status": "ok",
        "date": day,
        "generated_at": now_iso(),
        "data_note": cfg.get("data_note", ""),
        "thresholds": {"pool_threshold": eff_threshold, "buy_threshold": buy_threshold,
                       "sell_threshold": sell_threshold, "top_n": top_n,
                       "max_positions": max_positions, "single_position_cap": single_cap,
                       "max_exposure": round(max_exposure, 4), "drawdown": round(drawdown, 4),
                       "industry_cap": industry_cap, "industry_available": bool(industries)},
        "pool": pool,
        "not_in_pool": not_in_pool,
        "not_in_pool_stats": stats,
        "signals": signals_out,
        "pending_sells": pending_sells,
        "portfolio": {"cash": round(float(portfolio.get("cash", 0.0)), 2), "nav": round(nav, 2),
                      "positions": len(holdings)},
        "data_limits": {
            "no_historical_st_or_delist": True,
            "industry_history": "行业集中度优先使用当日归档快照，其次最近归档/当前快照",
            "limit_pct": "板块默认幅度，不识别历史 ST 5%",
            "suspension": "当日无日线按停牌不可成交",
        },
    }
    if persist:
        store.save_daily(day, payload)
        store.save_portfolio(portfolio)
        from app.market_time import cn_today
        from app.rulebook.notify import notify_daily

        # 仅当日清单推送飞书；历史/节假日补算不重复打扰，重算保持幂等。
        if day == cn_today().isoformat():
            notify_daily(cfg, payload)
    return payload


def get_daily(store: RulebookStore, *, day: str | None = None, sort_by: str | None = None,
              reason: str | None = None) -> dict | None:
    days = store.list_daily_days()
    target = day if day else (days[-1] if days else None)
    if not target:
        return None
    data = store.load_daily(target)
    if data is None:
        return None
    items = list(data.get("not_in_pool") or [])
    if reason:
        items = [x for x in items if x.get("reason_category") == reason]
    if sort_by in ("fwd_1", "fwd_5", "fwd_10", "fwd_20", "score"):
        items.sort(key=lambda x: (x.get(sort_by) is None, -(x.get(sort_by) or -1e9)))
    out = dict(data)
    out["not_in_pool"] = items
    out["available_days"] = days
    return out


def portfolio_report(store: RulebookStore) -> dict:
    cfg = store.load_settings()
    pf = store.load_portfolio(cfg)
    nav = pf.get("nav") or []
    trades = pf.get("trades") or []
    initial = float(pf.get("initial_cash", cfg.get("initial_cash", 1_000_000.0)))
    navs = [float(x.get("nav", 0.0)) for x in nav if x.get("nav") is not None]
    last_nav = navs[-1] if navs else initial
    total_return = (last_nav / initial - 1.0) if initial else 0.0
    # 最大回撤
    peak = 0.0
    max_dd = 0.0
    for v in navs or [initial]:
        peak = max(peak, v)
        if peak > 0:
            max_dd = max(max_dd, 1.0 - v / peak)
    # 日收益统计
    rets = []
    for a, b in itertools.pairwise(navs):
        if a > 0:
            rets.append(b / a - 1.0)
    vol = None
    sharpe = None
    if len(rets) >= 2:
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        sd = math.sqrt(var)
        vol = sd * math.sqrt(252)
        sharpe = (mean / sd * math.sqrt(252)) if sd > 1e-12 else None
    sell_trades = [t for t in trades if t.get("side") == "sell" and t.get("status") == "filled"]
    wins = [float(t.get("pnl") or 0.0) for t in sell_trades if float(t.get("pnl") or 0.0) > 0]
    losses = [float(t.get("pnl") or 0.0) for t in sell_trades if float(t.get("pnl") or 0.0) < 0]
    win_rate = (len(wins) / len(sell_trades)) if sell_trades else None
    pl_ratio = (sum(wins) / len(wins)) / abs(sum(losses) / len(losses)) if wins and losses else None
    total_fee = sum(float(t.get("fee") or 0.0) for t in trades if t.get("status") == "filled")
    turnover = sum(abs(float(t.get("price") or 0.0) * int(t.get("qty") or 0)) for t in trades
                   if t.get("status") == "filled") / (sum(navs) / len(navs)) if navs else None
    # 月度切片
    by_month: dict[str, list[dict]] = {}
    for x in nav:
        by_month.setdefault(str(x.get("date"))[:7], []).append(x)
    monthly = []
    prev_end = initial
    for m in sorted(by_month):
        end_nav = float(by_month[m][-1].get("nav", 0.0))
        monthly.append({"month": m, "start_nav": round(prev_end, 2), "end_nav": round(end_nav, 2),
                        "return": round(end_nav / prev_end - 1.0, 6) if prev_end else None})
        prev_end = end_nav
    # 成本敏感性：额外 10bps 双边成本对累计收益的粗略影响
    cost_sensitivity = total_return - (turnover or 0.0) * 0.001
    return {
        "initial_cash": initial,
        "cash": pf.get("cash"),
        "positions": pf.get("positions") or {},
        "pending_buys": pf.get("pending_buys") or [],
        "pending_sells": pf.get("pending_sells") or [],
        "trades": trades[-200:],
        "nav": nav,
        "monthly": monthly,
        "metrics": {
            "total_return": round(total_return, 6),
            "max_drawdown": round(max_dd, 6),
            "annualized_volatility": round(vol, 6) if vol is not None else None,
            "sharpe": round(sharpe, 4) if sharpe is not None else None,
            "win_rate": round(win_rate, 4) if win_rate is not None else None,
            "profit_loss_ratio": round(pl_ratio, 4) if pl_ratio is not None else None,
            "turnover": round(turnover, 4) if turnover is not None else None,
            "total_fee": round(total_fee, 2),
            "cost_sensitivity_extra_10bp": round(cost_sensitivity, 6),
            "trades": len([t for t in trades if t.get("status") == "filled"]),
        },
        "nav_summary": {"last_nav": round(last_nav, 2), "total_return": round(total_return, 6),
                        "max_drawdown": round(max_dd, 6), "last_date": nav[-1]["date"] if nav else None},
        "note": "模拟组合为规则库独立持续账本，使用不复权开盘价成交、T+1、涨跌停/停牌/流动性约束与可配费用；权重调整不重置净值。",
    }
