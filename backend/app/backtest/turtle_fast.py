"""Numba fast path for turtle signal generation.

``replay_turtle`` in :mod:`app.backtest.swing_rules` is the reference
implementation and still fills the full ``BookResult`` (trades, lots, cash).
Signal generation only consumes ``entry``/``exit``; the kernel below mirrors
its state machine with fixed numeric arrays so the expensive per-bar Python
loop can run without the GIL.  Any unavailable Numba runtime falls back to the
reference implementation unchanged.
"""
from __future__ import annotations

import numpy as np

from app.backtest.swing_rules import (
    BookResult,
    TURTLE_DEFAULTS,
    _as_2d,
    replay_turtle,
    turtle_indicators,
)

try:  # pragma: no cover - environment dependent
    from numba import njit
except Exception:  # pragma: no cover
    njit = None

_HAS_NUMBA = njit is not None


if njit is not None:

    @njit(inline="always")
    def _upper_shadow_ok(open_: float, high: float, close: float, limit: float) -> bool:
        body = open_ if open_ > close else close
        if body <= 0.0:
            return True
        return (high - body) / body <= limit

    @njit(inline="always")
    def _one_price_limit(open_: float, high: float, low: float, close: float, flag: bool) -> bool:
        if not (
            np.isfinite(open_) and open_ > 0.0
            and np.isfinite(high) and high > 0.0
            and np.isfinite(low) and low > 0.0
            and np.isfinite(close) and close > 0.0
        ):
            return False
        hi = max(max(open_, high), max(low, close))
        lo = min(min(open_, high), min(low, close))
        same = hi - lo <= max(abs(close) * 1e-4, 0.01)
        return bool(flag) and same

    @njit(inline="always")
    def _can_buy(
        open_: float, high: float, low: float, close: float,
        tradable: bool, limit_up: bool, fill_price: float, same_bar_close: bool,
    ) -> bool:
        if not tradable or not np.isfinite(fill_price) or fill_price <= 0.0:
            return False
        if same_bar_close and bool(limit_up):
            return False
        if _one_price_limit(open_, high, low, close, bool(limit_up)):
            return False
        return True

    @njit(inline="always")
    def _can_sell(
        open_: float, high: float, low: float, close: float,
        tradable: bool, limit_down: bool, fill_price: float,
    ) -> bool:
        if not tradable or not np.isfinite(fill_price) or fill_price <= 0.0:
            return False
        if _one_price_limit(open_, high, low, close, bool(limit_down)):
            return False
        return True

    @njit(inline="always")
    def _position_value(close: float, avg: float, qty: int) -> float:
        if qty <= 0:
            return 0.0
        price = close if (np.isfinite(close) and close > 0.0) else avg
        if np.isfinite(price) and price > 0.0:
            return qty * price
        return 0.0

    @njit(inline="always")
    def _initial_qty(price: float, base_amount: float) -> int:
        if not np.isfinite(price) or price <= 0.0:
            return 0
        qty = int(base_amount / price) // 100 * 100
        return qty if qty >= 100 else 100

    @njit(inline="always")
    def _add_qty(shares: int, add_count: int) -> int:
        if shares <= 0:
            return 0
        ratio = 1.0 / (add_count + 2.0)
        sized = int(shares * ratio) // 100 * 100
        return sized if sized >= 100 else 100

    @njit(inline="always")
    def _sell_signal(
        low: float, down: float, atr: float, entry_price: float,
        exit_atr: float,
    ) -> bool:
        if np.isfinite(down) and low < down:
            return True
        if np.isfinite(atr) and entry_price > 0.0:
            stop = entry_price - exit_atr * atr
            if low <= stop:
                return True
        return False

    @njit(inline="always")
    def _add_ok(
        open_: float, high: float, close: float, prev_close: float,
        atr: float, ma20: float, entry_price: float, last_add_price: float,
        add_count: int, max_additions: int,
        add_atr: float, add_profit_min: float, use_ma: bool, shadow: float,
    ) -> bool:
        if max_additions >= 0 and add_count >= max_additions:
            return False
        if not (np.isfinite(atr) and entry_price > 0.0 and np.isfinite(close)):
            return False
        profit = (close - entry_price) / entry_price
        if profit < add_profit_min:
            return False
        anchor = last_add_price if last_add_price > 0.0 else entry_price
        if not np.isfinite(high) or high < anchor + add_atr * atr:
            return False
        if not np.isfinite(prev_close):
            return False
        if not (close > open_ and close > prev_close):
            return False
        if use_ma and not (np.isfinite(ma20) and close > ma20):
            return False
        return _upper_shadow_ok(open_, high, close, shadow)

    @njit(inline="always")
    def _apply_fill(
        t: int, a: int, side: int, kind: int, order_qty: int,
        add_count_after: int, signal_close: float,
        opens, highs, lows, closes, tradable_m, up_m, down_m,
        shares, avg, add_count, last_add, bought_today,
        cash: float, market_value: float, position_count: int,
        delayed: bool, max_positions: int, max_exposure: float,
        buy_cost: float, sell_cost: float, base_amount: float,
    ):
        price = opens[t, a] if delayed else closes[t, a]
        hold_open = shares[a] > 0
        if side == 1:
            qty = _initial_qty(price, base_amount) if kind == 0 else order_qty
            if not _can_buy(
                opens[t, a], highs[t, a], lows[t, a], closes[t, a],
                bool(tradable_m[t, a]), bool(up_m[t, a]),
                price, not delayed,
            ):
                return cash, market_value, position_count
            if kind == 0 and position_count >= max_positions:
                return cash, market_value, position_count
            capacity = (cash + market_value) * max_exposure - market_value
            cost = qty * price * (1.0 + buy_cost)
            if qty < 100 or cost > cash + 1e-6 or cost > capacity + 1e-6:
                return cash, market_value, position_count
            old_value = _position_value(closes[t, a], avg[a], int(shares[a]))
            old = int(shares[a])
            cash -= cost
            shares[a] = old + qty
            if old <= 0 or not np.isfinite(avg[a]):
                avg[a] = price
                if old <= 0:
                    position_count += 1
            else:
                avg[a] = (avg[a] * old + price * qty) / shares[a]
            bought_today[a] += qty
            if kind == 1:
                add_count[a] = add_count_after
                last_add[a] = signal_close
            market_value += _position_value(closes[t, a], avg[a], int(shares[a])) - old_value
        elif side == 2:
            if not hold_open:
                return cash, market_value, position_count
            if not _can_sell(
                opens[t, a], highs[t, a], lows[t, a], closes[t, a],
                bool(tradable_m[t, a]), bool(down_m[t, a]), price,
            ):
                return cash, market_value, position_count
            sellable = int(shares[a] - bought_today[a])
            qty = int(shares[a]) if int(shares[a]) < sellable else sellable
            if qty < 100:
                return cash, market_value, position_count
            old_value = _position_value(closes[t, a], avg[a], int(shares[a]))
            old = int(shares[a])
            cash += qty * price * (1.0 - sell_cost)
            shares[a] = old - qty
            if shares[a] <= 0:
                shares[a] = 0
                if old > 0:
                    position_count -= 1
                avg[a] = np.nan
                add_count[a] = 0
                last_add[a] = np.nan
                bought_today[a] = 0
            market_value += _position_value(closes[t, a], avg[a], int(shares[a])) - old_value
        return cash, market_value, position_count

    @njit(cache=True, nogil=True)
    def _turtle_signals_kernel(
        opens, highs, lows, closes, prev_closes, ups, downs, atrs, ma20s,
        tradable_m, up_m, down_m, buy_ready,
        n_exit: int, exit_atr: float, add_atr: float, add_profit_min: float,
        max_additions: int, base_amount: float, use_ma: bool, shadow: float,
        initial_cash: float, buy_cost: float, sell_cost: float,
        delayed: bool, max_positions: int, max_exposure: float,
    ):
        rows, cols = closes.shape
        entry = np.zeros((rows, cols), dtype=np.uint8)
        exit_ = np.zeros((rows, cols), dtype=np.uint8)
        shares = np.zeros(cols, dtype=np.int64)
        avg = np.full(cols, np.nan, dtype=np.float64)
        add_count = np.zeros(cols, dtype=np.int64)
        last_add = np.full(cols, np.nan, dtype=np.float64)
        bought_today = np.zeros(cols, dtype=np.int64)
        p_exists = np.zeros(cols, dtype=np.uint8)
        p_side = np.zeros(cols, dtype=np.int8)
        p_kind = np.zeros(cols, dtype=np.int8)
        p_qty = np.zeros(cols, dtype=np.int64)
        p_add_after = np.zeros(cols, dtype=np.int64)
        p_signal_close = np.full(cols, np.nan, dtype=np.float64)
        cash = initial_cash
        market_value = 0.0
        position_count = 0

        for t in range(rows):
            for a in range(cols):
                bought_today[a] = 0

            # Mark holdings to today's close once per bar (same as reference).
            mv = 0.0
            for a in range(cols):
                if shares[a] > 0:
                    price = closes[t, a]
                    if not np.isfinite(price) or price <= 0.0:
                        price = avg[a]
                    if np.isfinite(price) and price > 0.0:
                        mv += shares[a] * price
            market_value = mv

            if delayed:
                for a in range(cols):
                    if p_exists[a]:
                        side = int(p_side[a])
                        kind = int(p_kind[a])
                        qty = int(p_qty[a])
                        add_after = int(p_add_after[a])
                        s_close = p_signal_close[a]
                        p_exists[a] = 0
                        cash, market_value, position_count = _apply_fill(
                            t, a, side, kind, qty, add_after, s_close,
                            opens, highs, lows, closes, tradable_m, up_m, down_m,
                            shares, avg, add_count, last_add, bought_today,
                            cash, market_value, position_count,
                            delayed, max_positions, max_exposure,
                            buy_cost, sell_cost, base_amount,
                        )

            for a in range(cols):
                held = shares[a] > 0
                if not (held or buy_ready[t, a]):
                    continue
                if not tradable_m[t, a]:
                    continue
                bar_open = opens[t, a]
                bar_high = highs[t, a]
                bar_low = lows[t, a]
                bar_close = closes[t, a]
                if not np.isfinite(bar_close) or bar_close <= 0.0:
                    continue
                order_side = 0
                order_kind = 0
                order_qty = 0
                order_add_after = 0
                order_signal_close = 0.0
                if held:
                    if _sell_signal(
                        bar_low, downs[t, a], atrs[t, a],
                        avg[a] if np.isfinite(avg[a]) else 0.0,
                        exit_atr,
                    ):
                        exit_[t, a] = 1
                        order_side = 2
                        order_kind = 2
                    elif _add_ok(
                        bar_open, bar_high, bar_close, prev_closes[t, a],
                        atrs[t, a], ma20s[t, a], avg[a], last_add[a],
                        int(add_count[a]), max_additions,
                        add_atr, add_profit_min, use_ma, shadow,
                    ):
                        entry[t, a] = 1
                        order_side = 1
                        order_kind = 1
                        order_qty = _add_qty(int(shares[a]), int(add_count[a]))
                        order_add_after = int(add_count[a]) + 1
                        order_signal_close = bar_close
                elif buy_ready[t, a] and _upper_shadow_ok(
                    bar_open, bar_high, bar_close, shadow,
                ):
                    entry[t, a] = 1
                    order_side = 1
                    order_kind = 0

                if order_side == 0:
                    continue
                if delayed:
                    p_exists[a] = 1
                    p_side[a] = order_side
                    p_kind[a] = order_kind
                    p_qty[a] = order_qty
                    p_add_after[a] = order_add_after
                    p_signal_close[a] = order_signal_close
                else:
                    cash, market_value, position_count = _apply_fill(
                        t, a, order_side, order_kind, order_qty,
                        order_add_after, order_signal_close,
                        opens, highs, lows, closes, tradable_m, up_m, down_m,
                        shares, avg, add_count, last_add, bought_today,
                        cash, market_value, position_count,
                        delayed, max_positions, max_exposure,
                        buy_cost, sell_cost, base_amount,
                    )
        return entry, exit_


