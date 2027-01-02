"""Register observed calculation versions separately from assessment evidence."""
from __future__ import annotations

import ast
import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from app.services.backtest_job_store import (
    SIGNAL_KEY_PREFIX, STRATEGY_METRIC_KEYS, BacktestJobStore, config_window, now,
)
from app.strategy import config, custom_signals

BASELINE_GAP = "未接入可核验的历史股票资格与冻结基准，未运行标准初检。"
# 指标字段集合统一来自 metrics_schema（STRATEGY_METRIC_KEYS 即 SUMMARY_KEYS）。
_METADATA = {"id", "name", "description", "created_at", "updated_at", "archived", "archived_at", "tags"}


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _ast_dump(node) -> str:
    """跨 Python 版本稳定的 AST 序列化（与 3.11 的 ``ast.dump`` 输出一致）。

    ``ast.dump`` 的输出随解释器版本变化：3.12 起 ``FunctionDef``/``AsyncFunctionDef``/
    ``ClassDef`` 多了 ``type_params`` 字段（默认 ``[]``），同一份策略源码在云端(3.11)
    与 worker(3.12+) 会算出不同指纹。这里手写与 3.11 等价的序列化并跳过 ``type_params``，
    让指纹只取决于策略定义本身，而不取决于运行它的 Python 版本。
    """
    if isinstance(node, ast.AST):
        cls = type(node)
        parts = []
        for name in node._fields:
            if name == "type_params":  # 3.12+ 的语法字段，不参与定义指纹
                continue
            try:
                value = getattr(node, name)
            except AttributeError:
                continue
            if value is None and getattr(cls, name, ...) is None:
                continue
            parts.append(f"{name}={_ast_dump(value)}")
        return f"{cls.__name__}({', '.join(parts)})"
    if isinstance(node, list):
        return "[" + ", ".join(_ast_dump(item) for item in node) + "]"
    return repr(node)


def _source(path: Path | None) -> str | None:
    if path is None:
        return None
    tree = ast.parse(path.read_bytes())
    for node in tree.body:
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict)
                and any(isinstance(t, ast.Name) and t.id == "META" for t in node.targets)):
            pairs = [(k, v) for k, v in zip(node.value.keys, node.value.values, strict=True)
                     if not (isinstance(k, ast.Constant) and k.value in _METADATA)]
            node.value.keys = [k for k, _ in pairs]
            node.value.values = [v for _, v in pairs]
    return _digest(_ast_dump(tree))


def _collect_signals(data_dir):
    signals = {s["id"]: s for s in custom_signals.load_all(data_dir)}
    factors = {}
    for path in sorted((data_dir / "user_data" / "custom_factors").glob("*.json")):
        try:
            data = json.loads(path.read_bytes())
            if isinstance(data, dict):
                factors[path.stem] = {k: v for k, v in data.items() if k not in _METADATA}
        except (OSError, ValueError):
            factors[path.stem] = None
    factor_keys = sorted(factors)
    cache: dict[str, dict] = {}

    def signal_input(signal):
        # 同一原子信号可能被多个组合信号引用；缓存避免重复构造（输出内容不变）。
        cached = cache.get(signal["id"])
        if cached is not None:
            return cached
        result = {k: v for k, v in signal.items() if k not in _METADATA}
        refs = custom_signals.expr_refs(signal["expr"]) if signal.get("type") == "composite" else set()
        result["atoms"] = {ref: signal_input(signals[ref]) if ref in signals and not signals[ref].get("expr")
                           else None for ref in sorted(refs)}
        # str(result) 只算一次：此前在因子循环里对每个因子重复序列化整棵结果（842 信号 × 507 因子）。
        text = str(result)
        result["factors"] = {key: factors[key] for key in factor_keys if f"custom_factor_{key}" in text}
        cache[signal["id"]] = result
        return result

    inputs = {custom_signals.resolve_column(s): signal_input(s) for s in signals.values()}
    return signals, inputs


def _signal_entries(signals, inputs):
    for key, signal in signals.items():
        if not signal.get("archived"):
            yield ("signal", key, signal["name"], signal.get("timeframe") != "intraday",
                   inputs[custom_signals.resolve_column(signal)])


def collect_signals(data_dir):
    yield from _signal_entries(*_collect_signals(data_dir))


