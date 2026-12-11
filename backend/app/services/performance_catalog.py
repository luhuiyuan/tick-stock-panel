"""Register observed calculation versions separately from assessment evidence."""
from __future__ import annotations

import ast
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from app.services.backtest_job_store import SIGNAL_KEY_PREFIX, BacktestJobStore, now
from app.strategy import config, custom_signals

BASELINE_GAP = "未接入可核验的历史股票资格与冻结基准，未运行标准初检。"
_METADATA = {"id", "name", "description", "created_at", "updated_at", "archived", "archived_at", "tags"}


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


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
    return _digest(ast.dump(tree))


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

    def signal_input(signal):
        result = {k: v for k, v in signal.items() if k not in _METADATA}
        refs = custom_signals.expr_refs(signal["expr"]) if signal.get("type") == "composite" else set()
        result["atoms"] = {ref: signal_input(signals[ref]) if ref in signals and not signals[ref].get("expr")
                           else None for ref in sorted(refs)}
        result["factors"] = {key: factors[key] for key in sorted(factors) if f"custom_factor_{key}" in str(result)}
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
            db.execute("""CREATE TABLE IF NOT EXISTS performance_versions (
                sequence INTEGER PRIMARY KEY, kind TEXT NOT NULL, object_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL, created_at TEXT NOT NULL, daily INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS performance_current (
                kind TEXT NOT NULL, object_id TEXT NOT NULL, sequence INTEGER NOT NULL,
                name TEXT NOT NULL, PRIMARY KEY(kind, object_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS performance_formal_checks (
                sequence INTEGER PRIMARY KEY, job_id TEXT NOT NULL UNIQUE, baseline TEXT NOT NULL)""")

            db.execute("""CREATE TABLE IF NOT EXISTS performance_signal_baseline (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), version TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS performance_strategy_checks (
                sequence INTEGER PRIMARY KEY, job_id TEXT UNIQUE, baseline TEXT NOT NULL,
                reason TEXT)""")
            # 手动初检任务按版本记指针; 自动初检仍由标准 request_key 关联。
            db.execute("""CREATE TABLE IF NOT EXISTS performance_signal_checks (
                sequence INTEGER PRIMARY KEY, job_id TEXT UNIQUE, baseline TEXT NOT NULL,
                reason TEXT)""")

    @staticmethod
    def signal_fingerprint(entry, baseline: str) -> str:
        return _digest([entry[3], entry[4], baseline])

    @staticmethod
    def _record(db, entry, stamp: str | None) -> int:
        kind, key, name, daily, payload = entry
        active = db.execute('SELECT version FROM performance_signal_baseline WHERE singleton=1').fetchone() if kind == 'signal' and daily else None
        digest = PerformanceCatalog.signal_fingerprint(entry, active[0]) if active else _digest([daily, payload])
        current = db.execute("""SELECT c.sequence,v.fingerprint FROM performance_current c
            JOIN performance_versions v ON v.sequence=c.sequence WHERE c.kind=? AND c.object_id=?""",
                             (kind, key)).fetchone()
        sequence = current[0] if current and current[1] == digest else db.execute(
            """INSERT INTO performance_versions (kind,object_id,fingerprint,created_at,daily)
               VALUES (?,?,?,?,?)""", (kind, key, digest, stamp or now(), int(daily)),
        ).lastrowid
        db.execute("""INSERT INTO performance_current VALUES (?,?,?,?)
            ON CONFLICT(kind,object_id) DO UPDATE SET sequence=excluded.sequence,name=excluded.name
            WHERE sequence<>excluded.sequence OR name<>excluded.name""", (kind, key, sequence, name))
        return sequence

    def bind_formal(self, db, data_dir, engine, strategy_id, job_id, baseline, stamp):
        entry = next((row for row in collect_objects(data_dir, engine)
                      if row[:2] == ("strategy", strategy_id)), None)
        if entry is None:
            raise ValueError("无法登记正式策略计算版本")
        sequence = self._record(db, entry, stamp)
        db.execute("INSERT INTO performance_formal_checks VALUES (?,?,?)", (sequence, job_id, baseline))

    def reconcile(self, objects, *, kind: str | None = None) -> None:
        entries = [entry for entry in objects if kind is None or entry[0] == kind]
        now = datetime.now(UTC).isoformat()
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            present = {(kind, key) for kind, key, *_ in entries}
            query = "SELECT kind, object_id FROM performance_current"
            current = db.execute(query) if kind is None else db.execute(query + " WHERE kind=?", (kind,))
            obsolete = [tuple(row) for row in current if tuple(row) not in present]
            db.executemany("DELETE FROM performance_current WHERE kind=? AND object_id=?", obsolete)
            for entry in entries:
                self._record(db, entry, now)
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
                "fingerprint": digest, "created_at": created, "current": sequence == current,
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
                "can_scan": bool(sequence == current and not scan and summary.get('can_scan')),
                "horizons": summary.get("horizons") if kind == "signal" else None,
                "segments": summary.get("segments") if kind == "signal" else None,
                "metrics": summary.get('primary') if kind == 'signal' else (summary or None)}

    _EVIDENCE_JOIN = f"""LEFT JOIN performance_formal_checks f ON f.sequence=v.sequence
        LEFT JOIN performance_strategy_checks p ON p.sequence=v.sequence
        LEFT JOIN jobs pj ON pj.id=p.job_id
        LEFT JOIN performance_signal_checks ps ON ps.sequence=v.sequence
        LEFT JOIN jobs sj ON sj.id=ps.job_id
        LEFT JOIN jobs j ON j.id=coalesce(f.job_id,ps.job_id)
            OR (f.job_id IS NULL AND ps.job_id IS NULL
                AND j.request_key='{SIGNAL_KEY_PREFIX}signal_assessment:' || v.sequence)
        LEFT JOIN jobs s ON s.request_key='{SIGNAL_KEY_PREFIX}signal_scan:' || v.sequence"""
    _FIELDS = ("v.*, c.name,c.sequence,coalesce(f.job_id,p.job_id,ps.job_id,j.id),"
               "coalesce(f.baseline,p.baseline,ps.baseline,json_extract(j.config,'$.baseline_version')),"
               "coalesce(pj.state,sj.state,j.state),coalesce(pj.metrics,sj.metrics,j.metrics),"
               "coalesce(pj.error,sj.error,j.error),s.id,s.state,p.reason")

    def list_current(self) -> list[dict]:
        with self.store.connection() as db:
            rows = db.execute(f"""SELECT {self._FIELDS} FROM performance_versions v
                JOIN performance_current c ON c.sequence=v.sequence {self._EVIDENCE_JOIN}
                ORDER BY v.created_at DESC, v.sequence DESC""")
            return [self._present(row) for row in rows]

    def versions(self, kind: str, key: str) -> list[dict]:
        with self.store.connection() as db:
            rows = db.execute(f"""SELECT {self._FIELDS} FROM performance_versions v
                JOIN performance_current c USING (kind,object_id) {self._EVIDENCE_JOIN}
                WHERE v.kind=? AND v.object_id=? ORDER BY v.sequence DESC""", (kind, key))
            return [self._present(row) for row in rows]
