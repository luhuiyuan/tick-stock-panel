"""回测输入指纹及有限次时间因果检查。只在正式回测 worker 中启用。

检查固定本次输入、参数和预热起点，比较截断/扰动未来后的历史输出；
它不能证明上游供应商数据本身满足 point-in-time，也不替代样本外验证。
"""
from __future__ import annotations

import gc
import hashlib
import importlib.util
import io
import json
import logging
import multiprocessing as mp
import os
import re
import shutil
import sys
import tempfile
import time
import types
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from multiprocessing import shared_memory
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any

import numpy as np
import polars as pl

from app.backtest.matrix import (
    MarketDataMatrix,
    SignalMatrix,
    compute_strategy_signals,
    slice_market_data_matrix,
)
from app.backtest.native_minute import partition_engine
from app.backtest.shared_research import HAS_SHARED_RESEARCH

_SAMPLES = 3
_MATRIX_SAMPLES = 2
_AUDIT_CACHE_SCHEMA = 2
_AUDIT_CACHE_MAX_FILES = 256
_EXAMPLES = 5
_RUN_ID = re.compile(r"[0-9a-f]{10,32}\Z")
_MAX_MANIFEST_BYTES = 4 * 1024 * 1024
logger = logging.getLogger(__name__)


def json_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, allow_nan=False).encode()
    ).hexdigest()


def _array_digest(array: np.ndarray) -> str:
    digest = hashlib.sha256()
    digest.update(str(array.dtype).encode())
    digest.update(str(array.shape).encode())
    # memmap 和非连续视图分块处理，避免为整个回测矩阵再复制一份。
    for start in range(0, len(array), 256):
        block = np.ascontiguousarray(array[start:start + 256])
        digest.update(memoryview(block).cast("B"))
    return digest.hexdigest()


def fingerprint_matrix(market: MarketDataMatrix) -> dict:
    fields = {
        name: _array_digest(getattr(market, name))
        for name in (
            "timestamps", "session_ids", "open", "high", "low", "close", "volume",
            "tradable", "limit_up_locked", "limit_down_locked",
        )
    }
    fields.update({f"field:{key}": _array_digest(value) for key, value in sorted(market.fields.items())})
    identity = {"timestamps": market.timestamp_labels, "symbols": market.symbols, "names": market.names}
    return {
        "sha256": json_digest({"identity": identity, "fields": fields}),
        "fields": fields,
        "rows": market.shape[0] * market.shape[1],
        "symbols": len(market.symbols),
        "start": market.timestamp_labels[0] if market.timestamp_labels else None,
        "end": market.timestamp_labels[-1] if market.timestamp_labels else None,
    }


def _frame_summary(frame: pl.DataFrame) -> dict:
    time_col = next((col for col in ("datetime", "date") if col in frame.columns), None)
    return {
        "sha256": "skipped",
        "fields": {},
        "rows": frame.height,
        "symbols": frame["symbol"].n_unique() if "symbol" in frame.columns else None,
        "start": str(frame[time_col].min()) if time_col and frame.height else None,
        "end": str(frame[time_col].max()) if time_col and frame.height else None,
    }


def _matrix_summary(market: MarketDataMatrix) -> dict:
    return {
        "sha256": "skipped",
        "fields": {},
        "rows": market.shape[0] * market.shape[1],
        "symbols": len(market.symbols),
        "start": market.timestamp_labels[0] if market.timestamp_labels else None,
        "end": market.timestamp_labels[-1] if market.timestamp_labels else None,
    }


def fingerprint_frame(frame: pl.DataFrame) -> dict:
    keys = [name for name in ("symbol", "date", "datetime") if name in frame.columns]
    # 公告/股本表同一标的有多行；补齐排序键，避免物理行序变化被误判为内容变化。
    symbol_count = None
    # A unique (symbol, datetime) key already determines the complete sort.
    # Canonicalize the UTF-8 buffers before slicing, as the old sort did.
    if (
        keys == ["symbol", "datetime"] and partition_engine is not None
        and set(frame.columns) == {"symbol", "datetime", "open", "high", "low", "close", "volume", "amount"}
        and not any(frame.null_count().row(0))
        and (symbol_count := partition_engine.ordered_symbol_count(frame)) is not None
    ):
        frame = frame.with_columns(frame["symbol"].rechunk())
    else:
        frame = frame.sort(keys + sorted(set(frame.columns) - set(keys)))
    fields = {}
    for name in sorted(frame.columns):
        digest = hashlib.sha256(str(frame.schema[name]).encode())
        for block in frame.select(name).iter_slices(65536):
            buffer = io.BytesIO()
            block.rechunk().write_ipc(buffer)
            digest.update(buffer.getbuffer())
        fields[name] = digest.hexdigest()
    time_col = next((col for col in ("datetime", "date") if col in frame.columns), None)
    return {
        "sha256": json_digest({"rows": frame.height, "fields": fields}),
        "fields": fields,
        "rows": frame.height,
        "symbols": symbol_count if symbol_count is not None else (frame["symbol"].n_unique() if "symbol" in frame.columns else None),
        "start": str(frame[time_col].min()) if time_col and frame.height else None,
        "end": str(frame[time_col].max()) if time_col and frame.height else None,
    }


if HAS_SHARED_RESEARCH:
    from tivelo_backtest.research.causality import (
        _check,
        _compare_frames,
        _different,
        _perturb_frame,
        _perturb_matrix,
        _report,
        _scalar,
    )
