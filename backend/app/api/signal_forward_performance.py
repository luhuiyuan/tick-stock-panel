"""Launch and read bounded forward-signal research.

启动走 POST /start（后台任务），浏览走只读 GET； browsing never runs the experiment.
"""

from bisect import bisect_left
from datetime import date
from typing import Any, Literal

import polars as pl
from fastapi import APIRouter, HTTPException, Query, Request

from app.services.signal_forward_jobs import ForwardConfig, ForwardPerformanceJobs, _identity
from app.tickflow.repository import KlineRepository

router = APIRouter(prefix="/api/signal-forward-performance", tags=["signal-forward-performance"])

# 进程内单例：recover 只在首次创建时执行，避免每次 API 请求都把在途任务补录为中断。
_services: dict[tuple[str, bool], ForwardPerformanceJobs] = {}


def _service(request: Request, *, read_only: bool = True) -> ForwardPerformanceJobs:
    data_dir = request.app.state.repo.store.data_dir
    key = (str(data_dir), read_only)
    service = _services.get(key)
    if service is None:
        service = ForwardPerformanceJobs(data_dir, read_only=read_only)
        _services[key] = service
    return service


def _all_market_symbols(root) -> tuple[str, ...]:
    path = root / "instruments" / "instruments.parquet"
    if not path.is_file():
        raise ValueError("股票池不可用：缺少 instruments.parquet")
    frame = pl.read_parquet(path, columns=["symbol"]).filter(
        pl.col("symbol").str.contains(r"^\d{6}\.(SH|SZ|BJ)$")
    )
    return tuple(sorted(frame["symbol"].unique().to_list()))


@router.post("/start", status_code=202)
def start(request: Request, payload: dict[str, Any]):
    """启动一次触发后表现研究（后台运行，用 /status/{job} 轮询）。

    symbols 传空数组代表全市场（后端展开 instruments 全部 A 股）。
    """
    symbols = tuple(payload.get("symbols") or ())
    if not symbols:
        symbols = _all_market_symbols(request.app.state.repo.store.data_dir)
    try:
        config = ForwardConfig(
            symbols=symbols,
            signal_ids=tuple(payload["signal_ids"]),
            date_from=date.fromisoformat(payload["date_from"]),
            date_to=date.fromisoformat(payload["date_to"]),
            split_date=date.fromisoformat(payload["split_date"]),
        )
        return _service(request, read_only=False).start(config)
    except (ValueError, RuntimeError, KeyError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/status/{job}")
def status(request: Request, job: str):
    try:
        record = _service(request, read_only=False).status(job)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if record is None:
        raise HTTPException(404, "未找到研究任务")
    return record


@router.get("/default-config")
def default_config(request: Request):
    """给出开箱即用的默认配置：最近区间 + 全市场 + 三个布林回避信号。"""
    import re

    from app.services.signal_forward_jobs import _load_calendar_days

    root = request.app.state.repo.store.data_dir
    days = [d for d in _load_calendar_days(root) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)]
    days.sort()
    # 研究区间 120 日，验证期起点在区间 2/3 处，date_to 留 T+10 上下文由 jobs 处理。
    if len(days) >= 130:
        window = days[-130:-10]
        date_from, split_date, date_to = window[0], window[80], window[-1]
    elif len(days) >= 30:
        window = days[-30:]
        date_from, split_date, date_to = window[0], window[20], window[-1]
    else:
        raise HTTPException(422, "交易日历不足，无法给出默认配置")
    return {
        "symbols": [],  # 空 = 全市场，由前端/start 展开
        "signal_ids": ["boll_squeeze_warning", "boll_mid_breakdown", "ma20_bias_over_10"],
        "date_from": date_from, "split_date": split_date, "date_to": date_to,
        "all_symbols": True,
    }


@router.get("/symbols")
def symbols(request: Request):
    """给出可用于研究的股票池（全市场 A 股代码+名称），供页面选择/校验。"""
    import polars as pl

    data_dir = request.app.state.repo.store.data_dir
    path = data_dir / "instruments" / "instruments.parquet"
    items: list[dict] = []
    if path.is_file():
        cols = set(pl.scan_parquet(path).collect_schema().names())
        select = [c for c in ("symbol", "name") if c in cols]
        frame = pl.read_parquet(path, columns=select).unique(subset=["symbol"], keep="last")
        frame = frame.filter(pl.col("symbol").str.contains(r"^\d{6}\.(SH|SZ|BJ)$"))
        if "name" not in frame.columns:
            frame = frame.with_columns(pl.lit("").alias("name"))
        items = [
            {"symbol": r["symbol"], "name": r["name"] or ""}
            for r in frame.sort("symbol").to_dicts()
        ]
    return {"symbols": items}