def _strategy_entry(data_dir, strategy, inputs):
    meta = strategy.meta
    key = meta["id"]
    overrides = config.load_override(data_dir, key)
    columns = [*strategy.entry_signals, *strategy.exit_signals, *strategy.required_features]
    for field in ("entry_signals", "exit_signals"):
        if isinstance(overrides.get(field), list):
            columns.extend(overrides[field])
    signal_columns = {col if col.startswith(("csg_", "signal_")) else f"signal_{col}" for col in columns}
    try:
        source = _source(strategy.file_path)
    except (OSError, SyntaxError):
        source = None
    return ("strategy", key, meta["name"], "1d" in meta.get("timeframes", ("1d",)), {
        "source": source, "meta": {k: v for k, v in meta.items() if k not in _METADATA},
        "overrides": overrides, "signals": {k: inputs[k] for k in sorted(signal_columns & inputs.keys())},
    })


def strategy_definition_version(data_dir, engine, strategy_id: str) -> str:
    """Observe the catalog's calculation fingerprint without updating catalog state."""
    strategy = engine.get(strategy_id)
    if strategy.meta.get("research_only"):
        raise ValueError("策略未登记为正式定义")
    _, inputs = _collect_signals(data_dir)
    _, _, _, daily, payload = _strategy_entry(data_dir, strategy, inputs)
    if not daily or not payload["source"]:
        raise ValueError("无法验证已登记的日线策略定义")
    return _digest([daily, payload])


def collect_objects(data_dir, engine):
    signals, inputs = _collect_signals(data_dir)
    yield from _signal_entries(signals, inputs)
    for strategy in engine.strategy_definitions():
        if not strategy.meta.get("research_only"):
            yield _strategy_entry(data_dir, strategy, inputs)


