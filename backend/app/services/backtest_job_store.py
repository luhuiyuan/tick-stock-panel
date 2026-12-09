"""Persistent job store for the unified async backtest queue.

Mirrors the transactional discipline of engine_jobs.JobStore (WAL, short
connections, IMMEDIATE transactions) but is purpose-built for the three
backtest task kinds: strategy / robust_optimize / walkforward.

One row per submitted job. Full results live in gzip files under results/;
the DB row keeps only a relative result_path plus metadata and progress.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

RESEARCH_KEY_PREFIX = "confirmed-research:"
FORMAL_KEY_PREFIX = RESEARCH_KEY_PREFIX + "formal:"
SIGNAL_KEY_PREFIX = RESEARCH_KEY_PREFIX + "signal:"
STRATEGY_ASSESSMENT_KEY_PREFIX = "performance-strategy-assessment:"
SIGNAL_JOB_KINDS = ("signal_assessment", "signal_scan")
KINDS = ("strategy", "robust_optimize", "walkforward")
TERMINAL = frozenset({"succeeded", "failed", "cancelled", "interrupted"})
ACTIVE = frozenset({"queued", "running", "cancelling"})

DEFAULT_MAX_JOBS = 200
DEFAULT_MAX_AGE_DAYS = 90


class BacktestJobError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def now() -> str:
    return datetime.now(UTC).isoformat()


def config_window(config: dict[str, Any]) -> tuple[str, str]:
    """任务实际回测区间。

    策略任务直接写 ``start``/``end``；信号初检与扫参没有这两个字段，冻结基准
    把交易日序列放在 ``baseline.calendar``，取首尾即区间。
    """
    start, end = config.get("start"), config.get("end")
    if start and end:
        return str(start), str(end)
    baseline = config.get("baseline")
    calendar = baseline.get("calendar") if isinstance(baseline, dict) else None
    if isinstance(calendar, list) and calendar:
        return str(start or calendar[0]), str(end or calendar[-1])
    return (str(start) if start else ""), (str(end) if end else "")


def search_clause(
    strategy: str | None,
    names: dict[str, str] | None = None,
) -> tuple[str, list[Any]]:
    """构造任务名搜索的 SQL 片段。

    信号任务在 config 里写 ``signal_id`` + ``name``（中文），策略任务只有
    ``strategy_id``，中文名要由调用方从策略注册表传入 ``names`` 才能命中。
    走 SQL 而不是取回后在 Python 过滤，避免 5000 行截断把老任务漏掉。
    """
    needle = (strategy or "").strip().lower()
    if not needle:
        return "", []
    parts = [
        "lower(coalesce(json_extract(config,'$.strategy_id'),'')) LIKE ?",
        "lower(coalesce(json_extract(config,'$.signal_id'),'')) LIKE ?",
        "lower(coalesce(json_extract(config,'$.name'),'')) LIKE ?",
    ]
    params: list[Any] = [f"%{needle}%"] * 3
    matched = sorted({sid for sid, label in (names or {}).items() if needle in str(label).lower()})
    if matched:
        parts.append("json_extract(config,'$.strategy_id') IN (" + ",".join("?" * len(matched)) + ")")
        params.extend(matched)
    return "(" + " OR ".join(parts) + ")", params


class BacktestJobStore:
    """SQLite-backed job index + gzip result files under ``data/backtest_jobs``."""

    def __init__(self, data_dir: Path | str, *, max_jobs: int = DEFAULT_MAX_JOBS,
                 max_age_days: int = DEFAULT_MAX_AGE_DAYS) -> None:
        self.root = (Path(data_dir).resolve() / "backtest_jobs")
        if self.root.is_symlink():
            raise BacktestJobError("UNSAFE_PATH", "任务目录不能是符号链接")
        self.root.mkdir(parents=True, exist_ok=True)
        self.results_dir = self.root / "results"
        self.results_dir.mkdir(exist_ok=True)
        self.database = self.root / "jobs.sqlite3"
        self.max_jobs = max(1, int(max_jobs))
        self.max_age_days = max(1, int(max_age_days))
        with self.connection() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise BacktestJobError("SCHEMA_UNSUPPORTED", "任务索引版本高于当前程序")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS jobs ("
                "id TEXT PRIMARY KEY, "
                "request_key TEXT UNIQUE NOT NULL, "
                "kind TEXT NOT NULL, "
                "state TEXT NOT NULL, "
                "config BLOB NOT NULL, "
                "progress BLOB NOT NULL DEFAULT '[]', "
                "result_path TEXT, "
                "error TEXT, "
                "metrics BLOB, "
                "data_revisions BLOB, "
                "created_at TEXT NOT NULL, "
                "started_at TEXT, "
                "finished_at TEXT, "
                "duration_ms INTEGER"
                ")"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC)"
            )
            conn.execute("PRAGMA user_version=1")
            conn.commit()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        # Short-lived, never shared across threads.
        conn = sqlite3.connect(self.database, timeout=10, isolation_level=None)
        try:
            conn.execute("PRAGMA synchronous=FULL")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self, job_id: str) -> Iterator[dict[str, Any]]:
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                conn.rollback()
                raise BacktestJobError("NOT_FOUND", f"任务不存在: {job_id}")
            data = self._row_to_dict(row)
            try:
                yield data
            except BaseException:
                conn.rollback()
                raise
            else:
                self._update(conn, data)
                conn.commit()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | tuple) -> dict[str, Any]:
        keys = (
            "id", "request_key", "kind", "state", "config", "progress",
            "result_path", "error", "metrics", "data_revisions",
            "created_at", "started_at", "finished_at", "duration_ms",
        )
        d = dict(zip(keys, row))
        for field in ("config", "progress", "metrics", "data_revisions"):
            raw = d.get(field)
            if isinstance(raw, (bytes, str)):
                try:
                    d[field] = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    d[field] = None if field != "progress" else []
            else:
                d[field] = raw
        return d

    @staticmethod
    def _update(conn: sqlite3.Connection, data: dict[str, Any]) -> None:
        def blob(field: str):
            value = data.get(field)
            return None if value is None else json.dumps(value, ensure_ascii=False, default=str)

        conn.execute(
            "UPDATE jobs SET state=?, progress=?, result_path=?, error=?, metrics=?, "
            "started_at=?, finished_at=?, duration_ms=? WHERE id=?",
            (
                data["state"], blob("progress"), data.get("result_path"),
                data.get("error"), blob("metrics"),
                data.get("started_at"), data.get("finished_at"), data.get("duration_ms"),
                data["id"],
            ),
        )

    def create(
        self,
        *,
        request_key: str,
        kind: str,
        config: dict[str, Any],
        data_revisions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Create a queued job. Returns existing row if request_key already present (idempotent)."""
        if kind not in KINDS:
            raise BacktestJobError("BAD_KIND", f"未知任务类型: {kind}")
        job_id = uuid.uuid4().hex[:20]
        created = now()
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM jobs WHERE request_key=?", (request_key,)
            ).fetchone()
            if existing is not None:
                row = existing
                conn.rollback()
                return self._row_to_dict(row)
            conn.execute(
                "INSERT INTO jobs (id, request_key, kind, state, config, progress, "
                "data_revisions, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    job_id, request_key, kind, "queued",
                    json.dumps(config, ensure_ascii=False, default=str),
                    "[]",
                    json.dumps(data_revisions or {}, ensure_ascii=False),
                    created,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._row_to_dict(row)

    def find_request(self, request_key: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE request_key=?", (request_key,)
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._row_to_dict(row) if row else None

    def list(
        self,
        *,
        kind: str | None = None,
        status: str | None = None,
        strategy: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 100,
        names: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind=?")
            params.append(kind)
        if status:
            clauses.append("state=?")
            params.append(status)
        clause, extra = search_clause(strategy, names)
        if clause:
            clauses.append(clause)
            params.extend(extra)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM jobs {where} ORDER BY created_at DESC LIMIT ?",
                (*params, max(1, min(int(limit), 500))),
            ).fetchall()
        items = [self._row_to_dict(r) for r in rows]
        # 日期区间要比较 config 里的 start/end，仍在 Python 侧过滤。
        if date_from or date_to:
            def in_range(item: dict[str, Any]) -> bool:
                s, e = config_window(item.get("config") or {})
                if date_from and e and e < date_from:
                    return False
                if date_to and s and s > date_to:
                    return False
                return True
            items = [i for i in items if in_range(i)]
        return items

    # 活跃任务优先：运行中 → 排队/取消中 → 其它，同组内按创建时间倒序。
    _ACTIVE_FIRST = (
        "ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1 "
        "WHEN 'cancelling' THEN 1 ELSE 2 END, created_at DESC, rowid DESC"
    )

    def list_page(
        self,
        *,
        kind: str | None = None,
        status: str | None = None,
        strategy: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 100,
        offset: int = 0,
        names: dict[str, str] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """分页查询，返回 (当前页任务, 过滤后总数)。

        名称搜索已下推到 SQL；只有日期区间需要读 config 的 start/end，仍退化
        为全量取回后 Python 过滤再切片。
        """
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind=?")
            params.append(kind)
        if status:
            clauses.append("state=?")
            params.append(status)
        clause, extra = search_clause(strategy, names)
        if clause:
            clauses.append(clause)
            params.extend(extra)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.connection() as conn:
            if not date_from and not date_to:
                total = int(conn.execute(f"SELECT COUNT(*) FROM jobs {where}", params).fetchone()[0])
                rows = conn.execute(
                    f"SELECT * FROM jobs {where} {self._ACTIVE_FIRST} LIMIT ? OFFSET ?",
                    (*params, limit, offset),
                ).fetchall()
                return [self._row_to_dict(r) for r in rows], total
            rows = conn.execute(
                f"SELECT * FROM jobs {where} {self._ACTIVE_FIRST} LIMIT 5000", params
            ).fetchall()
        items = [self._row_to_dict(r) for r in rows]
        if date_from or date_to:
            def in_range(item: dict[str, Any]) -> bool:
                s, e = config_window(item.get("config") or {})
                if date_from and e and e < date_from:
                    return False
                if date_to and s and s > date_to:
                    return False
                return True
            items = [i for i in items if in_range(i)]
        return items[offset:offset + limit], len(items)

    def next_queued(self) -> dict[str, Any] | None:
        """Atomically claim the oldest queued job (mark running) for the single owner."""
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM jobs WHERE state='queued' "
                "ORDER BY CASE WHEN request_key LIKE ? OR request_key LIKE ? OR kind='signal_assessment' THEN 0 "
                "WHEN request_key LIKE ? THEN 2 ELSE 1 END, "
                "created_at ASC, rowid ASC LIMIT 1",
                (FORMAL_KEY_PREFIX + "%", STRATEGY_ASSESSMENT_KEY_PREFIX + "%", RESEARCH_KEY_PREFIX + "%"),
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            job_id = row[0]
            conn.execute(
                "UPDATE jobs SET state='running', started_at=? WHERE id=? AND state='queued'",
                (now(), job_id),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._row_to_dict(updated)

    def append_progress(self, job_id: str, messages: list[dict[str, Any]]) -> None:
        if not messages:
            return
        with self.transaction(job_id) as data:
            current = data.get("progress") or []
            current.extend(messages)
            data["progress"] = current

    def mark_cancel_requested(self, job_id: str) -> bool:
        """Set cancel intent. Returns True if job was active (queued/running).

        queued jobs are not owned by any worker yet, so they go straight to the
        cancelled terminal state (a 'cancelling' queued job would otherwise
        never be claimed by next_queued and get stuck). running jobs transition
        to 'cancelling' and wait for the worker to observe the cancel_event.
        """
        with self.transaction(job_id) as data:
            if data["state"] == "queued":
                data["state"] = "cancelled"
                data["error"] = "任务已取消"
                data["finished_at"] = now()
                return True
            if data["state"] == "running":
                data["state"] = "cancelling"
                return True
        return False

    def recover_interrupted(self) -> int:
        """On startup, mark any active job interrupted (its worker is gone)."""
        count = 0
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                f"SELECT id FROM jobs WHERE state IN ({','.join('?' * len(ACTIVE))}) "
                "AND (state<>'queued' OR (request_key NOT LIKE ? AND request_key NOT LIKE ?))",
                (*ACTIVE, RESEARCH_KEY_PREFIX + "%", STRATEGY_ASSESSMENT_KEY_PREFIX + "%"),
            ).fetchall()
            for (job_id,) in rows:
                conn.execute(
                    "UPDATE jobs SET state='interrupted', error=?, finished_at=? WHERE id=?",
                    ("服务重启, 任务被中断, 可重新运行", now(), job_id),
                )
                count += 1
            conn.commit()
        return count

    def result_path(self, job_id: str) -> Path:
        return self.results_dir / f"{job_id}.json.gz"

    def signal_detail_path(self, job_id: str) -> Path:
        return self.results_dir / f"{job_id}.signal-events.parquet"

    def write_result(self, job_id: str, result: dict[str, Any]) -> str:
        import gzip

        path = self.result_path(job_id)
        tmp = path.with_suffix(".json.gz.tmp")
        payload = json.dumps(result, ensure_ascii=False, default=str).encode("utf-8")
        with gzip.open(tmp, "wb") as fh:
            fh.write(payload)
        tmp.replace(path)
        return f"results/{job_id}.json.gz"

    def read_result(self, job_id: str) -> dict[str, Any] | None:
        import gzip

        job = self.get(job_id)
        if not job or not job.get("result_path"):
            return None
        path = self.root / job["result_path"]
        if not path.exists():
            return None
        try:
            with gzip.open(path, "rb") as fh:
                return json.loads(fh.read().decode("utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None

    def delete(self, job_id: str) -> bool:
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            deleted = cur.rowcount > 0
            conn.commit()
        if deleted:
            path = self.result_path(job_id)
            if path.exists():
                path.unlink(missing_ok=True)
            self.signal_detail_path(job_id).unlink(missing_ok=True)
        return deleted

    def cleanup(self) -> int:
        """Drop jobs beyond max_jobs or older than max_age_days; return removed count."""
        cutoff = (datetime.now(UTC) - timedelta(days=self.max_age_days)).isoformat()
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = [r[0] for r in conn.execute(
                "SELECT id FROM jobs WHERE created_at < ? AND request_key NOT LIKE ? AND request_key NOT LIKE ?",
                (cutoff, RESEARCH_KEY_PREFIX + "%", STRATEGY_ASSESSMENT_KEY_PREFIX + "%"),
            ).fetchall()]
            rows = conn.execute(
                "SELECT id FROM jobs WHERE request_key NOT LIKE ? AND request_key NOT LIKE ? ORDER BY created_at DESC",
                (RESEARCH_KEY_PREFIX + "%", STRATEGY_ASSESSMENT_KEY_PREFIX + "%"),
            ).fetchall()
            excess = [r[0] for r in rows[self.max_jobs:]]
            remove = set(old) | set(excess)
            for job_id in remove:
                conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            conn.commit()
        for job_id in remove:
            self.result_path(job_id).unlink(missing_ok=True)
        return len(remove)

    def pending_count(self) -> int:
        with self.connection() as conn:
            return conn.execute("SELECT count(*) FROM jobs WHERE state='queued'").fetchone()[0]