def _rows(frame: pl.DataFrame) -> list[dict]:
    floats = [name for name, dtype in frame.schema.items() if dtype.is_float()]
    return frame.with_columns(
        pl.when(pl.col(name).is_finite()).then(pl.col(name)).alias(name) for name in floats
    ).to_dicts()


def _dedupe(frame: pl.DataFrame, keys: list[str]) -> pl.DataFrame:
    """按 key 去重，保留首次出现。调用方按 started_at 倒序拼接（新 run 在前），
    因此 keep='first' 让较新 run 的信号覆盖较旧 run 的同名信号。"""
    if frame.is_empty() or not keys:
        return frame
    present = [k for k in keys if k in frame.columns]
    if not present:
        return frame
    return frame.unique(subset=present, keep="first", maintain_order=True)


@router.get("/latest")
def latest(request: Request):
    """Aggregate every succeeded run into one view.

    大批量信号按内存上限分批执行，每批是一个独立 run；这里把它们的
    summary/monthly/contrast 按 signal_id 维度合并（新 run 覆盖旧 run），
    让前端一次看到所有已回测信号。config/calendar 取最新 run。
    """
    service = _service(request)
    succeeded = [r for r in service.list_recent(50) if r["status"] == "succeeded"]
    if not succeeded:
        return None

    frames: dict[str, list[pl.DataFrame]] = {"summary": [], "monthly": [], "contrast": []}
    metas: list[dict] = []
    for job in succeeded:
        try:
            meta = service.result(job["id"])
            if meta is None:
                continue
            for name in frames:
                table = service.read_table(job["id"], name)
                if table is not None and not table.is_empty():
                    frames[name].append(table)
            metas.append(meta)
        except (OSError, ValueError, pl.exceptions.PolarsError):
            # 单个 run 的产出损坏时跳过它，不让整批结果不可用。
            continue
    if not metas:
        raise HTTPException(409, "无法读取已保存研究结果")

    newest = metas[0]  # list_recent 按 started_at 倒序，第一个是最新 run
    snap = newest["snapshot"]
    cfg = snap["config"]

    def combine(name: str, keys: list[str]) -> list[dict]:
        parts = frames[name]
        if not parts:
            return []
        merged = pl.concat(parts, how="diagonal_relaxed")
        return _rows(_dedupe(merged, keys))

    summary = combine("summary", ["signal_id", "split", "horizon"])
    monthly = combine("monthly", ["signal_id", "split", "horizon", "month"])
    contrast = combine("contrast", ["signal_id", "split", "horizon"])
    if not summary and not monthly:
        raise HTTPException(409, "无法读取已保存研究结果")

    stale = bool(any(m.get("stale") for m in metas))
    return {
        "run_id": succeeded[0]["id"],
        "rule": snap["rule"],
        "config": cfg,
        "stale": stale,
        "missing_dates": [
            day
            for day in snap["calendar"]
            if cfg["date_from"] <= day <= cfg["date_to"]
            and any(
                snap["files"].get(f"{table}/date={day}/part.parquet") is None
                for table in ("kline_daily", "kline_daily_enriched")
            )
        ],
        "summary": summary,
        "monthly": monthly,
        "contrast": contrast,
    }