class PerformanceCatalog:
    def __init__(self, store: BacktestJobStore):
        self.store = store
        with store.connection() as db:
            # 版本目录、当前版本指针、初检指针合为一张表。
            db.execute("""CREATE TABLE IF NOT EXISTS performance_versions (
                sequence INTEGER PRIMARY KEY, kind TEXT NOT NULL, object_id TEXT NOT NULL,
                name TEXT NOT NULL, fingerprint TEXT NOT NULL, created_at TEXT NOT NULL,
                daily INTEGER NOT NULL, is_current INTEGER NOT NULL DEFAULT 0,
                formal_job_id TEXT, formal_baseline TEXT,
                check_job_id TEXT, check_baseline TEXT, check_reason TEXT)""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_performance_current
                ON performance_versions(kind, object_id) WHERE is_current=1""")

    @staticmethod
    def signal_fingerprint(entry, baseline: str) -> str:
        return _digest([entry[3], entry[4], baseline])

    @staticmethod
    def _record(db, entry, stamp: str | None) -> int:
        kind, key, name, daily, payload = entry
        from app.services import preferences

        active = None
        if kind == 'signal' and daily:
            version = preferences.get_performance_signal_baseline()
            active = (version,) if version else None
        digest = PerformanceCatalog.signal_fingerprint(entry, active[0]) if active else _digest([daily, payload])
        current = db.execute(
            "SELECT sequence, fingerprint FROM performance_versions "
            "WHERE kind=? AND object_id=? AND is_current=1", (kind, key),
        ).fetchone()
        if current is not None and current[1] == digest:
            sequence = current[0]
            db.execute(
                "UPDATE performance_versions SET name=? WHERE sequence=? AND name<>?",
                (name, sequence, name),
            )
            return sequence
        if current is not None:
            db.execute(
                "UPDATE performance_versions SET is_current=0 WHERE kind=? AND object_id=? AND is_current=1",
                (kind, key),
            )
        # 同指纹的历史版本仍保留着完成/运行中的初检或正式校验证据时，优先恢复该版本，
        # 避免因基准偏好短暂漂移或行情修订来回切换而新建无证据版本，让已完成的结果“消失”。
        prior = db.execute(
            """SELECT sequence FROM performance_versions
               WHERE kind=? AND object_id=? AND fingerprint=? AND is_current=0
                 AND (formal_job_id IS NOT NULL OR check_job_id IS NOT NULL)
               ORDER BY sequence DESC LIMIT 1""",
            (kind, key, digest),
        ).fetchone()
        if prior is not None:
            db.execute(
                "UPDATE performance_versions SET is_current=1, name=? WHERE sequence=?",
                (name, prior[0]),
            )
            return prior[0]
        sequence = db.execute(
            """INSERT INTO performance_versions
               (kind,object_id,name,fingerprint,created_at,daily,is_current)
               VALUES (?,?,?,?,?,?,1)""", (kind, key, name, digest, stamp or now(), int(daily)),
        ).lastrowid
        return sequence

    def bind_formal(self, db, data_dir, engine, strategy_id, job_id, baseline, stamp):
        entry = next((row for row in collect_objects(data_dir, engine)
                      if row[:2] == ("strategy", strategy_id)), None)
        if entry is None:
            raise ValueError("无法登记正式策略计算版本")
        sequence = self._record(db, entry, stamp)
        db.execute(
            "UPDATE performance_versions SET formal_job_id=?, formal_baseline=? WHERE sequence=?",
            (job_id, baseline, sequence),
        )

    @staticmethod
    def _entry_digest(entry, active: str | None) -> str:
        kind, key, name, daily, payload = entry
        if kind == 'signal' and daily and active:
            return PerformanceCatalog.signal_fingerprint(entry, active)
        return _digest([daily, payload])

    def _reconcile_needed(self, entries, kind: str | None) -> bool:
        """只读预检：库内当前版本与本次目录完全一致时跳过写事务。

        列表接口每次都会 reconcile 全量目录；稳定状态下逐条比对 1000+ 对象、
        在 BEGIN IMMEDIATE 写事务里占着 SQLite 唯一写锁，会和 worker 心跳等
        写者互相排队。这里先用只读查询判断有没有任何新增/变更/过期，没有就直接
        返回，避免每次打开页面都抢一次写锁。
        """
        from app.services import preferences

        active = preferences.get_performance_signal_baseline()
        with self.store.connection() as db:
            query = "SELECT kind, object_id, fingerprint, name FROM performance_versions WHERE is_current=1"
            rows = db.execute(query).fetchall() if kind is None else db.execute(query + " AND kind=?", (kind,)).fetchall()
        current = {(row[0], row[1]): (row[2], row[3]) for row in rows}
        present = set()
        for entry in entries:
            kind_, key, name, daily, payload = entry
            present.add((kind_, key))
            existing = current.get((kind_, key))
            if existing is None or existing[0] != self._entry_digest(entry, active) or existing[1] != name:
                return True
        return any(key not in present for key in current)

    def reconcile(self, objects, *, kind: str | None = None) -> None:
        entries = [entry for entry in objects if kind is None or entry[0] == kind]
        if not self._reconcile_needed(entries, kind):
            return
        now_stamp = datetime.now(UTC).isoformat()
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            present = {(kind_, key) for kind_, key, *_ in entries}
            query = "SELECT sequence, kind, object_id FROM performance_versions WHERE is_current=1"
            current = db.execute(query) if kind is None else db.execute(query + " AND kind=?", (kind,))
            obsolete = [sequence for sequence, kind_, key in current if (kind_, key) not in present]
            for sequence in obsolete:
                db.execute("UPDATE performance_versions SET is_current=0 WHERE sequence=?", (sequence,))
            for entry in entries:
                self._record(db, entry, now_stamp)
            db.commit()

    @staticmethod
    def _present(row) -> dict:
        (
            sequence, kind, key, digest, created, daily, name, current, job, baseline,
            state, metrics, error, scan, scan_state, strategy_reason,
        ) = row
        summary = json.loads(metrics) if metrics and state == 'succeeded' else {}
        if kind == "strategy" and state == "succeeded" and baseline and baseline.startswith("local:"):
            status = "insufficient_data"
        else:
            status = state or ("insufficient_data" if daily else "manual_only")
        if kind == 'strategy' and state == 'succeeded' and baseline and baseline.startswith('formal:strategy:'):
            status = summary.get('outcome', 'insufficient_data')
            if status == 'insufficient_evidence':
                status = 'insufficient_data'
        if kind == 'signal' and state == 'succeeded':
            status = summary.get('outcome', 'insufficient_data')
        if state == "succeeded" and not metrics:
            status = "insufficient_data"
        return {"kind": kind, "id": key, "name": name, "version": str(sequence),
                "fingerprint": digest, "created_at": created, "current": bool(current),
                "timeframe": "daily" if daily else "minute", "baseline_version": baseline,
                "research_only": bool(baseline and baseline.startswith("local:")),
                "assessment_status": status, "assessment_job_id": job,
                "assessment_report_available": bool(state == "succeeded" and job),
                "assessment_reason": (
                    error or summary.get("reason") or strategy_reason
                    or ("现有数据研究；非标准初检。" if baseline and baseline.startswith("local:")
                        else "标准信号初检。" if kind == "signal"
                        else "独立的正式初检；不使用候选研究成绩。")
                ) if job else (
                    strategy_reason or (BASELINE_GAP if daily else "分钟对象不自动初检。")),
                "research_status": scan_state or "not_started", "scan_job_id": scan,
                "can_scan": bool(current and not scan and summary.get('can_scan')),
                "horizons": summary.get("horizons") if kind == "signal" else None,
                "segments": summary.get("segments") if kind == "signal" else None,
                "metrics": summary.get('primary') if kind == 'signal' else (summary or None)}

    _EVIDENCE_JOIN = f"""LEFT JOIN jobs pj ON pj.id=coalesce(v.formal_job_id,v.check_job_id)
        LEFT JOIN jobs j ON v.kind='signal' AND v.formal_job_id IS NULL AND v.check_job_id IS NULL
            AND j.request_key='{SIGNAL_KEY_PREFIX}signal_assessment:' || v.sequence
        LEFT JOIN jobs s ON s.request_key='{SIGNAL_KEY_PREFIX}signal_scan:' || v.sequence"""
    _FIELDS = ("v.sequence,v.kind,v.object_id,v.fingerprint,v.created_at,v.daily,v.name,v.is_current,"
               "coalesce(v.formal_job_id,v.check_job_id,j.id),"
               "coalesce(v.formal_baseline,v.check_baseline,json_extract(j.config,'$.baseline_version')),"
               "coalesce(pj.state,j.state),coalesce(pj.metrics,j.metrics),coalesce(pj.error,j.error),"
               "s.id,s.state,v.check_reason")

    def _attach_latest_backtests(self, rows: list[dict]) -> None:
        """初检未成功时，指标列回退展示最近一次默认参数的手动回测结果。"""
        strategy_ids = sorted({row["id"] for row in rows if row["kind"] == "strategy"})
        fallback: dict[str, dict] = {}
        if strategy_ids:
            marks = ",".join("?" * len(strategy_ids))
            with self.store.connection() as db:
                db.row_factory = sqlite3.Row
                candidates = db.execute(
                    f"""SELECT id, config, metrics, finished_at, created_at,
                        json_extract(config,'$.strategy_id') AS strategy_id
                        FROM jobs
                        WHERE kind='strategy' AND state='succeeded' AND metrics IS NOT NULL
                          AND substr(request_key, 1, 3) = 'bt_'
                          AND json_extract(config,'$.strategy_id') IN ({marks})
                          AND (json_extract(config,'$.params') IS NULL OR json_extract(config,'$.params')='{{}}')
                          AND (json_extract(config,'$.overrides') IS NULL OR json_extract(config,'$.overrides')='{{}}')
                        ORDER BY coalesce(finished_at, created_at) DESC, rowid DESC""",
                    strategy_ids,
                ).fetchall()
            for candidate in candidates:
                strategy_id = candidate["strategy_id"]
                if strategy_id in fallback:
                    continue
                raw = candidate["metrics"]
                metrics = json.loads(raw) if isinstance(raw, (str, bytes)) else (raw or {})
                clean = {
                    key: metrics[key] for key in STRATEGY_METRIC_KEYS
                    if isinstance(metrics, dict) and isinstance(metrics.get(key), (int, float))
                    and not isinstance(metrics.get(key), bool)
                }
                if not clean:
                    continue
                start, end = config_window(json.loads(candidate["config"]))
                fallback[strategy_id] = {
                    "job_id": candidate["id"], "metrics": clean,
                    "start": start or None, "end": end or None,
                    "finished_at": candidate["finished_at"] or candidate["created_at"],
                }
        for row in rows:
            row["metrics_source"] = None
            row["metrics_job_id"] = None
            row["metrics_window"] = None
            row["metrics_finished_at"] = None
            if row["kind"] != "strategy":
                continue
            if row["assessment_status"] == "succeeded":
                row["metrics_source"] = "assessment"
                continue
            entry = fallback.get(row["id"])
            if entry is None:
                continue
            row["metrics"] = entry["metrics"]
            row["metrics_source"] = "latest_backtest"
            row["metrics_job_id"] = entry["job_id"]
            row["metrics_window"] = {"start": entry["start"], "end": entry["end"]}
            row["metrics_finished_at"] = entry["finished_at"]

    def list_current(self) -> list[dict]:
        with self.store.connection() as db:
            rows = db.execute(f"""SELECT {self._FIELDS} FROM performance_versions v
                {self._EVIDENCE_JOIN} WHERE v.is_current=1
                ORDER BY v.created_at DESC, v.sequence DESC""")
            result = [self._present(row) for row in rows]
        self._attach_latest_backtests(result)
        return result

    def versions(self, kind: str, key: str) -> list[dict]:
        with self.store.connection() as db:
            rows = db.execute(f"""SELECT {self._FIELDS} FROM performance_versions v
                {self._EVIDENCE_JOIN} WHERE v.kind=? AND v.object_id=?
                ORDER BY v.sequence DESC""", (kind, key))
            result = [self._present(row) for row in rows]
        self._attach_latest_backtests(result)
        return result
