"""Persistent job store for the unified async backtest queue.

Mirrors the transactional discipline of engine_jobs.JobStore (WAL, short
connections, IMMEDIATE transactions) but is purpose-built for the three
backtest task kinds: strategy / robust_optimize / walkforward.

One row per submitted job. Full results live in gzip files under results/;
the DB row keeps only a relative result_path plus metadata and progress.
"""
from __future__ import annotations

import json
from hashlib import sha256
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
AGENT_RESEARCH_KIND = "agent_research"
MCP_RESEARCH_KIND = "mcp_research"
PANEL_RESEARCH_SUBJECT = "panel-admin-research"
SIGNAL_JOB_KINDS = ("signal_assessment", "signal_scan")
KINDS = ("strategy", "robust_optimize", "walkforward")
TERMINAL = frozenset({"succeeded", "failed", "cancelled", "interrupted"})
ACTIVE = frozenset({"queued", "running", "cancelling"})

DEFAULT_MAX_JOBS = 200
DEFAULT_MAX_AGE_DAYS = 90


class BacktestJobError(RuntimeError):
    def __init__(self, code: str, message: str, *, missing: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.code = code
        # Concrete, caller-verifiable gaps behind an admission refusal. Without
        # them an external client only sees a bare code and has to guess.
        self.missing = tuple(missing)


def now() -> str:
    return datetime.now(UTC).isoformat()


def config_window(config: dict[str, Any]) -> tuple[str, str]:
    """任务实际回测区间。

    策略任务直接写 ``start``/``end``；信号初检与扫参没有这两个字段，冻结基准
    把交易日序列放在 ``baseline.calendar``，取首尾即区间。MCP 研究回测任务的
    config 是计划包装层，真实请求在 ``request`` 里。
    """
    request = config.get("request")
    if isinstance(request, dict) and request.get("start") and request.get("end"):
        return str(request["start"]), str(request["end"])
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
            conn.execute(
                "CREATE TABLE IF NOT EXISTS agent_research_plans ("
                "id TEXT PRIMARY KEY, subject TEXT NOT NULL, snapshot TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS research_cancel_audit ("
                "job_id TEXT NOT NULL, actor TEXT NOT NULL, subject TEXT NOT NULL, "
                "created_at TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS expired_research_keys (request_key TEXT PRIMARY KEY)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS research_factor_windows ("
                "job_id TEXT PRIMARY KEY, subject TEXT NOT NULL, series TEXT NOT NULL, "
                "start TEXT NOT NULL, end TEXT NOT NULL, holdout_start TEXT, holdout_end TEXT, "
                "revealed INTEGER NOT NULL DEFAULT 0)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_factor_series ON research_factor_windows(subject, series)")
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

        if data["kind"] == AGENT_RESEARCH_KIND:
            if data["state"] == "succeeded" and data.get("result_path"):
                conn.execute("UPDATE research_factor_windows SET revealed=1 WHERE job_id=?", (data["id"],))
            elif data["state"] not in ACTIVE:
                conn.execute("DELETE FROM research_factor_windows WHERE job_id=? AND revealed=0", (data["id"],))

    @staticmethod
    def _check_factor_window(conn, subject, window):
        # Any reported training or exploration can expose this holdout. While
        # active, also prevent the reverse overlap (a new task exposing it).
        blocked = conn.execute(
            "SELECT 1 FROM research_factor_windows w LEFT JOIN jobs j ON w.job_id=j.id "
            "WHERE w.subject=? AND w.series=? AND ("
            "(w.start<=? AND w.end>=? AND (w.revealed=1 OR j.state IN ('queued','running','cancelling'))) "
            "OR (w.holdout_start<=? AND w.holdout_end>=? AND j.state IN ('queued','running','cancelling'))) LIMIT 1",
            (subject, window["series"], window["holdout_end"], window["holdout_start"], window["end"], window["start"]),
        ).fetchone()
        if blocked:
            raise BacktestJobError("RESEARCH_HOLDOUT_REUSE", "同系列留出与已揭示或执行中的研究区间重叠")

    def create(
        self,
        *,
        request_key: str,
        kind: str,
        config: dict[str, Any],
        data_revisions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Create a queued job. Returns existing row if request_key already present (idempotent)."""
        if kind not in (*KINDS, MCP_RESEARCH_KIND):
            raise BacktestJobError("BAD_KIND", f"未知任务类型: {kind}")
        return self._create(request_key, kind, config, data_revisions)

    def submit_research(
        self, *, subject: str, idempotency_key: str, plan_fingerprint: str,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        """Internal admission for a server-verified plan, not a public submit path."""
        if not subject.strip() or not idempotency_key.strip() or not plan_fingerprint.strip():
            raise ValueError("Research subject, idempotency key and plan fingerprint are required")
        key = self.research_request_key(subject, idempotency_key)
        snapshot = {"subject": subject, "plan_fingerprint": plan_fingerprint, "request": config}
        return self._create(key, AGENT_RESEARCH_KIND, snapshot, None, strict_replay=True)

    @staticmethod
    def research_request_key(subject: str, idempotency_key: str) -> str:
        identity = json.dumps([subject, idempotency_key], separators=(",", ":"))
        return "agent-research:" + sha256(identity.encode()).hexdigest()

    def save_research_plan(self, subject: str, snapshot: dict[str, Any]) -> str:
        plan_id = uuid.uuid4().hex
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            window = (snapshot.get("execution_payload") or {}).get("factor_series_window")
            if window:
                self._check_factor_window(conn, subject, window)
            conn.execute(
                "INSERT INTO agent_research_plans (id, subject, snapshot) VALUES (?, ?, ?)",
                (plan_id, subject, json.dumps(snapshot, allow_nan=False)),
            )
            conn.commit()
        return plan_id

    def get_research_plan(self, subject: str, plan_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT snapshot FROM agent_research_plans WHERE id=? AND subject=?",
                (plan_id, subject),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def _create(
        self, request_key: str, kind: str, config: dict[str, Any],
        data_revisions: dict[str, str] | None, *, strict_replay: bool = False,
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:20]
        created = now()
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM jobs WHERE request_key=?", (request_key,)
            ).fetchone()
            if existing is not None:
                row = self._row_to_dict(existing)
                conn.rollback()
                if strict_replay and (
                    row["kind"] != kind
                    or json.dumps(row["config"], sort_keys=True) != json.dumps(config, sort_keys=True)
                ):
                    raise BacktestJobError("IDEMPOTENCY_CONFLICT", "幂等键已用于不同的研究计划")
                return row
            if strict_replay and self._research_key_expired(conn, request_key):
                raise BacktestJobError("RESEARCH_TASK_EXPIRED", "该幂等键对应的研究任务已过保留期")
            if strict_replay:
                window = (config["request"].get("execution_payload") or {}).get("factor_series_window")
                if window:
                    self._check_factor_window(conn, config["subject"], window)
                    conn.execute(
                        "INSERT INTO research_factor_windows (job_id,subject,series,start,end,holdout_start,holdout_end) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (job_id, config["subject"], *(window[k] for k in ("series", "start", "end", "holdout_start", "holdout_end"))),
                    )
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

    @staticmethod
    def _research_key_expired(conn: sqlite3.Connection, request_key: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM expired_research_keys WHERE request_key=?", (request_key,),
        ).fetchone() is not None

    def research_key_expired(self, request_key: str) -> bool:
        with self.connection() as conn:
            return self._research_key_expired(conn, request_key)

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
        clauses: list[str] = ["kind<>?", "kind<>?"]
        params: list[Any] = [AGENT_RESEARCH_KIND, MCP_RESEARCH_KIND]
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
        include_agent_research: bool = False,
        research_subject: str | None = None,
        research_source: str | None = None,
        research_category: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """分页查询，返回 (当前页任务, 过滤后总数)。

        名称搜索已下推到 SQL；只有日期区间需要读 config 的 start/end，仍退化
        为全量取回后 Python 过滤再切片。
        """
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        clauses: list[str] = []
        params: list[Any] = []
        # 页面「策略回测」tab 与 MCP 研究回测同表展示（标注来源），其余场景默认隐藏
        # 研究任务；显式 kind=mcp_research 也允许查看。
        mcp_listed = kind in ("strategy", MCP_RESEARCH_KIND)
        if not include_agent_research:
            hidden = (AGENT_RESEARCH_KIND,) if mcp_listed else (AGENT_RESEARCH_KIND, MCP_RESEARCH_KIND)
            clauses.append("kind NOT IN (%s)" % ",".join("?" for _ in hidden))
            params.extend(hidden)
        if research_source is not None:
            operator = "=" if research_source == "panel" else "<>"
            clauses.append(f"kind=? AND json_extract(config, '$.subject'){operator}?")
            params.extend((AGENT_RESEARCH_KIND, PANEL_RESEARCH_SUBJECT))
        if research_category is not None:
            operator = "IS NOT NULL" if research_category == "strategy" else "IS NULL"
            clauses.append(f"kind=? AND json_extract(config, '$.request.request.strategy_id') {operator}")
            params.append(AGENT_RESEARCH_KIND)
        if research_subject is not None:
            clauses.append("kind=? AND json_extract(config, '$.subject')=?")
            params.extend((AGENT_RESEARCH_KIND, research_subject))
        if kind == "strategy":
            clauses.append("kind IN (?,?)")
            params.extend(("strategy", MCP_RESEARCH_KIND))
        elif kind:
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

    def list_research_page(
        self, *, subject: str, offset: int = 0, limit: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        """按 subject 分页列出外部研究任务（旧快照研究与新回测研究）。"""
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        where = "WHERE kind IN (?,?) AND json_extract(config, '$.subject')=?"
        params: tuple[Any, ...] = (AGENT_RESEARCH_KIND, MCP_RESEARCH_KIND, subject)
        with self.connection() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM jobs {where}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT * FROM jobs {where} ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows], total

    def next_queued(self, *, research_enabled: bool = False) -> dict[str, Any] | None:
        """Atomically claim the oldest queued job (mark running) for the single owner."""
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM jobs WHERE state='queued' AND (? OR kind<>?) "
                "ORDER BY CASE WHEN request_key LIKE ? OR request_key LIKE ? OR kind='signal_assessment' THEN 0 "
                "WHEN request_key LIKE ? THEN 2 ELSE 1 END, "
                "created_at ASC, rowid ASC LIMIT 1",
                (research_enabled, AGENT_RESEARCH_KIND, FORMAL_KEY_PREFIX + "%",
                 STRATEGY_ASSESSMENT_KEY_PREFIX + "%", RESEARCH_KEY_PREFIX + "%"),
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
            return self._request_cancel(data)

    @staticmethod
    def _request_cancel(data: dict[str, Any]) -> bool:
        if data["state"] == "queued":
            data.update(state="cancelled", error="任务已取消", finished_at=now())
            return True
        if data["state"] == "running":
            data["state"] = "cancelling"
            return True
        return False

    def cancel_research_as_admin(self, job_id: str) -> bool:
        # This deployment has one authenticated panel administrator. Never store the session token.
        return self._cancel_research(job_id, actor="panel-admin", owner=None, kinds=(AGENT_RESEARCH_KIND,))

    def cancel_research_as_owner(self, job_id: str, subject: str) -> bool:
        return self._cancel_research(
            job_id, actor=subject, owner=subject, kinds=(AGENT_RESEARCH_KIND, MCP_RESEARCH_KIND),
        )

    def _cancel_research(
        self, job_id: str, *, actor: str, owner: str | None, kinds: tuple[str, ...] = (AGENT_RESEARCH_KIND,),
    ) -> bool:
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"SELECT * FROM jobs WHERE id=? AND kind IN ({','.join('?' * len(kinds))})",
                (job_id, *kinds),
            ).fetchone()
            if row is None:
                raise BacktestJobError("NOT_FOUND", "研究任务不存在")
            data = self._row_to_dict(row)
            if owner is not None and data["config"]["subject"] != owner:
                raise BacktestJobError("NOT_FOUND", "研究任务不存在")
            if not self._request_cancel(data):
                return False
            self._update(conn, data)
            conn.execute(
                "INSERT INTO research_cancel_audit (job_id, actor, subject, created_at) VALUES (?, ?, ?, ?)",
                (job_id, actor, data["config"]["subject"], now()),
            )
            conn.commit()
            return True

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
                conn.execute("DELETE FROM research_factor_windows WHERE job_id=? AND revealed=0", (job_id,))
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
            conn.execute("DELETE FROM research_factor_windows WHERE job_id=? AND revealed=0", (job_id,))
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
                "SELECT id FROM jobs WHERE created_at < ? AND request_key NOT LIKE ? AND request_key NOT LIKE ? "
                "AND NOT (kind=? AND state IN ('queued','running','cancelling'))",
                (cutoff, RESEARCH_KEY_PREFIX + "%", STRATEGY_ASSESSMENT_KEY_PREFIX + "%", AGENT_RESEARCH_KIND),
            ).fetchall()]
            rows = conn.execute(
                "SELECT id FROM jobs WHERE request_key NOT LIKE ? AND request_key NOT LIKE ? "
                "AND NOT (kind=? AND state IN ('queued','running','cancelling')) ORDER BY created_at DESC, rowid DESC",
                (RESEARCH_KEY_PREFIX + "%", STRATEGY_ASSESSMENT_KEY_PREFIX + "%", AGENT_RESEARCH_KIND),
            ).fetchall()
            excess = [r[0] for r in rows[self.max_jobs:]]
            remove = set(old) | set(excess)
            for job_id in remove:
                conn.execute(
                    "INSERT OR IGNORE INTO expired_research_keys SELECT request_key FROM jobs WHERE id=? AND kind=?",
                    (job_id, AGENT_RESEARCH_KIND),
                )
                conn.execute("DELETE FROM research_factor_windows WHERE job_id=? AND revealed=0", (job_id,))
                conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            conn.commit()
        for job_id in remove:
            self.result_path(job_id).unlink(missing_ok=True)
        return len(remove)

    def pending_count(self) -> int:
        with self.connection() as conn:
            return conn.execute("SELECT count(*) FROM jobs WHERE state='queued'").fetchone()[0]