@router.get("/latest/stocks")
def latest_stocks(
    request: Request,
    signal_id: str = Query(pattern=r"^[a-z0-9_]{1,40}$"),
    horizon: int = Query(10),
    split: str = Query("discovery", pattern=r"^(discovery|validation)$"),
    sort: str = Query("mean_return", pattern=r"^(mean_return|hit_count|win_rate|recent)$"),
    order: str = Query("desc", pattern=r"^(desc|asc)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(12, ge=1, le=48),
):
    """按股票聚合某信号在全部已完成研究里的表现，供页面分页展示个股卡片。

    只读已落盘的 events 明细，不触发任何计算。同一股票在多个 run 里出现时
    按 (symbol, signal_date) 去重，新 run 优先。
    """
    if horizon not in (1, 5, 10):
        raise HTTPException(422, "horizon 只能是 1、5 或 10")
    service = _service(request)
    root = service.root
    try:
        succeeded = [r for r in service.list_recent(50) if r["status"] == "succeeded"]
        parts: list[pl.DataFrame] = []
        for job in succeeded:
            table = service.read_table(job["id"], "events")
            if table is None or table.is_empty():
                continue
            parts.append(
                table.filter(
                    (pl.col("signal_id") == signal_id) & (pl.col("split") == split)
                ).select("symbol", "signal_date", f"return_{horizon}d")
            )
        if not parts:
            return {"total": 0, "page": page, "page_size": page_size, "rows": []}
        merged = _dedupe(pl.concat(parts, how="diagonal"), ["symbol", "signal_date"])
        ret = pl.col(f"return_{horizon}d")
        by_symbol = (
            merged.group_by("symbol")
            .agg(
                pl.len().alias("trigger_count"),
                ret.count().alias("hit_count"),
                ret.mean().alias("mean_return"),
                ret.max().alias("best_return"),
                ret.min().alias("worst_return"),
                (ret > 0).mean().alias("win_rate"),
                pl.col("signal_date").max().alias("last_signal_date"),
                pl.col("signal_date").min().alias("first_signal_date"),
            )
            .filter(pl.col("hit_count") > 0)
        )
        # 股票中文名
        inst = root / "instruments" / "instruments.parquet"
        if inst.is_file():
            cols = set(pl.scan_parquet(inst).collect_schema().names())
            if "name" in cols:
                names = pl.read_parquet(inst, columns=["symbol", "name"]).unique(
                    subset=["symbol"], keep="last"
                )
                by_symbol = by_symbol.join(names, on="symbol", how="left").fill_null("")

        sort_col = {
            "mean_return": "mean_return",
            "hit_count": "hit_count",
            "win_rate": "win_rate",
            "recent": "last_signal_date",
        }[sort]
        by_symbol = by_symbol.sort(
            sort_col, descending=(order == "desc"), nulls_last=True
        )
        total = by_symbol.height
        offset = (page - 1) * page_size
        rows = _rows(by_symbol.slice(offset, page_size))
        for row in rows:
            for key in ("last_signal_date", "first_signal_date"):
                if isinstance(row.get(key), date):
                    row[key] = row[key].isoformat()
        return {"total": total, "page": page, "page_size": page_size, "rows": rows}
    except (OSError, ValueError, pl.exceptions.PolarsError) as exc:
        raise HTTPException(409, "无法读取个股表现，请刷新研究结果") from exc


def _case_bars(service, snapshot, rows):
    days = snapshot["calendar"]
    windows = []
    for row in rows:
        center = bisect_left(days, row["signal_date"].isoformat())
        windows.append(set(days[max(0, center - 15) : center + 12]))
    wanted = set().union(*windows)
    inputs = {}
    for day in sorted(wanted):
        rel = f"kline_daily_enriched/date={day}/part.parquet"
        expected = snapshot["files"].get(rel)
        path = service.root / rel
        if expected is not None and _identity(path) == expected:
            inputs[path] = expected
    bars = KlineRepository.read_stock_research_bars(
        list(inputs), tuple(sorted({r["symbol"] for r in rows})), ("open", "high", "low", "close")
    )
    unchanged = {p.parent.name[5:] for p, identity in inputs.items() if _identity(p) == identity}
    by_symbol = {}
    for bar in _rows(bars.sort("symbol", "date")):
        day = bar["date"].isoformat()
        if day in unchanged and all(
            bar[key] is not None for key in ("open", "high", "low", "close")
        ):
            by_symbol.setdefault(bar.pop("symbol"), []).append((day, bar))
    for row, window in zip(rows, windows, strict=True):
        row["bars"] = [bar for day, bar in by_symbol.get(row["symbol"], []) if day in window]


@router.get("/{run_id}/events")
def events(
    request: Request,
    run_id: str,
    signal_id: str = Query(pattern=r"^[a-z0-9_]{1,40}$"),
    split: Literal["discovery", "validation"] = "validation",
    symbol: str = Query("", max_length=16),
    offset: int = Query(0, ge=0),
    limit: int = Query(24, ge=1, le=24),
):
    service = _service(request)
    try:
        meta = service.result(run_id, check_current=False)
        frame = service.read_table(run_id, "events") if meta else None
        if frame is None:
            raise HTTPException(404, "未找到已完成的研究结果")
        frame = frame.filter(
            (pl.col("signal_id") == signal_id)
            & (pl.col("split") == split)
            & pl.col("symbol").str.contains(symbol.strip().upper(), literal=True)
        )
        rows = _rows(
            frame.sort(["signal_date", "symbol"], descending=[True, False]).slice(offset, limit)
        )
        if rows:
            _case_bars(service, meta["snapshot"], rows)
        return {"total": frame.height, "rows": rows}
    except (OSError, ValueError, pl.exceptions.PolarsError) as exc:
        raise HTTPException(409, "无法读取触发案例，请刷新研究结果") from exc