else:
    def _scalar(value):
        if isinstance(value, np.generic):
            value = value.item()
        if isinstance(value, float) and not np.isfinite(value):
            return None
        return value


    def _different(left: np.ndarray, right: np.ndarray) -> np.ndarray:
        if left.shape != right.shape:
            raise ValueError("重算输出形状与基线不一致")
        if left.dtype.kind in "iufb" and right.dtype.kind in "iufb":
            return ~np.isclose(left, right, rtol=1e-6, atol=1e-7, equal_nan=True)
        return ~((left == right) | (np.equal(left, None) & np.equal(right, None)))


    def _report(checks: list[dict]) -> dict:
        differences = sum(c.get("differences", 0) for c in checks)
        status = (
            "error" if any(c["kind"] == "repeat" and c["status"] == "error" for c in checks)
            else "failed" if differences else "error" if any(c["status"] == "error" for c in checks)
            else "passed" if any(c.get("compared_values", 0) > 0 for c in checks) else "insufficient"
        )
        return {"status": status, "checks": checks, "differences": differences}


    def _check(kind: str, cutoff, compare: Callable[[], dict]) -> dict:
        try:
            return {"kind": kind, "cutoff": str(cutoff), "status": "completed", **compare()}
        except Exception as exc:  # noqa: BLE001 — 单次审计失败记入报告，不中断其他抽样
            return {
                "kind": kind, "cutoff": str(cutoff), "status": "error",
                "error": f"重算未完成（{type(exc).__name__}）",
                "differences": 0, "compared_values": 0, "examples": [],
            }


    def _perturb_matrix(market: MarketDataMatrix, cutoff: int) -> MarketDataMatrix:
        def change(array):
            if array.ndim != 2 or array.dtype.kind not in "fiu":
                return array
            values = array.copy()
            future_rows = len(values) - cutoff - 1
            future = values[cutoff + 1:]
            if array.dtype.kind == "f":
                # 浮点矩阵原地按原精度缩放，避免临时升级成 float64 再转回造成双倍峰值内存。
                scale_dtype = array.dtype.type
                scale = scale_dtype(1.5) + np.arange(future_rows, dtype=array.dtype)[:, None] * scale_dtype(0.03)
                zero_mask = future == 0
                future *= scale
                future[zero_mask] = scale_dtype(1.0)
            else:
                scale = 1.5 + np.arange(future_rows)[:, None] * 0.03
                values[cutoff + 1:] = (future * scale + (future == 0)).astype(array.dtype)
            values.flags.writeable = False
            return values

        return replace(
            market,
            **{name: change(getattr(market, name)) for name in ("open", "high", "low", "close", "volume")},
            fields={name: change(value) for name, value in market.fields.items()},
            _valid_bars=None,
        )


    def _perturb_frame(frame: pl.DataFrame, time_col: str, cutoff) -> pl.DataFrame:
        future, scale = frame.select(
            (pl.col(time_col) > cutoff).alias("future"),
            (1.5 + pl.col(time_col).rank("dense") * 0.03).alias("scale"),
        ).get_columns()
        return frame.with_columns([
            pl.when(future).then(pl.col(name) * scale + (pl.col(name) == 0))
            .otherwise(pl.col(name)).cast(dtype).alias(name)
            for name, dtype in frame.schema.items()
            if dtype.is_numeric() and name != time_col
        ])


    def _compare_frames(baseline, actual, time_col, start, cutoff):
        keys = ["symbol", time_col]
        bounds = (pl.col(time_col) >= start) & (pl.col(time_col) <= cutoff)
        left, right = baseline.filter(bounds), actual.filter(bounds)
        left_keys, right_keys = left.select(keys), right.select(keys)
        aligned = left_keys.schema == right_keys.schema and left_keys.equals(right_keys)
        if left_keys.is_duplicated().any() or (not aligned and right_keys.is_duplicated().any()):
            raise ValueError("检查输出包含重复时间和标的")
        names = [name for name, dtype in left.schema.items() if name not in keys and (dtype.is_numeric() or dtype == pl.Boolean)]
        if any(name not in right.columns for name in names):
            raise ValueError("重算输出缺少字段")
        if aligned and all(not left_keys[name].has_nulls() for name in keys) and all(
            left[name].equals(right[name], check_dtypes=True) for name in names
        ):
            return {"differences": 0, "compared_values": left.height * (len(names) + 1), "examples": []}
        # full join 能发现消失或新增的历史信号，而不只检查两边都存在的行。
        joined = (
            left.select(*keys, *names).with_columns(pl.lit(True).alias("_present"))
            .join(
                right.select(*keys, *names).with_columns(pl.lit(True).alias("_present")),
                on=keys, how="full", coalesce=True, suffix="__audit",
            ).sort(keys)
        )
        count, examples = 0, []
        for name in ["_present", *names]:
            expected, observed = joined[name].to_numpy(), joined[f"{name}__audit"].to_numpy()
            diff = _different(expected, observed)
            count += int(diff.sum())
            for row in np.flatnonzero(diff)[:max(0, _EXAMPLES - len(examples))]:
                examples.append({
                    "date": str(joined[time_col][int(row)]), "symbol": joined["symbol"][int(row)],
                    "field": "signal_presence" if name == "_present" else name,
                    "baseline": _scalar(expected[row]), "recomputed": _scalar(observed[row]),
                    "cutoff": str(cutoff),
                })
        return {"differences": count, "compared_values": joined.height * (len(names) + 1), "examples": examples}




def _cutoffs(values: list) -> list:
    if not values:
        return []
    indices = np.linspace(0, len(values) - 1, min(_SAMPLES, len(values)), dtype=int)
    return [values[int(i)] for i in indices]


def _matrix_cutoffs(values: list) -> list:
    """Matrix audits use two cheap checkpoints: mid-range and near-end."""
    if not values:
        return []
    if len(values) <= _MATRIX_SAMPLES:
        return list(values)
    indices = np.linspace(0, len(values) - 1, _MATRIX_SAMPLES + 1, dtype=int)[1:]
    return [values[int(i)] for i in indices]


_SPAWN_AUDIT_OVERHEAD_SECONDS = 5.0
_PARALLEL_AUDIT_MIN_CELLS = 200_000
_PARALLEL_AUDIT_CACHE: dict[str, Any] = {}
_FORK_AUDIT_CONTEXT: dict[str, Any] | None = None


def _matrix_parallel_arrays(market: MarketDataMatrix, baseline) -> tuple[list[tuple[str, np.ndarray]], list[dict]]:
    items: list[tuple[str, np.ndarray]] = []

    def add(key: str, array: np.ndarray) -> None:
        value = np.asarray(array)
        if not value.flags.c_contiguous:
            value = np.ascontiguousarray(value)
        items.append((key, value))

    for key in (
        "timestamps", "session_ids", "open", "high", "low", "close", "volume",
        "tradable", "limit_up_locked", "limit_down_locked",
    ):
        add(key, getattr(market, key))
    for name, value in market.fields.items():
        add(f"field:{name}", value)
    for key in ("entry", "exit", "score", "entry_signal_code", "exit_signal_code"):
        add(f"signal:{key}", getattr(baseline, key))

    descriptors: list[dict] = []
    offset = 0
    for key, value in items:
        offset = (offset + 63) // 64 * 64
        descriptors.append({
            "key": key,
            "shape": list(value.shape),
            "dtype": str(value.dtype),
            "offset": offset,
            "nbytes": int(value.nbytes),
        })
        offset += int(value.nbytes)
    return items, descriptors


