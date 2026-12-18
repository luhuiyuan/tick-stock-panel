"""QAtdx 历史行情后台回补（由用户在规则库页面显式触发，不在服务启动时自动运行）。"""
from __future__ import annotations

import contextlib
import json
import logging
import threading
from datetime import date, datetime, time, timedelta
from pathlib import Path

import polars as pl

from app.services.fs_utils import atomic_write_parquet

logger = logging.getLogger(__name__)

_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()


def _job_path(data_dir: Path) -> Path:
    return Path(data_dir) / "user_data" / "rulebook" / "data_prep_job.json"


def _load_job_file(data_dir: Path) -> dict | None:
    p = _job_path(data_dir)
    try:
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:  # noqa: BLE001
        pass
    return None


def _save_job_file(data_dir: Path, job: dict) -> None:
    try:
        p = _job_path(data_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        logger.debug("保存规则库回补任务状态失败", exc_info=True)


def job_status(data_dir: Path) -> dict:
    key = str(Path(data_dir).resolve())
    with _LOCK:
        cur = _JOBS.get(key)
        if cur is not None:
            return dict(cur)
        persisted = _load_job_file(Path(data_dir))
        if persisted:
            # 进程重启后遗留的 running 状态视为中断，下一次启动可断点续拉
            if persisted.get("status") == "running":
                persisted["status"] = "interrupted"
                persisted["message"] = "上次回补进程已中断，可重新点击断点续拉（已覆盖标的会跳过）"
            _JOBS[key] = persisted
            return dict(persisted)
        return {"status": "idle"}


def start_prepare(data_dir: Path, repo, capset, years: int = 5) -> dict:
    key = str(Path(data_dir).resolve())
    with _LOCK:
        cur = _JOBS.get(key)
        if cur and cur.get("status") == "running":
            return dict(cur)
        prev = _load_job_file(Path(data_dir)) or {}
        _JOBS[key] = {"status": "running", "stage": "初始化", "message": "准备回补 QAtdx 历史行情（支持断点续拉）",
                      "started_at": datetime.now().isoformat(timespec="seconds"), "years": years,
                      "written_rows": 0, "symbols": 0, "pending_symbols": 0,
                      "attempt": int(prev.get("attempt") or 0) + 1}
        _save_job_file(Path(data_dir), _JOBS[key])
    t = threading.Thread(target=_run, args=(key, Path(data_dir), repo, capset, years), daemon=True,
                         name="rulebook-data-prep")
    t.start()
    return job_status(Path(data_dir))


def _set(data_dir_key: str, **updates) -> None:
    with _LOCK:
        job = _JOBS.setdefault(data_dir_key, {"status": "running"})
        job.update(updates)
        _save_job_file(Path(data_dir_key), job)


def _covered_symbols(data_dir: Path, symbols: list[str], start: date, end: date) -> set[str]:
    """已覆盖 [start, end] 大部分区间的标的：起点不晚于 start+20 自然日且终点不早于 end-10 自然日。"""
    root = data_dir / "kline_daily"
    if not root.is_dir():
        return set()
    try:
        import polars as pl

        files = [str(p) for p in root.glob("date=*/part.parquet")]
        if not files:
            return set()
        df = (
            pl.scan_parquet(files)
            .filter(pl.col("symbol").is_in(symbols))
            .group_by("symbol")
            .agg(pl.col("date").min().alias("min_d"), pl.col("date").max().alias("max_d"))
            .collect()
        )
    except Exception:  # noqa: BLE001
        return set()
    start_ok = start + timedelta(days=20)
    end_ok = end - timedelta(days=10)
    return {
        str(r["symbol"]) for r in df.iter_rows(named=True)
        if r["min_d"] is not None and r["max_d"] is not None
        and r["min_d"] <= start_ok and r["max_d"] >= end_ok
    }


def _run(data_dir_key: str, data_dir: Path, repo, capset, years: int) -> None:
    try:
        from app.services import kline_sync, preferences, qatdx_sync
        from app.services.fs_utils import atomic_write_text

        _set(data_dir_key, stage="切换数据源路由", message="将日线/复权因子/行业路由到 QAtdx")
        pref_keys = ("daily_data_provider", "adj_factor_provider", "industry_data_provider")
        pref_before = preferences.load()
        pref_missing = [k for k in pref_keys if k not in pref_before]
        preferences.save({k: "qatdx" for k in pref_keys})
        try:
          from app.data_providers import custom as custom_sources

          if not custom_sources.provider_has_dataset("qatdx", "daily"):
              raise RuntimeError("QAtdx 数据源未就绪（缺少 daily 能力），请在设置→数据源中检查 QAtdx 插件配置")
          provider = custom_sources.get_provider("qatdx")
          _set(data_dir_key, stage="同步标的清单", message="读取 QAtdx 股票列表")
          items = provider.get_instruments("stock") or []
          if not items:
              raise RuntimeError("QAtdx 未返回股票清单")
          rows = []
          for it in items:
              if isinstance(it, dict):
                  rows.append({
                      "symbol": str(it.get("symbol") or ""),
                      "name": str(it.get("name") or ""),
                      "code": str(it.get("code") or ""),
                      "exchange": str(it.get("exchange") or ""),
                      "asset_type": "stock",
                      "source": "qatdx",
                  })
          inst = pl.DataFrame(rows).filter(pl.col("symbol").str.contains(r"^\d{6}\.(SH|SZ)$"))
          inst_path = data_dir / "instruments" / "instruments.parquet"
          atomic_write_parquet(inst, inst_path)
          symbols = sorted(inst["symbol"].unique().to_list())
          end = date.today()
          start = end - timedelta(days=int(years * 365.25))
          covered = _covered_symbols(data_dir, symbols, start, end)
          todo = [s for s in symbols if s not in covered]
          _set(data_dir_key, symbols=len(symbols), covered_symbols=len(covered), pending_symbols=len(todo),
               message=f"标的 {len(symbols)} 只，已覆盖跳过 {len(covered)} 只，待拉取 {len(todo)} 只（支持断点续拉）")
          _set(data_dir_key, stage="回补日线", message=f"QAtdx 拉取 {start}~{end} 日线，待拉取 {len(todo)} 只（约 1 小时）")
          zero: list[str] = []
          failed: list[str] = []
          written = kline_sync.sync_and_persist_daily_batch(
              todo, repo, capset,
              start_date=datetime.combine(start, time.min),
              end_date=datetime.combine(end, time.max),
              zero_row_out=zero, failed_out=failed,
          ) if todo else 0
          _set(data_dir_key, written_rows=written, stage="回补复权因子", message="QAtdx 拉取除权事件并合并")
          adj_added, _adj_affected = kline_sync.sync_adj_factor(
              symbols, repo, capset,
              start_time=datetime.combine(start, time.min),
              end_time=datetime.combine(end, time.max),
          )
          _set(data_dir_key, stage="同步行业快照", message="保存当前通达信行业快照（无历史归档）")
          try:
              qatdx_sync.sync_reference_if_selected(data_dir, trade_day=end)
          except Exception as e:  # noqa: BLE001
              logger.warning("rulebook data prep 行业快照失败: %s", e)
          with contextlib.suppress(Exception):
              repo.refresh_cache()
          _set(data_dir_key, status="done", stage="完成",
               message=f"完成：日线写入 {written} 行，复权因子新增 {adj_added} 条，失败 {len(failed)} 只，空数据 {len(zero)} 只，跳过已覆盖 {len(covered)} 只",
               finished_at=datetime.now().isoformat(timespec="seconds"),
               adj_added=adj_added, failed=len(failed), zero=len(zero))
        finally:
            # 回补任务只临时使用 QAtdx 路由；完成或失败都恢复原设置，避免影响回测/选股/模拟盘。
            present = {k: pref_before[k] for k in pref_keys if k in pref_before}
            if present:
                preferences.save(present)
            if pref_missing:
                try:
                    with preferences._SAVE_LOCK:
                        pref_path = preferences._path()
                        data = json.loads(pref_path.read_text(encoding="utf-8")) if pref_path.is_file() else {}
                        for k in pref_missing:
                            data.pop(k, None)
                        atomic_write_text(pref_path, json.dumps(data, indent=2, ensure_ascii=False))
                        preferences._invalidate_cache()
                except Exception as restore_err:  # noqa: BLE001
                    logger.warning("rulebook data prep 恢复数据源偏好失败: %s", restore_err)
    except Exception as e:
        logger.exception("rulebook data prep failed")
        _set(data_dir_key, status="failed", stage="失败", message=str(e),
             finished_at=datetime.now().isoformat(timespec="seconds"))