def replay_turtle_signals(
    open_: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    *,
    params: dict | None = None,
    tradable: np.ndarray | None = None,
    limit_up: np.ndarray | None = None,
    limit_down: np.ndarray | None = None,
    initial_cash: float = 1_000_000.0,
    buy_cost_pct: float = 0.0,
    sell_cost_pct: float = 0.0,
    fill: str = "open_t+1",
    max_positions: int = 10,
    max_exposure_pct: float = 1.0,
) -> BookResult:
    """Return entry/exit signals with the same semantics as ``replay_turtle``."""
    if njit is None:
        return replay_turtle(
            open_, high, low, close,
            params=params, tradable=tradable, limit_up=limit_up, limit_down=limit_down,
            initial_cash=initial_cash, buy_cost_pct=buy_cost_pct, sell_cost_pct=sell_cost_pct,
            fill=fill, max_positions=max_positions, max_exposure_pct=max_exposure_pct,
        )
    merged = {**TURTLE_DEFAULTS, **(params or {})}
    ind = turtle_indicators(open_, high, low, close, merged)
    opens = np.ascontiguousarray(ind["open"], dtype=np.float64)
    highs = np.ascontiguousarray(ind["high"], dtype=np.float64)
    lows = np.ascontiguousarray(ind["low"], dtype=np.float64)
    closes = np.ascontiguousarray(ind["close"], dtype=np.float64)
    prev_closes = np.ascontiguousarray(ind["prev_close"], dtype=np.float64)
    ups = np.ascontiguousarray(ind["up"], dtype=np.float64)
    downs = np.ascontiguousarray(ind["down"], dtype=np.float64)
    atrs = np.ascontiguousarray(ind["atr"], dtype=np.float64)
    ma20s = np.ascontiguousarray(ind["ma20"], dtype=np.float64)
    rows, cols = closes.shape
    tradable_m = (
        np.ones((rows, cols), dtype=bool) if tradable is None
        else np.ascontiguousarray(np.asarray(tradable, dtype=bool).reshape(rows, cols))
    )
    up_m = (
        np.zeros((rows, cols), dtype=bool) if limit_up is None
        else np.ascontiguousarray(np.asarray(limit_up, dtype=bool).reshape(rows, cols))
    )
    down_m = (
        np.zeros((rows, cols), dtype=bool) if limit_down is None
        else np.ascontiguousarray(np.asarray(limit_down, dtype=bool).reshape(rows, cols))
    )
    use_ma = bool(merged["use_ma_filter"])
    buy_ready = (
        tradable_m
        & np.isfinite(closes) & (closes > 0.0)
        & np.isfinite(ups) & (highs > ups)
        & np.isfinite(prev_closes)
        & (closes > opens) & (closes > prev_closes)
    )
    if use_ma:
        buy_ready &= np.isfinite(ma20s) & (closes > ma20s)
    buy_ready = np.ascontiguousarray(buy_ready, dtype=bool)
    max_adds_raw = merged.get("max_additions")
    max_additions = -1 if max_adds_raw is None or int(max_adds_raw) <= 0 else int(max_adds_raw)
    entry, exit_ = _turtle_signals_kernel(
        opens, highs, lows, closes, prev_closes, ups, downs, atrs, ma20s,
        tradable_m, up_m, down_m, buy_ready,
        int(merged["n_exit"]),
        float(merged["exit_atr"]),
        float(merged["add_atr"]),
        float(merged["add_profit_min"]),
        max_additions,
        float(merged["base_position_amount"]),
        use_ma,
        float(merged["upper_shadow_max"]),
        float(initial_cash),
        float(buy_cost_pct),
        float(sell_cost_pct),
        fill == "open_t+1",
        int(max_positions),
        float(max_exposure_pct),
    )
    return BookResult(entry=entry, exit=exit_)