def _build_parallel_market_spec(
    market: MarketDataMatrix, baseline, parallel: dict,
) -> tuple[Any, dict, int]:
    items, descriptors = _matrix_parallel_arrays(market, baseline)
    total_bytes = max(
        (item["offset"] + item["nbytes"] for item in descriptors),
        default=1,
    )
    shm = shared_memory.SharedMemory(create=True, size=max(total_bytes, 1))
    try:
        for (_, value), desc in zip(items, descriptors, strict=True):
            flat = np.frombuffer(
                shm.buf, dtype=np.uint8, count=desc["nbytes"], offset=desc["offset"],
            )
            flat[:] = value.reshape(-1).view(np.uint8)
    except BaseException:
        shm.close()
        try:
            shm.unlink()
        except OSError:
            pass
        raise
    spec = {
        "shm": shm.name,
        "shape": list(market.shape),
        "arrays": descriptors,
        "timestamps_labels": list(market.timestamp_labels),
        "symbols": list(market.symbols),
        "names": list(market.names),
        "fields": list(market.fields.keys()),
        "vector_fields": list(market.vector_fields),
        "strategy_path": parallel.get("strategy_path"),
        "params": parallel.get("params") or {},
        "start": parallel.get("start") or "",
    }
    return shm, spec, len(descriptors)


def _load_parallel_strategy(path_value: str | None):
    if not path_value:
        raise ValueError("matrix audit parallel strategy path is missing")
    path = Path(path_value)
    stat = path.stat()
    cache_key = (str(path), stat.st_mtime_ns, stat.st_size)
    cached = _PARALLEL_AUDIT_CACHE.get("strategy", {}).get(cache_key)
    if cached is not None:
        return cached
    digest = hashlib.sha1(f"{path}:{stat.st_mtime_ns}:{stat.st_size}".encode()).hexdigest()[:16]
    name = f"_matrix_audit_strategy_{digest}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ValueError(f"cannot load parallel strategy: {path}")
    module = importlib.util.module_from_spec(spec)
    parent = str(path.parent)
    sys.path.insert(0, parent)
    try:
        sys.modules[name] = module
        spec.loader.exec_module(module)
    finally:
        try:
            sys.path.remove(parent)
        except ValueError:
            pass
    strategy = getattr(module, "MATRIX_STRATEGY", None)
    if strategy is None:
        raise ValueError(f"parallel strategy missing MATRIX_STRATEGY: {path}")
    strategies = _PARALLEL_AUDIT_CACHE.setdefault("strategy", {})
    if len(strategies) >= 4:
        strategies.clear()
    strategies[cache_key] = strategy
    return strategy


def _attach_parallel_context(spec: dict):
    key = spec.get("shm")
    if _PARALLEL_AUDIT_CACHE.get("shm_name") == key:
        return (
            _PARALLEL_AUDIT_CACHE["shm"],
            _PARALLEL_AUDIT_CACHE["market"],
            _PARALLEL_AUDIT_CACHE["baseline"],
        )
    previous = _PARALLEL_AUDIT_CACHE.pop("shm", None)
    if previous is not None:
        try:
            previous.close()
        except Exception:
            pass
    _PARALLEL_AUDIT_CACHE.clear()
    shm = shared_memory.SharedMemory(name=key)
    arrays: dict[str, np.ndarray] = {}
    for desc in spec["arrays"]:
        array = np.ndarray(
            tuple(desc["shape"]),
            dtype=np.dtype(desc["dtype"]),
            buffer=shm.buf,
            offset=desc["offset"],
        )
        array.flags.writeable = False
        arrays[desc["key"]] = array
    fields = {name: arrays[f"field:{name}"] for name in spec.get("fields", [])}
    market = MarketDataMatrix(
        timestamps=arrays["timestamps"],
        timestamp_labels=tuple(spec.get("timestamps_labels", [])),
        session_ids=arrays["session_ids"],
        symbols=tuple(spec.get("symbols", [])),
        names=tuple(spec.get("names", [])),
        open=arrays["open"],
        high=arrays["high"],
        low=arrays["low"],
        close=arrays["close"],
        volume=arrays["volume"],
        tradable=arrays["tradable"],
        limit_up_locked=arrays["limit_up_locked"],
        limit_down_locked=arrays["limit_down_locked"],
        fields=MappingProxyType(fields),
        vector_fields=frozenset(spec.get("vector_fields", [])),
    )
    baseline = SimpleNamespace(**{
        name: arrays[f"signal:{name}"]
        for name in ("entry", "exit", "score", "entry_signal_code", "exit_signal_code")
    })
    _PARALLEL_AUDIT_CACHE.update(
        {"shm_name": key, "shm": shm, "market": market, "baseline": baseline},
    )
    return shm, market, baseline


def _compare_matrix_audit(
    market: MarketDataMatrix, baseline, actual, cutoff: int, start: str,
) -> dict:
    label = market.timestamp_labels[cutoff]
    rows = np.array([
        start <= value[:10] <= label[:10]
        for value in market.timestamp_labels[:cutoff + 1]
    ])
    count, compared, examples = 0, 0, []
    for name in ("entry", "exit", "score", "entry_signal_code", "exit_signal_code"):
        expected = getattr(baseline, name)[:cutoff + 1]
        observed = getattr(actual, name)[:cutoff + 1]
        diff = _different(expected, observed) & rows[:, None]
        count += int(diff.sum())
        compared += int(rows.sum()) * market.shape[1]
        for t, a in np.argwhere(diff)[:max(0, _EXAMPLES - len(examples))]:
            examples.append({
                "date": market.timestamp_labels[t], "symbol": market.symbols[a],
                "field": name, "baseline": _scalar(expected[t, a]),
                "recomputed": _scalar(observed[t, a]), "cutoff": label,
            })
    return {"differences": count, "compared_values": compared, "examples": examples}


def _parallel_matrix_worker(spec: dict, cutoff: int, kind: str) -> dict:
    try:
        _, market, baseline = _attach_parallel_context(spec)
        strategy = _load_parallel_strategy(spec.get("strategy_path"))
        if kind == "truncate":
            data = slice_market_data_matrix(market, 0, cutoff + 1)
        else:
            data = _perturb_matrix(market, cutoff)
        actual = compute_strategy_signals(strategy, data, spec.get("params") or {})
        if actual.shape != data.shape:
            raise ValueError("重算信号形状不匹配")
        return _compare_matrix_audit(market, baseline, actual, cutoff, spec.get("start", ""))
    except BaseException as exc:  # noqa: BLE001 — 与 _check 一致，单任务失败不拖垮全部抽样
        return {"__error__": type(exc).__name__}


