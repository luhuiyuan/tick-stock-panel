"""候选准入的组合回测复核。

沿用规则库统一的硬规则/软规则/买卖信号口径，在开发窗口内做一遍带成本的
组合级模拟：每日收盘选池、次日开盘买入、T+1、止盈止损/卖出信号/到期卖出，
输出绝对收益、最大回撤、夏普、成交次数与胜率，作为单规则统计之外的组合复核。
"""
from __future__ import annotations

import logging
import math
from datetime import date

import polars as pl

from app.rulebook.dsl import hard_rule_pass_expr, rule_hit_expr, rule_score_expr

logger = logging.getLogger(__name__)


def _weighted_hit_score(rules: list[dict]) -> pl.Expr:
    score = pl.lit(0.0)
    for r in rules:
        w = float(r.get("weight", 1.0))
        score = score + pl.when(rule_hit_expr(r)).then(w).otherwise(0.0)
    return score.fill_null(0.0)


def _risk_params(rules: list[dict], cfg: dict) -> dict:
    risk = next((r for r in rules if r.get("type") == "risk_sell"), None)
    params = (risk or {}).get("params") or {}
    return {
        "stop_loss": float(params.get("stop_loss_pct", cfg.get("risk_stop_loss_pct", 0.05)) or 0.05),
        "take_profit": float(params.get("take_profit_pct", cfg.get("risk_take_profit_pct", 0.10)) or 0.10),
        "max_hold_days": int(params.get("max_hold_days", cfg.get("risk_max_hold_days", 10)) or 10),
    }


def _metrics(nav_values: list[float], trades: list[dict], closed_pnls: list[float]) -> dict:
    if not nav_values:
        return {"total_return": 0.0, "annualized_return": 0.0, "max_drawdown": 0.0,
                "sharpe": 0.0, "trades": len(trades), "closed_trades": 0, "win_rate": None}
    initial = nav_values[0] if nav_values[0] > 0 else 1.0
    final = nav_values[-1]
    total_return = final / initial - 1.0
    days = max(1, len(nav_values) - 1)
    annualized = (1.0 + total_return) ** (252.0 / days) - 1.0 if total_return > -1 else -1.0
    peak = nav_values[0]
    max_dd = 0.0
    for v in nav_values:
        peak = max(peak, v)
        if peak > 0:
            max_dd = max(max_dd, 1.0 - v / peak)
    rets = [nav_values[i] / nav_values[i - 1] - 1.0 for i in range(1, len(nav_values)) if nav_values[i - 1] > 0]
    sharpe = 0.0
    if len(rets) >= 2:
        mean = sum(rets) / len(rets)
        var = sum((x - mean) ** 2 for x in rets) / (len(rets) - 1)
        std = math.sqrt(var)
        if std > 1e-12:
            sharpe = mean / std * math.sqrt(252.0)
    return {
        "total_return": round(total_return, 6),
        "annualized_return": round(annualized, 6),
        "max_drawdown": round(max_dd, 6),
        "sharpe": round(sharpe, 4),
        "trades": len(trades),
        "closed_trades": len(closed_pnls),
        "win_rate": round(sum(1 for p in closed_pnls if p > 0) / len(closed_pnls), 4) if closed_pnls else None,
    }


