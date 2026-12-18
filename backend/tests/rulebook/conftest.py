from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from app.services.fs_utils import atomic_write_parquet


def weekdays(n: int, end: date = date(2026, 12, 18)) -> list[date]:
    days = []
    d = end
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return sorted(days)


def build_daily(symbols_spec: dict[str, dict], n: int = 320) -> pl.DataFrame:
    """构造可复现的合成日线。symbols_spec: {symbol: {start, drift, vol_amount, recent_limit_up, pullback}}"""
    days = weekdays(n)
    rows = []
    for sym, spec in symbols_spec.items():
        start = float(spec.get("start", 10.0))
        drift = float(spec.get("drift", 0.001))
        amount = float(spec.get("amount", 8e7))
        close = start
        for _i, d in enumerate(days):
            prev = close
            close = round(prev * (1 + drift), 2)
            o = round(prev * 1.001, 2)
            h = round(max(o, close) * 1.01, 2)
            low = round(min(o, close) * 0.99, 2)
            vol = 100000.0
            rows.append({"symbol": sym, "date": d, "open": o, "high": h, "low": low, "close": close,
                         "volume": vol, "amount": amount})
        # 在指定回调日（默认最后一日，pullback_offset=0）前 3 个交易日制造涨停
        if spec.get("recent_limit_up") and len(days) > 12:
            off_back = int(spec.get("pullback_offset", 0))
            end_idx = len(days) - 1 - off_back
            i = end_idx - 3
            prev_close = rows[i - 1]["close"] if i > 0 else start
            limit = round(prev_close * 1.1, 2)
            r = rows[i]
            r.update({"open": limit, "high": limit, "low": limit, "close": limit})
            c1 = round(limit * 1.01, 2)
            c2 = round(limit * 1.015, 2)
            for off, prev_c, cur_c in ((1, limit, c1), (2, c1, c2)):
                rr = rows[i + off]
                rr.update({"open": round(prev_c * 1.001, 2), "high": round(max(prev_c, cur_c) * 1.01, 2),
                           "low": round(min(prev_c, cur_c) * 0.99, 2), "close": cur_c})
            last = rows[end_idx]
            last_close = round(c2 * 0.97, 2)
            last.update({"open": round(c2 * 0.995, 2), "high": round(c2, 2), "low": round(last_close * 0.99, 2), "close": last_close})
            for idx in (i, i + 1, i + 2):
                rows[idx]["volume"] = 500000.0
                rows[idx]["amount"] = amount * 5
            last["volume"] = 600000.0
            last["amount"] = amount * 6
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date))


def write_dataset(root: Path, df: pl.DataFrame) -> None:
    daily_dir = root / "kline_daily"
    for d, part in df.group_by("date"):
        dval = d[0] if isinstance(d, tuple) else d
        path = daily_dir / f"date={dval.isoformat()}" / "part.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_parquet(part.sort("symbol"), path)
    inst = df.select("symbol").unique().sort("symbol").with_columns(
        pl.lit("").alias("name"), pl.col("symbol").str.slice(0, 6).alias("code"),
        pl.col("symbol").str.slice(-2).alias("exchange"), pl.lit("stock").alias("asset_type"),
    )
    inst_path = root / "instruments" / "instruments.parquet"
    inst_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_parquet(inst, inst_path)
    (root / "user_data").mkdir(parents=True, exist_ok=True)


@pytest.fixture
def market_dir(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    df = build_daily({
        "600000.SH": {"start": 8.0, "drift": 0.003, "recent_limit_up": True, "amount": 2e8},
        "000001.SZ": {"start": 20.0, "drift": -0.002, "amount": 1.5e8},
        "300001.SZ": {"start": 15.0, "drift": 0.0015, "amount": 1.2e8},
    }, n=320)
    write_dataset(root, df)
    return root


@pytest.fixture(autouse=True)
def _local_rulebook_auth(monkeypatch):
    """规则库 API 测试以未设密码的本机回环管理会话运行。"""
    from app.services import auth

    monkeypatch.setattr(auth, "is_configured", lambda: False)