def _parallel_matrix_worker_fork(cutoff: int, kind: str) -> dict:
    context = _FORK_AUDIT_CONTEXT
    if context is None:
        return {"__error__": "RuntimeError"}
    try:
        market = context["market"]
        baseline = context["baseline"]
        if kind == "truncate":
            data = slice_market_data_matrix(market, 0, cutoff + 1)
        else:
            data = _perturb_matrix(market, cutoff)
        actual = compute_strategy_signals(context["strategy"], data, context["params"])
        if actual.shape != data.shape:
            raise ValueError("重算信号形状不匹配")
        return _compare_matrix_audit(market, baseline, actual, cutoff, context["start"])
    except BaseException as exc:  # noqa: BLE001
        return {"__error__": type(exc).__name__}


def _parallel_matrix_fork_entry(cutoff: int, kind: str, conn) -> None:
    try:
        conn.send(("ok", _parallel_matrix_worker_fork(cutoff, kind)))
    except BaseException as exc:  # noqa: BLE001
        try:
            conn.send(("error", type(exc).__name__))
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _parallel_matrix_process_entry(spec: dict, cutoff: int, kind: str, conn) -> None:
    try:
        conn.send(("ok", _parallel_matrix_worker(spec, cutoff, kind)))
    except BaseException as exc:  # noqa: BLE001
        try:
            conn.send(("error", type(exc).__name__))
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _run_parallel_matrix_audits(
    market: MarketDataMatrix,
    baseline,
    tasks: list[tuple[int, str]],
    start: str,
    parallel: dict | None,
    cancel_event,
) -> dict[tuple[int, str], dict]:
    if not parallel or not tasks:
        return {}
    min_cells = int(parallel.get("min_cells", _PARALLEL_AUDIT_MIN_CELLS))
    if market.shape[0] * market.shape[1] < min_cells:
        return {}
    if parallel.get("strategy_path") is None:
        return {}
    workers = parallel.get("max_workers")
    if workers is None:
        # 全市场矩阵每次评估会分配指标/信号数组，4 路在 6GB RSS 上限下有 OOM 风险；
        # 大矩阵固定 2 路，小矩阵再放 4 路。
        workers = 2 if market.nbytes >= 256 * 1024 * 1024 else 4
    workers = max(1, min(int(workers), len(tasks)))
    if workers <= 1:
        return {}
    global _FORK_AUDIT_CONTEXT
    use_fork = (
        sys.platform.startswith("linux")
        and parallel.get("strategy") is not None
    )
    shm = None
    running: dict[tuple[int, str], tuple[Any, Any]] = {}
    pending = list(tasks)
    results: dict[tuple[int, str], dict] = {}

    def reap(key: tuple[int, str]) -> None:
        process, conn = running.pop(key)
        try:
            if conn.poll(0):
                tag, payload = conn.recv()
                results[key] = payload if tag == "ok" else {"__error__": payload}
            else:
                results[key] = {"__error__": "WorkerProcessError"}
        except Exception as exc:  # noqa: BLE001
            results[key] = {"__error__": type(exc).__name__}
        finally:
            try:
                conn.close()
            except Exception:
                pass
            try:
                process.join(timeout=2.0)
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=1.0)
            except Exception:
                pass

    params = parallel.get("params") or {}
    strategy_obj = parallel.get("strategy")

    def run_direct(key: tuple[int, str]) -> dict:
        cutoff, kind = key
        data = (
            slice_market_data_matrix(market, 0, cutoff + 1)
            if kind == "truncate" else _perturb_matrix(market, cutoff)
        )
        actual = compute_strategy_signals(strategy_obj, data, params)
        if actual.shape != data.shape:
            raise ValueError("重算信号形状不匹配")
        result = _compare_matrix_audit(market, baseline, actual, cutoff, start)
        del data, actual
        return result

    try:
        spec = None
        if use_fork:
            _FORK_AUDIT_CONTEXT = {
                "market": market,
                "baseline": baseline,
                "strategy": strategy_obj,
                "params": params,
                "start": start,
            }
            ctx = mp.get_context("fork")
        else:
            if strategy_obj is not None:
                # Windows 只能 spawn：先串行跑一项测速，只有节省的重算时间
                # 能覆盖进程启动开销时才并行剩余任务，避免快策略反向变慢。
                first = pending.pop(0)
                began = time.perf_counter()
                try:
                    results[first] = run_direct(first)
                except BaseException as exc:  # noqa: BLE001
                    results[first] = {"__error__": type(exc).__name__}
                elapsed = time.perf_counter() - began
                remaining = len(pending)
                batches = (remaining + workers - 1) // workers if remaining else 0
                profitable = (
                    remaining > batches
                    and elapsed * (remaining - batches)
                    > batches * _SPAWN_AUDIT_OVERHEAD_SECONDS
                )
                if not profitable:
                    for key in pending:
                        if cancel_event is not None and cancel_event.is_set():
                            break
                        try:
                            results[key] = run_direct(key)
                        except BaseException as exc:  # noqa: BLE001
                            results[key] = {"__error__": type(exc).__name__}
                    return results
            shm, spec, _ = _build_parallel_market_spec(
                market,
                baseline,
                {**parallel, "start": start},
            )
            ctx = mp.get_context("spawn")
        while pending or running:
            if cancel_event is not None and cancel_event.is_set():
                break
            while pending and len(running) < workers:
                key = pending.pop(0)
                cutoff, kind = key
                parent_conn, child_conn = ctx.Pipe(duplex=False)
                target = _parallel_matrix_fork_entry if use_fork else _parallel_matrix_process_entry
                args = (cutoff, kind, child_conn) if use_fork else (spec, cutoff, kind, child_conn)
                process = ctx.Process(
                    target=target,
                    args=args,
                    daemon=False,
                )
                process.start()
                child_conn.close()
                running[key] = (process, parent_conn)
            if not running:
                break
            progressed = False
            for key in list(running):
                process, conn = running[key]
                if conn.poll(0):
                    reap(key)
                    progressed = True
                elif not process.is_alive():
                    reap(key)
                    progressed = True
            if pending or running:
                if not progressed:
                    time.sleep(0.05)
        if cancel_event is not None and cancel_event.is_set():
            for key in list(running):
                process, conn = running.pop(key)
                try:
                    conn.close()
                except Exception:
                    pass
                try:
                    process.terminate()
                    process.join(timeout=1.0)
                except Exception:
                    pass
        return results
    except Exception as exc:  # noqa: BLE001 — 并发不可用时回退串行，不阻断回测
        logger.warning("parallel matrix audit unavailable, falling back to sequential: %s", exc)
        for key in list(running):
            process, conn = running.pop(key)
            try:
                conn.close()
            except Exception:
                pass
            try:
                process.terminate()
                process.join(timeout=1.0)
            except Exception:
                pass
        return {}
    finally:
        if use_fork:
            _FORK_AUDIT_CONTEXT = None
        if shm is not None:
            try:
                shm.close()
            except Exception:
                pass
            try:
                shm.unlink()
            except OSError:
                pass