def run_portfolio_review(
    panel: pl.DataFrame,
    candidate: dict,
    active_rules: list[dict],
    cfg: dict,
    *,
    start: date | None,
    end: date | None,
) -> dict:
    """在 start~end 开发窗口上，以「生效规则 + 候选」跑组合级回测复核。"""
    base = {"candidate_id": candidate.get("id"), "candidate_type": candidate.get("type"),
            "status": "skipped", "reason": ""}
    if panel.is_empty() or not {"date", "symbol", "open", "close"} <= set(panel.columns):
        return {**base, "reason": "面板为空或缺少 OHLC 列"}
    w = panel.filter(pl.col("date") >= start) if start is not None else panel
    if end is not None:
        w = w.filter(pl.col("date") <= end)
    if w.is_empty():
        return {**base, "reason": "评估窗口无数据"}
    if "next_open" not in w.columns:
        w = w.with_columns(pl.col("open").shift(-1).over("symbol").alias("next_open"))

    rules = [r for r in active_rules if r.get("id") != candidate.get("id")] + [candidate]
    hard_rules = [r for r in rules if r.get("type") == "hard_rule"]
    soft_rules = [r for r in rules if r.get("type") == "soft_rule"]
    buy_rules = [r for r in rules if r.get("type") == "buy_signal"]
    sell_rules = [r for r in rules if r.get("type") == "sell_signal"]
    risk = _risk_params(rules, cfg)
    pool_threshold = float(cfg.get("pool_threshold", 0.5))
    top_n = int(cfg.get("top_n", 50))
    buy_threshold = float(cfg.get("buy_threshold", 1.0))
    sell_threshold = float(cfg.get("sell_threshold", 1.0))
    max_positions = int(cfg.get("max_positions", 10))
    max_exposure = float(cfg.get("max_exposure", 0.8))
    single_cap = float(cfg.get("single_position_cap", 0.10))
    commission = float(cfg.get("commission_pct", 0.00025))
    stamp = float(cfg.get("stamp_tax_pct", 0.001))
    slippage = float(cfg.get("slippage_pct", 0.002))

    hard_expr = pl.lit(True)
    for r in hard_rules:
        hard_expr = hard_expr & hard_rule_pass_expr(r).fill_null(False)
    soft_expr = pl.lit(0.0)
    for r in soft_rules:
        soft_expr = soft_expr + rule_score_expr(r).fill_null(0.0) * float(r.get("weight", 1.0))
    try:
        w = w.with_columns(
            hard_expr.alias("_hard_ok"),
            soft_expr.alias("_soft_score"),
            (_weighted_hit_score(buy_rules) if buy_rules else pl.lit(0.0)).alias("_buy_score"),
            (_weighted_hit_score(sell_rules) if sell_rules else pl.lit(0.0)).alias("_sell_score"),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("rulebook portfolio review feature calc failed: %s", e)
        return {**base, "reason": f"特征计算失败: {e}"}

    w = w.sort(["date", "symbol"])
    day_frames = w.partition_by("date", maintain_order=True)
    if not day_frames:
        return {**base, "reason": "无交易日"}

    cash = float(cfg.get("initial_cash", 1_000_000.0))
    initial_cash = cash
    positions: dict[str, dict] = {}
    pending: list[dict] = []
    nav_map: dict[str, float] = {}
    nav_hist: list[dict] = []
    trades: list[dict] = []
    closed_pnls: list[float] = []
    day_rows: list[tuple] = []
    for fr in day_frames:
        d = fr["date"][0]
        day_rows.append((d, {row["symbol"]: row for row in fr.iter_rows(named=True)}))

    for di, (d, rows) in enumerate(day_rows):
        # 1. 开盘执行上一交易日收盘生成的买入挂单
        if pending:
            eq_open = cash + sum(
                p["qty"] * ((rows.get(sym) or {}).get("open") or p["avg_cost"])
                for sym, p in positions.items()
            )
            for order in pending:
                sym = order["symbol"]
                if sym in positions:
                    continue
                row = rows.get(sym)
                if not row or row.get("one_word_limit_up"):
                    continue
                price = row.get("open")
                if price is None or price <= 0:
                    continue
                target_val = min(cash, max(0.0, eq_open * float(order["weight"])))
                if target_val <= 1e-6:
                    continue
                buy_fee_rate = commission + slippage
                qty = target_val / (price * (1.0 + buy_fee_rate))
                if qty <= 0:
                    continue
                spent = qty * price * (1.0 + buy_fee_rate)
                if spent > cash:
                    qty = cash / (price * (1.0 + buy_fee_rate))
                    spent = qty * price * (1.0 + buy_fee_rate)
                cash -= spent
                positions[sym] = {"qty": qty, "avg_cost": price, "buy_date": d, "buy_idx": di, "buy_cost": spent}
                trades.append({"date": str(d), "symbol": sym, "side": "buy", "price": round(price, 3),
                               "qty": round(qty, 2), "amount": round(spent, 2), "reason": "买入信号达标"})
            pending = []

        # 2. 收盘检查卖出（T+1：买入当日不卖）
        for sym in list(positions):
            pos = positions[sym]
            if pos["buy_idx"] >= di:
                continue
            row = rows.get(sym)
            if not row:
                continue
            close = row.get("close")
            if close is None or close <= 0:
                continue
            reason = None
            if sell_rules and float(row.get("_sell_score") or 0.0) >= sell_threshold:
                reason = "卖出信号加权达标"
            # 买入成本为复权价，止损/止盈必须用同一复权 close，避免除权日误触发
            if pos["avg_cost"] > 0:
                if close <= pos["avg_cost"] * (1.0 - risk["stop_loss"]):
                    reason = f"止损({risk['stop_loss'] * 100:.1f}%)"
                elif close >= pos["avg_cost"] * (1.0 + risk["take_profit"]):
                    reason = f"止盈({risk['take_profit'] * 100:.1f}%)"
            if di - pos["buy_idx"] >= risk["max_hold_days"]:
                reason = f"持有到期({risk['max_hold_days']}日)"
            if reason:
                gross = pos["qty"] * close
                fee = gross * (commission + stamp + slippage)
                cash += gross - fee
                pnl = gross - fee - pos["buy_cost"]
                closed_pnls.append(pnl)
                trades.append({"date": str(d), "symbol": sym, "side": "sell", "price": round(close, 3),
                               "qty": round(pos["qty"], 2), "amount": round(gross - fee, 2),
                               "pnl": round(pnl, 2), "reason": reason})
                del positions[sym]

        # 3. 收盘估值
        pos_val = sum(p["qty"] * ((rows.get(sym) or {}).get("close") or p["avg_cost"]) for sym, p in positions.items())
        equity = cash + pos_val
        nav_map[str(d)] = equity
        nav_hist.append(equity)

        # 4. 生成次日买入计划
        if di == len(day_rows) - 1:
            continue
        day_df = day_frames[di]
        pool = day_df.filter(pl.col("_hard_ok"))
        if soft_rules:
            pool = pool.filter(pl.col("_soft_score") >= pool_threshold)
        if top_n > 0:
            pool = pool.sort(["_soft_score", "symbol"], descending=[True, False]).head(top_n)
        if pool.is_empty():
            pending = []
            continue
        if buy_rules:
            picks = pool.filter(pl.col("_buy_score") >= buy_threshold).sort(
                ["_buy_score", "_soft_score", "symbol"], descending=[True, True, False],
            )
        else:
            picks = pool.sort(["_soft_score", "symbol"], descending=[True, False])
        slots = max(0, max_positions - len(positions))
        if slots <= 0 or equity <= 0:
            pending = []
            continue
        exposure = pos_val / equity
        room = max(0.0, max_exposure - exposure)
        base_w = min(single_cap, max_exposure / max_positions) if max_positions > 0 else single_cap
        orders: list[dict] = []
        for r in picks.iter_rows(named=True):
            sym = r["symbol"]
            if sym in positions:
                continue
            if len(orders) >= slots or room <= 1e-9:
                break
            wt = min(base_w, room)
            if wt <= 0:
                continue
            orders.append({"symbol": sym, "weight": wt,
                           "score": float(r.get("_buy_score") or r.get("_soft_score") or 0.0)})
            room -= wt
        pending = orders

    metrics = _metrics(nav_hist, trades, closed_pnls)
    return {
        **base,
        "status": "ok",
        "window": {"start": str(day_rows[0][0]), "end": str(day_rows[-1][0])},
        "trading_days": len(day_rows),
        "initial_cash": round(initial_cash, 2),
        "final_nav": round(nav_hist[-1], 2) if nav_hist else round(initial_cash, 2),
        "metrics": metrics,
        "nav": [{"date": k, "nav": round(v, 2)} for k, v in nav_map.items()],
        "trades_count": len(trades),
        "cost_model": {"commission_pct": commission, "stamp_tax_pct": stamp, "slippage_pct": slippage},
        "risk": risk,
    }

def run_portfolio_review_streaming(
    data_dir,
    candidate: dict,
    active_rules: list[dict],
    cfg: dict,
    *,
    start: date | None,
    end: date | None,
) -> dict:
    """分块流式组合回测复核：跨块保留持仓/现金/挂单状态，避免一次性加载 5 年面板。"""
    from app.rulebook.streaming import iter_feature_chunks, list_trading_dates

    base = {"candidate_id": candidate.get("id"), "candidate_type": candidate.get("type"),
            "status": "skipped", "reason": ""}
    all_dates = list_trading_dates(data_dir)
    if not all_dates:
        return {**base, "reason": "无交易日数据"}
    dates = [d for d in all_dates if (start is None or d >= start) and (end is None or d <= end)]
    if not dates:
        return {**base, "reason": "评估窗口无数据"}
    rules = [r for r in active_rules if r.get("id") != candidate.get("id")] + [candidate]
    hard_rules = [r for r in rules if r.get("type") == "hard_rule"]
    soft_rules = [r for r in rules if r.get("type") == "soft_rule"]
    buy_rules = [r for r in rules if r.get("type") == "buy_signal"]
    sell_rules = [r for r in rules if r.get("type") == "sell_signal"]
    risk = _risk_params(rules, cfg)
    pool_threshold = float(cfg.get("pool_threshold", 0.5))
    top_n = int(cfg.get("top_n", 50))
    buy_threshold = float(cfg.get("buy_threshold", 1.0))
    sell_threshold = float(cfg.get("sell_threshold", 1.0))
    max_positions = int(cfg.get("max_positions", 10))
    max_exposure = float(cfg.get("max_exposure", 0.8))
    single_cap = float(cfg.get("single_position_cap", 0.10))
    commission = float(cfg.get("commission_pct", 0.00025))
    stamp = float(cfg.get("stamp_tax_pct", 0.001))
    slippage = float(cfg.get("slippage_pct", 0.002))
    hard_expr = pl.lit(True)
    for r in hard_rules:
        hard_expr = hard_expr & hard_rule_pass_expr(r).fill_null(False)
    soft_expr = pl.lit(0.0)
    for r in soft_rules:
        soft_expr = soft_expr + rule_score_expr(r).fill_null(0.0) * float(r.get("weight", 1.0))
    cash = float(cfg.get("initial_cash", 1_000_000.0))
    initial_cash = cash
    positions: dict[str, dict] = {}
    pending: list[dict] = []
    nav_map: dict[str, float] = {}
    nav_hist: list[float] = []
    trades: list[dict] = []
    closed_pnls: list[float] = []
    di = 0
    first_day = last_day = None
    chunk_iter = iter(iter_feature_chunks(data_dir, rules, dates))
    current = next(chunk_iter, None)
    while current is not None:
        _cs, _ce, chunk = current
        next_chunk = next(chunk_iter, None)
        is_last_chunk = next_chunk is None
        try:
            w = chunk.with_columns(
                hard_expr.alias("_hard_ok"),
                soft_expr.alias("_soft_score"),
                (_weighted_hit_score(buy_rules) if buy_rules else pl.lit(0.0)).alias("_buy_score"),
                (_weighted_hit_score(sell_rules) if sell_rules else pl.lit(0.0)).alias("_sell_score"),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("rulebook portfolio streaming feature calc failed: %s", e)
            return {**base, "reason": f"特征计算失败: {e}"}
        w = w.filter((pl.col("date") >= dates[0]) & (pl.col("date") <= dates[-1])).sort(["date", "symbol"])
        frames = w.partition_by("date", maintain_order=True)
        for fi, day_df in enumerate(frames):
            d = day_df["date"][0]
            first_day = first_day or d
            last_day = d
            rows = {row["symbol"]: row for row in day_df.iter_rows(named=True)}
            # 1. 开盘执行上一交易日收盘生成的买入挂单
            if pending:
                eq_open = cash + sum(
                    p["qty"] * ((rows.get(sym) or {}).get("open") or p["avg_cost"])
                    for sym, p in positions.items()
                )
                for order in pending:
                    sym = order["symbol"]
                    if sym in positions:
                        continue
                    row = rows.get(sym)
                    if not row or row.get("one_word_limit_up"):
                        continue
                    price = row.get("open")
                    if price is None or price <= 0:
                        continue
                    target_val = min(cash, max(0.0, eq_open * float(order["weight"])))
                    if target_val <= 1e-6:
                        continue
                    buy_fee_rate = commission + slippage
                    qty = target_val / (price * (1.0 + buy_fee_rate))
                    if qty <= 0:
                        continue
                    spent = qty * price * (1.0 + buy_fee_rate)
                    if spent > cash:
                        qty = cash / (price * (1.0 + buy_fee_rate))
                        spent = qty * price * (1.0 + buy_fee_rate)
                    cash -= spent
                    positions[sym] = {"qty": qty, "avg_cost": price, "buy_date": d, "buy_idx": di, "buy_cost": spent}
                    trades.append({"date": str(d), "symbol": sym, "side": "buy", "price": round(price, 3),
                                   "qty": round(qty, 2), "amount": round(spent, 2), "reason": "买入信号达标"})
                pending = []
            # 2. 收盘检查卖出（T+1）
            for sym in list(positions):
                pos = positions[sym]
                if pos["buy_idx"] >= di:
                    continue
                row = rows.get(sym)
                if not row:
                    continue
                close = row.get("close")
                if close is None or close <= 0:
                    continue
                reason = None
                if sell_rules and float(row.get("_sell_score") or 0.0) >= sell_threshold:
                    reason = "卖出信号加权达标"
                # 买入成本为复权价，止损/止盈必须用同一复权 close，避免除权日误触发
                if pos["avg_cost"] > 0:
                    if close <= pos["avg_cost"] * (1.0 - risk["stop_loss"]):
                        reason = f"止损({risk['stop_loss'] * 100:.1f}%)"
                    elif close >= pos["avg_cost"] * (1.0 + risk["take_profit"]):
                        reason = f"止盈({risk['take_profit'] * 100:.1f}%)"
                if di - pos["buy_idx"] >= risk["max_hold_days"]:
                    reason = f"持有到期({risk['max_hold_days']}日)"
                if reason:
                    gross = pos["qty"] * close
                    fee = gross * (commission + stamp + slippage)
                    cash += gross - fee
                    pnl = gross - fee - pos["buy_cost"]
                    closed_pnls.append(pnl)
                    trades.append({"date": str(d), "symbol": sym, "side": "sell", "price": round(close, 3),
                                   "qty": round(pos["qty"], 2), "amount": round(gross - fee, 2),
                                   "pnl": round(pnl, 2), "reason": reason})
                    del positions[sym]
            # 3. 收盘估值
            pos_val = sum(p["qty"] * ((rows.get(sym) or {}).get("close") or p["avg_cost"]) for sym, p in positions.items())
            equity = cash + pos_val
            nav_map[str(d)] = equity
            nav_hist.append(equity)
            # 4. 生成次日买入计划（非最后一块的最后一天也要生成，供下一块首日执行）
            is_last_overall = is_last_chunk and fi == len(frames) - 1
            if not is_last_overall:
                pool = day_df.filter(pl.col("_hard_ok"))
                if soft_rules:
                    pool = pool.filter(pl.col("_soft_score") >= pool_threshold)
                if top_n > 0:
                    pool = pool.sort(["_soft_score", "symbol"], descending=[True, False]).head(top_n)
                if pool.is_empty():
                    pending = []
                else:
                    if buy_rules:
                        picks = pool.filter(pl.col("_buy_score") >= buy_threshold).sort(
                            ["_buy_score", "_soft_score", "symbol"], descending=[True, True, False],
                        )
                    else:
                        picks = pool.sort(["_soft_score", "symbol"], descending=[True, False])
                    slots = max(0, max_positions - len(positions))
                    if slots <= 0 or equity <= 0:
                        pending = []
                    else:
                        exposure = pos_val / equity
                        room = max(0.0, max_exposure - exposure)
                        base_w = min(single_cap, max_exposure / max_positions) if max_positions > 0 else single_cap
                        orders: list[dict] = []
                        for r in picks.iter_rows(named=True):
                            sym = r["symbol"]
                            if sym in positions:
                                continue
                            if len(orders) >= slots or room <= 1e-9:
                                break
                            wt = min(base_w, room)
                            if wt <= 0:
                                continue
                            orders.append({"symbol": sym, "weight": wt,
                                           "score": float(r.get("_buy_score") or r.get("_soft_score") or 0.0)})
                            room -= wt
                        pending = orders
            di += 1
        current = next_chunk
    if not nav_hist:
        return {**base, "reason": "评估窗口无数据"}
    metrics = _metrics(nav_hist, trades, closed_pnls)
    return {
        **base,
        "status": "ok",
        "window": {"start": str(first_day), "end": str(last_day)},
        "trading_days": len(nav_hist),
        "initial_cash": round(initial_cash, 2),
        "final_nav": round(nav_hist[-1], 2),
        "metrics": metrics,
        "nav": [{"date": k, "nav": round(v, 2)} for k, v in nav_map.items()],
        "trades_count": len(trades),
        "cost_model": {"commission_pct": commission, "stamp_tax_pct": stamp, "slippage_pct": slippage},
        "risk": risk,
    }