def audit_matrix(
    market: MarketDataMatrix,
    baseline: SignalMatrix,
    evaluate: Callable[[MarketDataMatrix], SignalMatrix],
    *, start: str, end: str, cancel_event=None, parallel: dict | None = None,
) -> dict:
    candidates = [
        i for i, label in enumerate(market.timestamp_labels[:-1])
        if start <= label[:10] <= end
    ]
    checks = []
    cutoffs = _matrix_cutoffs(candidates)
    tasks = [(cutoff, kind) for cutoff in cutoffs for kind in ("truncate", "perturb")]
    parallel_results = _run_parallel_matrix_audits(
        market, baseline, tasks, start, parallel, cancel_event,
    )

    def compare(kind, cutoff):
        label = market.timestamp_labels[cutoff]
        if kind == "repeat":
            data = market
        elif kind == "truncate":
            data = slice_market_data_matrix(market, 0, cutoff + 1)
        else:
            data = _perturb_matrix(market, cutoff)
        actual = evaluate(data)
        if actual.shape != data.shape:
            raise ValueError("重算信号形状不匹配")
        result = _compare_matrix_audit(market, baseline, actual, cutoff, start)
        del data, actual
        return result

    large_matrix = market.shape[0] * market.shape[1] >= 1_000_000
    for cutoff in cutoffs:
        label = market.timestamp_labels[cutoff]
        for kind in ("truncate", "perturb"):
            if cancel_event is not None and cancel_event.is_set():
                return {**_report(checks), "status": "cancelled"}
            precomputed = parallel_results.get((cutoff, kind))
            if precomputed is not None:
                if "__error__" in precomputed:
                    checks.append({
                        "kind": kind, "cutoff": str(label), "status": "error",
                        "error": f"重算未完成（{precomputed['__error__']}）",
                        "differences": 0, "compared_values": 0, "examples": [],
                    })
                else:
                    checks.append({"kind": kind, "cutoff": str(label), "status": "completed", **precomputed})
                if large_matrix:
                    gc.collect()
                continue
            checks.append(_check(kind, label, lambda kind=kind, cutoff=cutoff: compare(kind, cutoff)))
            if large_matrix:
                gc.collect()
    if any(check["differences"] for check in checks):
        # 先排除非确定性/带状态策略，避免把随机变化直接解释为未来数据依赖。
        kind = "repeat"
        cutoff = max(i for i, label in enumerate(market.timestamp_labels) if start <= label[:10] <= end)
        label = market.timestamp_labels[cutoff]
        control = _check(kind, label, lambda: compare("repeat", cutoff))
        if control["differences"]:
            control.update(status="error", error="相同输入重算结果不一致，无法归因于未来数据")
        checks.append(control)
    return _report(checks)


def audit_frame(
    raw: pl.DataFrame, baseline: pl.DataFrame, evaluate: Callable[[pl.DataFrame], pl.DataFrame],
    *, start, end, time_col: str = "date", cancel_event=None,
) -> dict:
    times = raw[time_col].unique().sort().to_list()
    if times and isinstance(start, str) and not isinstance(times[0], str):
        start = type(times[0]).fromisoformat(start)
        end = type(times[0]).fromisoformat(end)
    candidates = [t for t in times[:-1] if start <= t <= end]
    checks = []

    def compare(kind, cutoff):
        if kind == "repeat":
            variant = raw
        elif kind == "truncate":
            variant = raw.filter(pl.col(time_col) <= cutoff)
        else:
            variant = _perturb_frame(raw, time_col, cutoff)
        return _compare_frames(baseline, evaluate(variant), time_col, start, cutoff)

    large_panel = raw.height >= 100_000
    for cutoff in _cutoffs(candidates):
        for kind in ("truncate", "perturb"):
            if cancel_event is not None and cancel_event.is_set():
                return {**_report(checks), "status": "cancelled"}

            checks.append(_check(kind, cutoff, lambda kind=kind, cutoff=cutoff: compare(kind, cutoff)))
            if large_panel:
                gc.collect()
    if any(check["differences"] for check in checks):
        kind, cutoff = "repeat", end
        control = _check(kind, cutoff, lambda: compare("repeat", cutoff))
        if control["differences"]:
            control.update(status="error", error="相同输入重算结果不一致，无法归因于未来数据")
        checks.append(control)
    return _report(checks)


def _manifest_path(data_dir: Path, run_id: str) -> Path:
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("回测编号无效")
    root = Path(data_dir).resolve()
    path = root / "backtest_runs" / f"{run_id}.json"
    if path.resolve() != path:
        raise ValueError("回测记录目录无效")
    return path


def save_evidence(data_dir: Path, evidence: dict) -> None:
    from app.services.fs_utils import atomic_write_text

    path = _manifest_path(data_dir, evidence["run_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(evidence, ensure_ascii=False, sort_keys=True, allow_nan=False, default=str)
    if len(content.encode()) > _MAX_MANIFEST_BYTES:
        raise ValueError("回测版本记录超过大小限制")
    # 先占用同编号写锁，防止两个 worker 的检查与原子替换之间发生覆盖。
    lock_path = path.with_suffix(".lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    try:
        if path.exists():
            raise FileExistsError("回测版本记录已存在")
        atomic_write_text(path, content)
    finally:
        lock_path.unlink(missing_ok=True)


def load_evidence(data_dir: Path, run_id: str) -> dict:
    path = _manifest_path(data_dir, run_id)
    if path.stat().st_size > _MAX_MANIFEST_BYTES:
        raise ValueError("回测版本记录超过大小限制")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != 1 or value.get("run_id") != run_id:
        raise ValueError("回测版本记录无效")
    return value


def _valid_etf_fills(trade, entry_day, entry_clock, signal, stamp, depth):
    entries = trade.get("entry_fills") or []
    exits = trade.get("exit_fills") or []
    times = [(str(x.get("date") or ""), str(x.get("time") or "")) for x in entries]
    if (not times or times[0] != (entry_day, entry_clock) or times != sorted(set(times))
            or times[-1] > (signal, stamp) or any(d != entry_day or not t for d, t in times)):
        return False
    for fills, total, buy in ((entries, trade.get("shares"), True), (exits, trade.get("exit_shares"), False)):
        if any(type(x.get("shares")) is not int or x["shares"] <= 0 for x in fills):
            return False
        if sum(x["shares"] for x in fills) != total:
            return False
        for leg in fills:
            limit, price = leg.get("limit_price"), leg.get("price")
            if depth and limit is not None:
                day = leg.get("date")
                clock = trade.get("entry_signal_time") if buy else (stamp if day == signal else "09:25")
                try:
                    if not buy and day != signal:
                        clock = leg.get("depth_order_time", clock)
                        if not "09:25" <= clock <= "09:30":
                            return False
                    decided = datetime.fromisoformat(f"{day}T{clock}")
                    seen = datetime.fromisoformat(leg["depth_at"])
                    if ((seen.hour, seen.minute) < (9, 25)
                            or clock >= leg["time"] or not 0 <= (decided - seen).total_seconds() < 60):
                        return False
                except (TypeError, ValueError, KeyError):
                    return False
            if not isinstance(price, (int, float)) or not 0 < price < float("inf"):
                return False
            if limit is not None and (not isinstance(limit, (int, float)) or not (price <= limit if buy else price >= limit)):
                return False
    return True


def audit_trade_timing(trades: list[dict], config: dict, backend: str, *, etf_policy=None) -> dict:
    """检查已记录的信号日与成交日，不把期末估值记录当成次日信号成交。"""
    differences, compared, examples = 0, 0, []
    post_auction = config.get("entry_execution") == "post_auction"
    etf_intraday = (
        backend == "minute_filter" and config.get("asset_type") == "etf"
        and config.get("minute_exit") == "etf_intraday"
    )
    if etf_intraday and etf_policy is None:
        from app.etf_rules import etf_rules

        etf_policy = etf_rules()
    for trade in trades:
        for side in ("entry", "exit"):
            signal = trade.get(f"{side}_signal_date")
            fill = trade.get(f"{side}_date")
            timed_exit = backend == "minute_filter" and bool(config.get("minute_exit"))
            if not signal or not fill:
                if timed_exit:
                    differences += 1
                    compared += 1
                continue
            signal, fill = str(signal)[:10], str(fill)[:10]
            next_open = config.get(f"{side}_fill") == "open_t+1"
            if side == "entry" and backend == "minute_filter":
                next_open = False  # 分钟策略按触发分钟入场，忽略日线 entry_fill。
            if side == "exit" and trade.get("exit_reason") != "signal":
                next_open = False
            compared += 1
            wrong_clock = post_auction and side == "entry" and (
                signal != fill or trade.get("entry_signal_time") != "09:26" or trade.get("entry_fill_time") != "09:30"
            )
            same_day_sale = post_auction and side == "exit" and fill <= str(trade.get("entry_date"))[:10]
            if timed_exit:
                next_open = False
                actual = str(trade[f"{side}_date"])[11:16]
                stamp = trade.get(f"{side}_signal_time")
                wrong_clock = (
                    not stamp or not actual or trade.get(f"{side}_fill_time") != actual
                    or (signal == fill and stamp >= actual)
                )
                if side == "entry":
                    order = trade.get("entry_order_time")
                    wrong_clock = wrong_clock or signal != fill or not order or not stamp <= order < actual
                else:
                    entry_day = str(trade.get("entry_date") or "")[:10]
                    same_day_sale = signal <= entry_day
                    raw_legs = trade.get("exit_fills") or []
                    legs = [(str(x.get("date") or "")[:10], str(x.get("time") or "")) for x in raw_legs]
                    wrong_clock = (
                        wrong_clock or not legs
                        or any(not d or not t for d, t in legs)
                        or legs[-1] != (fill, actual)
                        or legs != sorted(set(legs))
                    )
                    if not wrong_clock:
                        same_day_sale = same_day_sale or legs[0][0] <= entry_day
                        has_leg_signals = any("signal_date" in x or "signal_time" in x for x in raw_legs)
                        if has_leg_signals:
                            leg_signals = [
                                (str(x.get("signal_date") or "")[:10], str(x.get("signal_time") or ""))
                                for x in raw_legs
                            ]
                            same_day_sale = same_day_sale or any(d <= entry_day for d, _ in leg_signals)
                            wrong_clock = (
                                any(not d or not t for d, t in leg_signals)
                                or leg_signals[-1] != (signal, stamp)
                                or leg_signals != sorted(leg_signals)
                                or any(leg <= sig for leg, sig in zip(legs, leg_signals, strict=True))
                            )
                        else:
                            wrong_clock = legs[0] <= (signal, stamp)
                    if etf_intraday and not wrong_clock:
                        # T+1 允许买入日收盘发出次日卖单。只核对真实成交是否已解锁。
                        entry_clock = str(trade.get("entry_fill_time") or "")
                        try:
                            lag = etf_policy.resolve(trade["symbol"], date.fromisoformat(entry_day)).sell_lag_sessions
                        except (ValueError, KeyError):
                            wrong_clock = True
                        else:
                            same_day_sale = (
                                (signal, stamp) < (entry_day, entry_clock)
                                or legs[0] <= (entry_day, entry_clock)
                                or (lag == 1 and legs[0][0] == entry_day)
                                or trade.get("sell_lag_sessions") != lag
                                or not _valid_etf_fills(
                                    trade, entry_day, entry_clock, signal, stamp,
                                    (config.get("etf_orders") or {}).get("queue") == "depth",
                                )
                            )
            if wrong_clock or same_day_sale or signal > fill or (next_open and signal == fill):
                differences += 1
                if len(examples) < _EXAMPLES:
                    examples.append({
                        "symbol": trade["symbol"], "side": side,
                        "signal_date": signal, "fill_date": fill,
                    })
    return {
        "status": "failed" if differences else "passed" if compared else "insufficient",
        "compared_values": compared, "differences": differences, "examples": examples,
    }


def definition_versions(data_dir: Path, strategy) -> dict:
    """只读取策略及定义目录；绝不扫描偏好、密钥或环境变量。"""
    files = {}
    if strategy.file_path is not None:
        files["strategy"] = _file_digest(Path(strategy.file_path))
    for directory in ("custom_factors", "custom_signals", "position_policies"):
        root = Path(data_dir) / "user_data" / directory
        for path in sorted(root.glob("*")):
            if path.is_file() and path.suffix in {".json", ".py"}:
                files[f"{directory}/{path.name}"] = _file_digest(path)
    return {"sha256": json_digest(files), "files": files}


def _file_digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def runtime_version() -> dict:
    import tivelo_backtest

    from app import __version__

    root = Path(__file__).resolve().parents[1]
    paths = [
        "backtest/evidence.py", "backtest/engine.py", "backtest/strategy.py",
        "backtest/dynamic_daily.py", "backtest/native_minute.py", "backtest/minute_limit.py",
        "backtest/matrix.py", "backtest/swing_rules.py", "backtest/turtle_fast.py",
        "backtest/fundamentals.py", "backtest/minute_replay.py",
        "strategy_library.py", "strategy/market_data.py", "backtest/etf_minute.py", "etf_rules.py",
        "backtest/etf_orders.py", "backtest/etf_actions.py", "services/etf_distributions.py", "services/etf_depth.py",
        "strategy/engine.py", "strategy/scoring.py", "indicators/pipeline.py",
    ]
    files = {
        name: _file_digest(root / name)  # 冻结发行版可能只携带字节码。
        for name in paths
    }
    from app.strategy_library import library_root

    library = library_root()
    if library:
        # A single digest covers helper code and model inputs without exporting paths.
        resources = [library / "backend/app/custom", library / "data/strategies/support"]
        files["local_library"] = json_digest({
            str(path.relative_to(library)): _file_digest(path)
            for folder in resources for path in sorted(folder.rglob("*"))
            if path.is_file() and "__pycache__" not in path.parts and not path.is_symlink()
        })
    return {
        "application": __version__, "python": sys.version.split()[0],
        "tivelo_backtest": tivelo_backtest.__version__,
        "polars": pl.__version__, "numpy": np.__version__,
        "code_sha256": json_digest(files), "code_files": files,
    }


def _audit_cache_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "backtest_evidence_cache"


def _load_matrix_audit_cache(data_dir: Path, key: str) -> dict | None:
    path = _audit_cache_dir(data_dir) / f"{key}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema") != _AUDIT_CACHE_SCHEMA or payload.get("key") != key:
        return None
    report = payload.get("report")
    if not isinstance(report, dict) or report.get("status") not in {"passed", "failed"}:
        return None
    return report


def _save_matrix_audit_cache(data_dir: Path, key: str, report: dict) -> None:
    if report.get("status") not in {"passed", "failed"}:
        return
    directory = _audit_cache_dir(data_dir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{key}.json"
        payload = {
            "schema": _AUDIT_CACHE_SCHEMA,
            "key": key,
            "created_at": datetime.now(UTC).isoformat(),
            "report": report,
        }
        # 原子写入，避免并发 worker 看到半个 JSON 文件。
        fd, tmp_name = tempfile.mkstemp(prefix=f".{key}.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, default=str)
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        files = sorted(
            (item for item in directory.glob("*.json") if item.is_file()),
            key=lambda item: item.stat().st_mtime,
        )
        for stale in files[:-_AUDIT_CACHE_MAX_FILES]:
            try:
                stale.unlink()
            except OSError:
                pass
    except OSError as exc:
        logger.warning("save matrix audit cache failed: %s", exc)


class EvidenceRecorder:
    """一次回测专属的观察器，不进入共享缓存，也不保存全量行情副本。"""

    def __init__(
        self,
        data_dir: Path,
        config,
        strategy,
        strategy_engine,
        cancel_event=None,
        *,
        audit_future_leak: bool = True,
    ):
        self.data_dir = data_dir
        self.config = config
        self.etf_policy = None
        self.strategy = strategy
        self.cancel_event = cancel_event
        self.audit_future_leak = bool(audit_future_leak)
        self.datasets: dict[str, dict] = {}
        self.outputs: dict[str, dict] = {}
        self.reports: list[dict] = []
        self.raw_panel: pl.DataFrame | None = None
        self.prepare_panel: Callable | None = None
        self.definitions = definition_versions(data_dir, strategy)
        self.runtime = runtime_version()
        self.children = []
        if strategy.composite is not None:
            for child in strategy.composite.children:
                child_def = strategy_engine.get(child.strategy_id)
                self.children.append({
                    "id": child.strategy_id, "weight": child.weight,
                    "definitions": definition_versions(data_dir, child_def),
                })

    def record_frame(self, name: str, frame: pl.DataFrame) -> None:
        if not self.audit_future_leak and frame.height > 50_000:
            self.datasets[name] = _frame_summary(frame)
            return
        self.datasets[name] = fingerprint_frame(frame)

    def capture_panel(self, raw, prepare, auxiliaries) -> None:
        if self.audit_future_leak:
            self.raw_panel, self.prepare_panel = raw, prepare
        else:
            self.raw_panel, self.prepare_panel = None, None
        self.record_frame("daily_base", raw)
        for name, frame in auxiliaries.items():
            if frame is not None:
                self.record_frame(name, frame)

    def matrix_audit_cache_key(self, matrix_fingerprint: dict, cache_context: dict | None) -> str:
        return json_digest({
            "schema": _AUDIT_CACHE_SCHEMA,
            "audit": "matrix_signals_v1",
            "samples": _MATRIX_SAMPLES,
            "start": str(self.config.start),
            "end": str(self.config.end),
            "strategy_id": self.config.strategy_id,
            "definition": self.definitions.get("sha256"),
            "children": self.children,
            "runtime": self.runtime.get("code_sha256"),
            # 冻结包内没有 .py 源文件，code_sha256 在版本间可能相同；应用版本
            # 与是否冻结一起绑定缓存键，升级后不会复用旧版审计结果。
            "application": self.runtime.get("application"),
            "frozen": bool(getattr(sys, "frozen", False)),
            "matrix": matrix_fingerprint.get("sha256"),
            "context": cache_context or {},
        })

    def check_matrix(
        self, market, signals, evaluate, *,
        cache_context: dict | None = None, parallel: dict | None = None,
    ) -> None:
        if not self.audit_future_leak:
            self.datasets["daily_matrix"] = _matrix_summary(market)
            return
        self.datasets["daily_matrix"] = fingerprint_matrix(market)
        cache_key = None
        report = None
        if cache_context is not None:
            cache_key = self.matrix_audit_cache_key(self.datasets["daily_matrix"], cache_context)
            cached = _load_matrix_audit_cache(self.data_dir, cache_key)
            if cached is not None:
                report = {**cached, "cached": True}
        if report is None:
            report = {
                "scope": "daily_signals",
                **audit_matrix(
                    market, signals, evaluate, start=str(self.config.start), end=str(self.config.end),
                    cancel_event=self.cancel_event, parallel=parallel,
                ),
            }
            if cache_key is not None:
                _save_matrix_audit_cache(self.data_dir, cache_key, report)
        self.reports.append(report)

    def check_panel(self, baseline, evaluate) -> None:
        if not self.audit_future_leak:
            self.outputs["daily_features_and_signals"] = _frame_summary(baseline)
            self.raw_panel, self.prepare_panel = None, None
            return
        self.outputs["daily_features_and_signals"] = fingerprint_frame(baseline)
        if self.raw_panel is None or self.prepare_panel is None:
            self.reports.append({"scope": "daily_signals", "status": "error", "checks": [], "differences": 0})
            return
        self.reports.append({
            "scope": "daily_features_and_signals",
            **audit_frame(
                self.raw_panel, baseline, lambda raw: evaluate(self.prepare_panel(raw)),
                start=self.config.start, end=self.config.end, cancel_event=self.cancel_event,
            ),
        })
        # 检查完成后释放对大面板及准备上下文的引用。
        self.raw_panel, self.prepare_panel = None, None

    def check_minute(self, history, result, evaluate) -> None:
        if not self.audit_future_leak:
            return
        dtype = history.schema["datetime"]

        def decisions(value):
            price_fields = ("limit_price", "sell_limit_price") if self.config.asset_type == "etf" else ()
            rows = []
            for row in value.rows:
                timestamp = row.get("last_datetime")
                if timestamp is None:
                    raise ValueError("分钟信号缺少触发时间，无法检查")
                if isinstance(timestamp, str):
                    timestamp = datetime.fromisoformat(timestamp)
                rows.append({
                    "symbol": str(row["symbol"]), "datetime": timestamp,
                    "close": row.get("close"),
                    "score": (row.get("score") or 0.0) if self.config.asset_type == "etf"
                    else value.scores.get(str(row["symbol"]), 0.0),
                    **{key: row.get(key) for key in price_fields},
                })
            return pl.DataFrame(rows, schema={
                "symbol": pl.Utf8, "datetime": dtype, "close": pl.Float64, "score": pl.Float64,
                **{key: pl.Float64 for key in price_fields},
            })

        try:
            baseline = decisions(result)
            report = audit_frame(
                history, baseline, lambda variant: decisions(evaluate(variant)),
                start=history["datetime"].min(), end=history["datetime"].max(),
                time_col="datetime", cancel_event=self.cancel_event,
            )
            # 相邻两次信号之间可能没有常规抽样点，额外在实际信号处截断。
            if self.config.asset_type == "etf" and report["status"] != "cancelled":
                checked = {c["cutoff"] for c in report["checks"] if c["kind"] == "truncate"}
                end = history["datetime"].max()
                times = sorted({t for t in baseline["datetime"] if t < end and str(t) not in checked})
                for cutoff in _cutoffs(times):
                    if self.cancel_event is not None and self.cancel_event.is_set():
                        report["status"] = "cancelled"
                        break
                    def compare(cutoff=cutoff):
                        variant = history.filter(pl.col("datetime") <= cutoff)
                        return _compare_frames(
                            baseline, decisions(evaluate(variant)), "datetime",
                            history["datetime"].min(), cutoff,
                        )
                    report = _report([*report["checks"], _check("truncate", cutoff, compare)])
        except (ValueError, TypeError, pl.exceptions.PolarsError):
            report = {"status": "error", "checks": [], "differences": 0}
        self.reports.append({"scope": "minute_signals", **report})

    @staticmethod
    def minute_sample_days(days):
        return set(_cutoffs(days))

    def finish(self, result, effective_config: dict) -> dict:
        if not self.audit_future_leak:
            summary = {"status": "skipped", "checks": [], "differences": 0}
            sampled = False
            limitations = [
                "本次回测已关闭未来数据抽样检查，未执行截断与扰动重算。",
                "供应商历史修订、历史股票池及静态维表的时点正确性需另行核实。",
                "记录内容指纹和有效参数，不归档全量行情；原始数据被覆盖后不能仅凭指纹还原。",
            ]
        else:
            checks = [check for report in self.reports for check in report["checks"]]
            summary = _report(checks)
            if any(r["status"] == "cancelled" for r in self.reports):
                summary["status"] = "cancelled"
            elif any(r["status"] == "error" for r in self.reports) and summary["status"] != "failed":
                summary["status"] = "error"
            elif any(r["status"] == "insufficient" for r in self.reports) and summary["status"] == "passed":
                summary["status"] = "partial"
            sampled = True
            limitations = [
                "按交易时间抽样检查本次加载的输入、特征和信号，不是全时点无未来数据证明。",
                "供应商历史修订、历史股票池及静态维表的时点正确性需另行核实。",
                "记录内容指纹和有效参数，不归档全量行情；原始数据被覆盖后不能仅凭指纹还原。",
            ]
        definitions_after = definition_versions(self.data_dir, self.strategy)
        data_digest = json_digest({key: value["sha256"] for key, value in sorted(self.datasets.items())})
        config_digest = json_digest(effective_config)
        strategy = {
            "id": self.config.strategy_id, "backend": self.strategy.execution_backend,
            "meta": self.strategy.meta, "definitions": self.definitions, "children": self.children,
            "changed_during_run": definitions_after != self.definitions,
        }
        strategy["sha256"] = json_digest(strategy)
        runtime = self.runtime
        return {
            "schema_version": 1, "run_id": result.run_id,
            "created_at": datetime.now(UTC).isoformat(),
            "runtime": runtime,
            "config": effective_config, "config_sha256": config_digest,
            "strategy": strategy,
            "data": {
                "sha256": data_digest, "origin": "local_normalized_snapshot",
                "asset_type": self.config.asset_type,
                "daily_price_basis": effective_config.get("price_basis", "qfq"),
                "datasets": self.datasets,
            },
            "reproducibility_sha256": json_digest({
                "data": data_digest, "strategy": strategy["sha256"], "config": config_digest, "runtime": runtime,
            }),
            "lookahead": {**summary, "reports": self.reports, "sampled": sampled},
            "execution_timing": audit_trade_timing(
                result.trades, effective_config, self.strategy.execution_backend, etf_policy=self.etf_policy,
            ),
            "outputs": self.outputs,
            "result_summary": {
                key: _scalar(result.stats.get(key)) for key in (
                    "total_return", "annual_return", "max_drawdown", "sharpe", "win_rate", "n_trades",
                    "benchmark_symbol", "benchmark_return", "excess_return", "alpha",
                )
            },
            **({"opening_orders": result.stats["opening_orders"]} if "opening_orders" in result.stats else {}),
            "limitations": limitations,
        }
