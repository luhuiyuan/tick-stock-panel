"""Persistent job store for the unified async backtest queue.

Mirrors the transactional discipline of engine_jobs.JobStore (WAL, short
connections, IMMEDIATE transactions) but is purpose-built for the three
backtest task kinds: strategy / robust_optimize / walkforward.

One row per submitted job. Full results live in gzip files under results/;
the DB row keeps only a relative result_path plus metadata and progress.
"""
from __future__ import annotations

import json
import logging
from hashlib import sha256
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from app.backtest.metrics_schema import SUMMARY_KEYS as STRATEGY_METRIC_KEYS

logger = logging.getLogger(__name__)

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
# 策略研究租约: 空档期内无动作超过该时长自动释放, 允许其他研究方接手。
RESEARCH_LEASE_MINUTES = 30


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


def job_request_params(config: dict[str, Any]) -> dict[str, Any] | None:
    """任务请求里显式覆盖的参数；None 表示使用策略默认参数（基线）。"""
    request = config.get("request")
    source = request if isinstance(request, dict) else config
    params = source.get("params")
    if not isinstance(params, dict) or not params:
        return None
    return dict(params)


def job_request_overrides(config: dict[str, Any]) -> dict[str, Any] | None:
    request = config.get("request")
    source = request if isinstance(request, dict) else config
    overrides = source.get("overrides")
    if not isinstance(overrides, dict) or not overrides:
        return None
    return dict(overrides)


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
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("BEGIN IMMEDIATE")
            # 不做旧结构兼容：结构不匹配时直接重建空表（部署时另行清库）。
            job_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
            if job_cols and "retry_count" not in job_cols:
                conn.execute("DROP TABLE IF EXISTS jobs")
                conn.execute("DROP TABLE IF EXISTS agent_research_plans")
            for table in (
                "worker_tasks", "performance_current", "performance_strategy_checks",
                "performance_formal_checks", "performance_signal_checks", "performance_signal_retries",
                "performance_signal_baseline", "performance_candidates", "performance_approvals",
                "performance_attempts", "strategy_locks", "strategy_research_leases",
                "research_factor_windows", "research_cancel_audit", "expired_research_keys",
                "research_batches",
            ):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            version_cols = {r[1] for r in conn.execute("PRAGMA table_info(performance_versions)").fetchall()}
            if version_cols and "is_current" not in version_cols:
                conn.execute("DROP TABLE IF EXISTS performance_versions")
            plan_cols = {r[1] for r in conn.execute("PRAGMA table_info(performance_plans)").fetchall()}
            if plan_cols and "state" not in plan_cols:
                conn.execute("DROP TABLE IF EXISTS performance_plans")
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
                "duration_ms INTEGER, "
                "dispatch TEXT NOT NULL DEFAULT 'local', "
                "worker_id TEXT, "
                "worker_lease_until TEXT, "
                "worker_heartbeat_at TEXT, "
                "worker_data_revision TEXT, "
                "retry_count INTEGER NOT NULL DEFAULT 0, "
                "research_window TEXT, "
                "research_window_revealed INTEGER NOT NULL DEFAULT 0, "
                "reupload_requested_at TEXT, "
                "reupload_error TEXT"
                ")"
            )
            job_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
            if "reupload_requested_at" not in job_cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN reupload_requested_at TEXT")
            if "reupload_error" not in job_cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN reupload_error TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_dispatch_state "
                "ON jobs(dispatch, state, created_at)"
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
            # 策略级研究：人工锁字段与当前租约字段合并为一行。
            conn.execute(
                "CREATE TABLE IF NOT EXISTS strategy_research ("
                "strategy_id TEXT PRIMARY KEY, "
                "lock_reason TEXT NOT NULL DEFAULT '', "
                "locked_by TEXT NOT NULL DEFAULT '', "
                "locked_at TEXT, "
                "lease_subject TEXT, "
                "client TEXT, "
                "lease_state TEXT, "
                "acquired_at TEXT, "
                "last_active_at TEXT, "
                "expires_at TEXT, "
                "last_job_id TEXT, "
                "released_at TEXT, "
                "release_reason TEXT"
                ")"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_strategy "
                "ON jobs(json_extract(config,'$.strategy_id'), kind, state)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS worker_nodes ("
                "id TEXT PRIMARY KEY, "
                "name TEXT NOT NULL, "
                "token_hash TEXT NOT NULL UNIQUE, "
                "status TEXT NOT NULL DEFAULT 'pending', "
                "last_seen_at TEXT, "
                "app_version TEXT, "
                "protocol_version TEXT, "
                "platform TEXT, "
                "data_revision TEXT, "
                "created_at TEXT NOT NULL, "
                "approved_at TEXT, "
                "activity TEXT, "
                "activity_progress TEXT, "
                "machine_key TEXT, "
                "instance_id TEXT"
                ")"
            )
            node_cols = {r[1] for r in conn.execute("PRAGMA table_info(worker_nodes)").fetchall()}
            if "activity" not in node_cols:
                conn.execute("ALTER TABLE worker_nodes ADD COLUMN activity TEXT")
            if "activity_progress" not in node_cols:
                conn.execute("ALTER TABLE worker_nodes ADD COLUMN activity_progress TEXT")
            if "machine_key" not in node_cols:
                conn.execute("ALTER TABLE worker_nodes ADD COLUMN machine_key TEXT")
            if "instance_id" not in node_cols:
                conn.execute("ALTER TABLE worker_nodes ADD COLUMN instance_id TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_worker_nodes_status ON worker_nodes(status)"
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_worker_nodes_machine_key "
                "ON worker_nodes(machine_key) WHERE machine_key IS NOT NULL"
            )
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
            "dispatch", "worker_id", "worker_lease_until", "worker_heartbeat_at",
            "worker_data_revision", "retry_count", "research_window", "research_window_revealed",
            "reupload_requested_at", "reupload_error",
        )
        d = dict(zip(keys, row))
        for field in ("config", "progress", "metrics", "data_revisions", "research_window"):
            raw = d.get(field)
            if isinstance(raw, (bytes, str)):
                try:
                    d[field] = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    d[field] = None if field != "progress" else []
            else:
                d[field] = raw
        return d

    def _update(self, conn: sqlite3.Connection, data: dict[str, Any]) -> None:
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
                conn.execute("UPDATE jobs SET research_window_revealed=1 WHERE id=?", (data["id"],))
                row = conn.execute(
                    "SELECT json_extract(config,'$.subject'), research_window FROM jobs WHERE id=?", (data["id"],)
                ).fetchone()
                if row is not None:
                    self._save_revealed_window(row[0], data["id"], row[1])
            elif data["state"] not in ACTIVE:
                conn.execute(
                    "UPDATE jobs SET research_window=NULL, research_window_revealed=0 "
                    "WHERE id=? AND research_window_revealed=0",
                    (data["id"],),
                )

    def _revealed_windows_path(self) -> Path:
        return self.root / "revealed_factor_windows.json"

    def _load_revealed_windows(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self._revealed_windows_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return data if isinstance(data, list) else []

    def _save_revealed_window(self, subject: str, job_id: str, window_json: str | None) -> None:
        if not window_json:
            return
        try:
            window = json.loads(window_json)
        except ValueError:
            return
        items = self._load_revealed_windows()
        if any(item.get("job_id") == job_id for item in items):
            return
        items.append({"job_id": job_id, "subject": subject, **{
            k: window.get(k) for k in ("series", "start", "end", "holdout_start", "holdout_end")
        }})
        from app.services.fs_utils import atomic_write_text

        atomic_write_text(self._revealed_windows_path(), json.dumps(items, ensure_ascii=False))

    def _check_factor_window(self, conn, subject, window):
        # 执行中的研究窗口同时拦截双向重叠；已揭示的窗口只拦截新的留出区间。
        active = conn.execute(
            "SELECT 1 FROM jobs WHERE json_extract(config,'$.subject')=? AND research_window IS NOT NULL "
            "AND state IN ('queued','running','cancelling') "
            "AND json_extract(research_window,'$.series')=? AND ("
            "(json_extract(research_window,'$.start')<=? AND json_extract(research_window,'$.end')>=?) "
            "OR (json_extract(research_window,'$.holdout_start')<=? AND json_extract(research_window,'$.holdout_end')>=?)) LIMIT 1",
            (subject, window["series"], window["holdout_end"], window["holdout_start"], window["end"], window["start"]),
        ).fetchone()
        blocked = active is not None or any(
            item.get("subject") == subject and item.get("series") == window["series"]
            and str(item.get("start") or "") <= str(window["holdout_end"])
            and str(item.get("end") or "") >= str(window["holdout_start"])
            for item in self._load_revealed_windows()
        )
        if blocked:
            raise BacktestJobError("RESEARCH_HOLDOUT_REUSE", "同系列留出与已揭示或执行中的研究区间重叠")

    def create(
        self,
        *,
        request_key: str,
        kind: str,
        config: dict[str, Any],
        data_revisions: dict[str, str] | None = None,
        lease: dict[str, str] | None = None,
        dispatch: str | None = None,
    ) -> dict[str, Any]:
        """Create a queued job. Returns existing row if request_key already present (idempotent)."""
        if kind not in (*KINDS, MCP_RESEARCH_KIND):
            raise BacktestJobError("BAD_KIND", f"未知任务类型: {kind}")
        if dispatch is None:
            from app.services.remote_dispatch import dispatch_for_job

            dispatch = dispatch_for_job(kind, config)
        if dispatch not in ("local", "remote"):
            raise BacktestJobError("BAD_DISPATCH", f"未知执行位置: {dispatch}")
        return self._create(
            request_key, kind, config, data_revisions, lease=lease, dispatch=dispatch,
        )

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
        lease: dict[str, str] | None = None,
        dispatch: str = "local",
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
            window_json = None
            if strict_replay:
                window = (config["request"].get("execution_payload") or {}).get("factor_series_window")
                if window:
                    self._check_factor_window(conn, config["subject"], window)
                    window_json = json.dumps({
                        k: window[k] for k in ("series", "start", "end", "holdout_start", "holdout_end")
                    }, ensure_ascii=False)
            if lease is not None:
                self._check_strategy_lease(conn, lease["strategy_id"], lease["subject"], lease["client"], created)
            conn.execute(
                "INSERT INTO jobs (id, request_key, kind, state, config, progress, "
                "data_revisions, created_at, dispatch, research_window) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id, request_key, kind, "queued",
                    json.dumps(config, ensure_ascii=False, default=str),
                    "[]",
                    json.dumps(data_revisions or {}, ensure_ascii=False),
                    created, dispatch, window_json,
                ),
            )
            if lease is not None:
                self._write_strategy_lease(conn, lease["strategy_id"], lease["subject"], lease["client"], created, job_id)
            conn.commit()
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._row_to_dict(row)

    # ---------- 策略研究锁（租约）与人工锁 ----------

    @staticmethod
    def _lease_active(lease: dict[str, Any], at: str) -> bool:
        return lease.get("state") == "active" and str(lease.get("expires_at") or "") > at

    def _check_strategy_lease(
        self, conn: sqlite3.Connection, strategy_id: str, subject: str, client: str, at: str,
    ) -> None:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM strategy_research WHERE strategy_id=?", (strategy_id,),
        ).fetchone()
        if row is None:
            return
        if row["locked_at"] is not None:
            reason = str(row["lock_reason"] or "").strip()
            raise BacktestJobError(
                "STRATEGY_LOCKED",
                f"策略已被人工锁定（原因：{reason or '未填写'}），禁止发起新的 MCP 研究；请联系管理员在面板解锁",
            )
        lease = self._lease_view(row)
        if not self._lease_active(lease, at):
            return
        if lease["subject"] == subject and lease["client"] == client:
            return
        current = conn.execute(
            "SELECT id, state FROM jobs WHERE kind=? AND state IN ('queued','running','cancelling') "
            "AND json_extract(config,'$.strategy_id')=? ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (MCP_RESEARCH_KIND, strategy_id),
        ).fetchone()
        detail = f"，当前任务 {current['id']} 状态 {current['state']}" if current is not None else ""
        raise BacktestJobError(
            "STRATEGY_BUSY",
            f"策略正在被 {lease['client']} 研究{detail}，租约到期时间 {lease['expires_at']}；"
            "请等待其释放或租约过期后再提交，不要并发抢占同一策略",
        )

    @staticmethod
    def _lease_view(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        data = dict(row)
        return {
            "state": data.get("lease_state"),
            "subject": data.get("lease_subject"),
            "client": data.get("client"),
            "acquired_at": data.get("acquired_at"),
            "last_active_at": data.get("last_active_at"),
            "expires_at": data.get("expires_at"),
            "last_job_id": data.get("last_job_id"),
            "released_at": data.get("released_at"),
            "release_reason": data.get("release_reason"),
        }

    @staticmethod
    def _write_strategy_lease(
        conn: sqlite3.Connection, strategy_id: str, subject: str, client: str,
        at: str, job_id: str,
    ) -> None:
        conn.row_factory = sqlite3.Row
        expires = (datetime.fromisoformat(at) + timedelta(minutes=RESEARCH_LEASE_MINUTES)).isoformat()
        row = conn.execute(
            "SELECT * FROM strategy_research WHERE strategy_id=?", (strategy_id,),
        ).fetchone()
        if row is not None:
            lease = BacktestJobStore._lease_view(row)
            if (lease["state"] == "active" and str(lease["expires_at"] or "") > at
                    and lease["subject"] == subject and lease["client"] == client):
                conn.execute(
                    "UPDATE strategy_research SET last_active_at=?, expires_at=?, last_job_id=? "
                    "WHERE strategy_id=?",
                    (at, expires, job_id, strategy_id),
                )
                return
        conn.execute(
            "INSERT INTO strategy_research (strategy_id, lease_subject, client, lease_state, acquired_at, "
            "last_active_at, expires_at, last_job_id, released_at, release_reason) "
            "VALUES (?,?,?,'active',?,?,?,?,NULL,NULL) "
            "ON CONFLICT(strategy_id) DO UPDATE SET lease_subject=excluded.lease_subject, "
            "client=excluded.client, lease_state='active', acquired_at=excluded.acquired_at, "
            "last_active_at=excluded.last_active_at, expires_at=excluded.expires_at, "
            "last_job_id=excluded.last_job_id, released_at=NULL, release_reason=NULL",
            (strategy_id, subject, client, at, at, expires, job_id),
        )

    def touch_strategy_lease(self, strategy_id: str, subject: str, client: str) -> bool:
        """持有者自己的有效活动续期；租约已过期或不属于自己时不续。"""
        at = now()
        expires = (datetime.now(UTC) + timedelta(minutes=RESEARCH_LEASE_MINUTES)).isoformat()
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM strategy_research WHERE strategy_id=?", (strategy_id,),
            ).fetchone()
            if row is not None:
                lease = self._lease_view(row)
                if (self._lease_active(lease, at) and lease["subject"] == subject
                        and lease["client"] == client):
                    conn.execute(
                        "UPDATE strategy_research SET last_active_at=?, expires_at=? WHERE strategy_id=?",
                        (at, expires, strategy_id),
                    )
                    conn.commit()
                    return True
            conn.rollback()
            return False

    def release_strategy_lease(self, strategy_id: str, subject: str, client: str) -> dict[str, Any]:
        """显式释放：仅持有者本人可释放；非持有者返回当前持有信息而不是报错。"""
        at = now()
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM strategy_research WHERE strategy_id=?", (strategy_id,),
            ).fetchone()
            if row is None or row["lease_state"] is None:
                conn.rollback()
                return {"released": False, "holder_client": None, "holder_state": None, "expires_at": None}
            lease = self._lease_view(row)
            if self._lease_active(lease, at) and lease["subject"] == subject and lease["client"] == client:
                conn.execute(
                    "UPDATE strategy_research SET lease_state='released', released_at=?, "
                    "release_reason='released' WHERE strategy_id=?",
                    (at, strategy_id),
                )
                conn.commit()
                return {"released": True, "holder_client": client, "holder_state": "released", "expires_at": None}
            conn.rollback()
            holder_state = "active" if self._lease_active(lease, at) else (
                "expired" if lease["state"] == "active" else "released")
            return {
                "released": False,
                "holder_client": lease["client"] if holder_state == "active" else None,
                "holder_state": holder_state,
                "expires_at": lease["expires_at"] if holder_state == "active" else None,
            }

    def get_strategy_lock(self, strategy_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM strategy_research WHERE strategy_id=? AND locked_at IS NOT NULL",
                (strategy_id,),
            ).fetchone()
        if row is None:
            return None
        return {"strategy_id": row["strategy_id"], "reason": row["lock_reason"],
                "locked_by": row["locked_by"], "locked_at": row["locked_at"]}

    def lock_strategy(self, strategy_id: str, *, reason: str, locked_by: str) -> dict[str, Any]:
        at = now()
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM strategy_research WHERE strategy_id=?", (strategy_id,),
            ).fetchone()
            if existing is not None and existing["locked_at"] is not None:
                conn.rollback()
                raise BacktestJobError(
                    "ALREADY_LOCKED",
                    f"策略已处于人工锁定状态（原因：{existing['lock_reason'] or '未填写'}）",
                )
            conn.execute(
                "INSERT INTO strategy_research (strategy_id, lock_reason, locked_by, locked_at) VALUES (?,?,?,?) "
                "ON CONFLICT(strategy_id) DO UPDATE SET lock_reason=excluded.lock_reason, "
                "locked_by=excluded.locked_by, locked_at=excluded.locked_at",
                (strategy_id, reason, locked_by, at),
            )
            # 人工锁优先级最高：立即让当前研究租约失效，不取消已提交任务。
            conn.execute(
                "UPDATE strategy_research SET lease_state='released', released_at=?, "
                "release_reason='manual_lock' WHERE strategy_id=? AND lease_state='active'",
                (at, strategy_id),
            )
            conn.commit()
        return {"strategy_id": strategy_id, "reason": reason, "locked_by": locked_by, "locked_at": at}

    def unlock_strategy(self, strategy_id: str) -> bool:
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "UPDATE strategy_research SET lock_reason='', locked_by='', locked_at=NULL "
                "WHERE strategy_id=? AND locked_at IS NOT NULL",
                (strategy_id,),
            )
            conn.execute(
                "DELETE FROM strategy_research WHERE strategy_id=? AND lease_state IS NULL",
                (strategy_id,),
            )
            conn.commit()
        return cursor.rowcount > 0

    @staticmethod
    def _job_brief(row: sqlite3.Row, *, with_metrics: bool = False) -> dict[str, Any]:
        config_raw = row["config"]
        config = json.loads(config_raw) if isinstance(config_raw, (str, bytes)) else (config_raw or {})
        start, end = config_window(config if isinstance(config, dict) else {})
        brief: dict[str, Any] = {
            "job_id": row["id"],
            "state": row["state"],
            "start": start or None,
            "end": end or None,
            "params": job_request_params(config) if isinstance(config, dict) else None,
            "overrides": job_request_overrides(config) if isinstance(config, dict) else None,
            "created_at": row["created_at"],
        }
        if with_metrics:
            raw = row["metrics"]
            metrics = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            brief["metrics"] = {
                key: metrics[key] for key in STRATEGY_METRIC_KEYS
                if isinstance(metrics, dict) and isinstance(metrics.get(key), (int, float))
                and not isinstance(metrics.get(key), bool)
            } if isinstance(metrics, dict) else {}
            brief["finished_at"] = row["finished_at"]
        return brief

    def strategy_research_state(self, strategy_id: str) -> dict[str, Any]:
        at = now()
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM strategy_research WHERE strategy_id=?", (strategy_id,),
            ).fetchone()
            active_row = conn.execute(
                "SELECT id, state, config, metrics, created_at, finished_at FROM jobs "
                "WHERE kind=? AND state IN ('queued','running','cancelling') "
                "AND json_extract(config,'$.strategy_id')=? ORDER BY created_at ASC, rowid ASC LIMIT 1",
                (MCP_RESEARCH_KIND, strategy_id),
            ).fetchone()
            latest_row = conn.execute(
                "SELECT id, state, config, metrics, created_at, finished_at FROM jobs "
                "WHERE kind IN ('strategy',?) AND json_extract(config,'$.strategy_id')=? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (MCP_RESEARCH_KIND, strategy_id),
            ).fetchone()
        locked = row is not None and row["locked_at"] is not None
        lock = {"locked": locked}
        if locked:
            lock.update({"reason": row["lock_reason"], "locked_by": row["locked_by"],
                         "locked_at": row["locked_at"]})
        lease: dict[str, Any] | None = None
        lease_state = "none"
        if row is not None and row["lease_state"] is not None:
            view = self._lease_view(row)
            if view["state"] == "active":
                lease_state = "active" if view["expires_at"] > at else "expired"
            else:
                lease_state = "released"
            remaining = 0
            if lease_state == "active":
                remaining = max(0, int((datetime.fromisoformat(view["expires_at"])
                                        - datetime.fromisoformat(at)).total_seconds()))
            lease = {
                "state": lease_state,
                "subject": view["subject"],
                "client": view["client"],
                "acquired_at": view["acquired_at"],
                "last_active_at": view["last_active_at"],
                "expires_at": view["expires_at"],
                "remaining_seconds": remaining,
                "last_job_id": view["last_job_id"],
                "released_at": view["released_at"],
                "release_reason": view["release_reason"],
            }
        active_job = self._job_brief(active_row) if active_row is not None else None
        latest_job = self._job_brief(latest_row, with_metrics=True) if latest_row is not None else None
        if locked:
            state = "locked"
        elif lease_state == "active":
            if active_job is not None:
                state = "running" if active_job["state"] in ("running", "cancelling") else "queued"
            else:
                state = "studying"
        else:
            state = "idle"
        return {
            "strategy_id": strategy_id,
            "state": state,
            "lock": lock,
            "lease": lease,
            "active_job": active_job,
            "latest_job": latest_job,
        }

    def strategy_research_summaries(self, strategy_ids: list[str]) -> dict[str, dict[str, Any]]:
        """批量轻量状态（列表用）：不读任务详情，只查锁、租约与活跃任务。"""
        at = now()
        ids = list(dict.fromkeys(str(sid) for sid in strategy_ids))
        result: dict[str, dict[str, Any]] = {
            sid: {"state": "idle", "locked": False, "lock_reason": None, "client": None,
                  "expires_at": None, "last_active_at": None}
            for sid in ids
        }
        if not ids:
            return result
        marks = ",".join("?" * len(ids))
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            for row in conn.execute(
                f"SELECT * FROM strategy_research WHERE strategy_id IN ({marks})", ids,
            ):
                entry = result.get(row["strategy_id"])
                if entry is None:
                    continue
                if row["locked_at"] is not None:
                    entry.update({"state": "locked", "locked": True, "lock_reason": row["lock_reason"]})
                    continue
                lease = self._lease_view(row)
                if not self._lease_active(lease, at):
                    continue
                entry.update({
                    "client": lease["client"],
                    "expires_at": lease["expires_at"],
                    "last_active_at": lease["last_active_at"],
                    "state": "studying",
                })
            for row in conn.execute(
                f"SELECT json_extract(config,'$.strategy_id') sid, state FROM jobs "
                f"WHERE kind=? AND state IN ('queued','running','cancelling') "
                f"AND json_extract(config,'$.strategy_id') IN ({marks}) "
                "ORDER BY created_at ASC, rowid ASC",
                (MCP_RESEARCH_KIND, *ids),
            ):
                entry = result.get(row["sid"])
                if entry is None or entry["locked"]:
                    continue
                entry["state"] = "running" if row["state"] in ("running", "cancelling") else "queued"
        return result

    def studied_strategies(self, subject: str) -> set[str]:
        """该研究主体曾经发起过 MCP 研究的策略（用于跳过已研究策略）。"""
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT DISTINCT json_extract(config,'$.strategy_id') sid FROM jobs "
                "WHERE kind=? AND json_extract(config,'$.subject')=?",
                (MCP_RESEARCH_KIND, subject),
            ).fetchall()
        return {str(row["sid"]) for row in rows if row["sid"]}

    def list_strategy_backtests(
        self, strategy_id: str, *, status: str | None = None, source: str | None = None,
        only_better: bool = False, offset: int = 0, limit: int = 20,
    ) -> tuple[list[dict[str, Any]], int, int | None]:
        """按策略汇总页面回测与 MCP 研究的每一条任务（参数、区间、指标、相对同区间基线差值）。"""
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), 200))
        with self.connection() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, kind, state, config, error, metrics, created_at, started_at, finished_at, duration_ms "
                "FROM jobs WHERE kind IN ('strategy',?) AND json_extract(config,'$.strategy_id')=? "
                "ORDER BY created_at DESC, rowid DESC",
                (MCP_RESEARCH_KIND, strategy_id),
            ).fetchall()
        items: list[dict[str, Any]] = []
        baselines: dict[tuple[str, str], dict[str, float]] = {}
        for row in rows:
            config_raw = row["config"]
            config = json.loads(config_raw) if isinstance(config_raw, (str, bytes)) else (config_raw or {})
            config = config if isinstance(config, dict) else {}
            params = job_request_params(config)
            overrides = job_request_overrides(config)
            start, end = config_window(config)
            kind = row["kind"]
            if kind == MCP_RESEARCH_KIND:
                source_name = "mcp_baseline" if params is None else "mcp_candidate"
            else:
                source_name = "panel"
            metrics_raw = row["metrics"]
            metrics = json.loads(metrics_raw) if isinstance(metrics_raw, (str, bytes)) else (metrics_raw or {})
            clean = {
                key: metrics[key] for key in STRATEGY_METRIC_KEYS
                if isinstance(metrics, dict) and isinstance(metrics.get(key), (int, float))
                and not isinstance(metrics.get(key), bool)
            } if isinstance(metrics, dict) else {}
            is_baseline = params is None
            if row["state"] == "succeeded" and is_baseline and clean and start and end:
                baselines.setdefault((start, end), clean)
            items.append({
                "job_id": row["id"],
                "source": source_name,
                "kind": kind,
                "status": row["state"],
                "error": (str(row["error"])[:300] if row["error"] else None),
                "params": params,
                "overrides": overrides,
                "start": start or None,
                "end": end or None,
                "is_baseline": is_baseline,
                "metrics": clean,
                "created_at": row["created_at"],
                "started_at": row["started_at"],
                "finished_at": row["finished_at"],
                "duration_ms": row["duration_ms"],
            })
        for item in items:
            item["vs_baseline"] = None
            if item["is_baseline"] or not item["metrics"] or not item["start"] or not item["end"]:
                continue
            base = baselines.get((item["start"], item["end"]))
            if base is None:
                continue
            delta: dict[str, float] = {}
            for key in STRATEGY_METRIC_KEYS:
                current, base_value = item["metrics"].get(key), base.get(key)
                if isinstance(current, (int, float)) and isinstance(base_value, (int, float)):
                    delta[key] = round(float(current) - float(base_value), 6)
            item["vs_baseline"] = delta or None
        if status:
            items = [item for item in items if item["status"] == status]
        if source:
            items = [item for item in items if item["source"] == source]
        if only_better:
            items = [item for item in items if (item["vs_baseline"] or {}).get("sharpe", 0) > 0]
        total = len(items)
        page = items[offset:offset + limit]
        return page, total, (offset + limit if offset + limit < total else None)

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

    def _build_job_filters(
        self,
        *,
        kind: str | None = None,
        status: str | None = None,
        strategy: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        names: dict[str, str] | None = None,
        include_agent_research: bool = False,
        research_subject: str | None = None,
        research_source: str | None = None,
        research_category: str | None = None,
        worker_id: str | None = None,
    ) -> tuple[list[str], list[Any]]:
        """列表页与状态统计共用的 WHERE 条件（日期区间仍需按 config 在 Python 侧过滤）。"""
        clauses: list[str] = []
        params: list[Any] = []
        if worker_id is not None:
            clauses.append("worker_id=?")
            params.append(worker_id)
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
        return clauses, params

    def job_status_counts(
        self,
        *,
        kind: str | None = None,
        strategy: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        names: dict[str, str] | None = None,
        worker_id: str | None = None,
    ) -> dict[str, int]:
        """按当前列表筛选范围（不含状态筛选）统计各状态任务数。"""
        clauses, params = self._build_job_filters(
            kind=kind, strategy=strategy, names=names, worker_id=worker_id,
        )
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.connection() as conn:
            if not date_from and not date_to:
                rows = conn.execute(
                    f"SELECT state, COUNT(*) FROM jobs {where} GROUP BY state", params,
                ).fetchall()
                return {str(state): int(count) for state, count in rows}
            rows = conn.execute(f"SELECT * FROM jobs {where}", params).fetchall()
        counts: dict[str, int] = {}
        for row in rows:
            item = self._row_to_dict(row)
            if not self._in_date_range(item, date_from, date_to):
                continue
            state = str(item.get("state") or "")
            counts[state] = counts.get(state, 0) + 1
        return counts

    @staticmethod
    def _in_date_range(item: dict[str, Any], date_from: str | None, date_to: str | None) -> bool:
        if not date_from and not date_to:
            return True
        start, end = config_window(item.get("config") or {})
        if date_from and end and end < date_from:
            return False
        if date_to and start and start > date_to:
            return False
        return True

    def worker_executors_for_jobs(self, job_ids: list[str]) -> dict[str, dict[str, Any]]:
        """批量取任务对应的远程 worker 与节点信息（一次查询，避免 N+1）。"""
        ids = [job_id for job_id in job_ids if job_id]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT j.id, j.worker_id, j.started_at, j.worker_data_revision, "
                "n.id, n.name, n.platform, n.machine_key, n.status, n.last_seen_at "
                "FROM jobs j LEFT JOIN worker_nodes n ON n.id = j.worker_id "
                f"WHERE j.id IN ({placeholders}) AND j.worker_id IS NOT NULL",
                ids,
            ).fetchall()
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            result[row[0]] = {
                "worker_id": row[1],
                "claimed_at": row[2],
                "data_revision": row[3],
                "node": {
                    "id": row[4], "name": row[5], "platform": row[6],
                    "machine_key": row[7], "status": row[8], "last_seen_at": row[9],
                } if row[4] else None,
            }
        return result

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
        worker_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """分页查询，返回 (当前页任务, 过滤后总数)。

        名称搜索已下推到 SQL；只有日期区间需要读 config 的 start/end，仍退化
        为全量取回后 Python 过滤再切片。
        """
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        clauses, params = self._build_job_filters(
            kind=kind, status=status, strategy=strategy, names=names,
            include_agent_research=include_agent_research,
            research_subject=research_subject, research_source=research_source,
            research_category=research_category, worker_id=worker_id,
        )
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
            items = [i for i in items if self._in_date_range(i, date_from, date_to)]
        return items[offset:offset + limit], len(items)

    def list_research_page(
        self, *, subject: str, offset: int = 0, limit: int = 50, strategy_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """按 subject 分页列出外部研究任务（旧快照研究与单参数策略研究）。"""
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        where = "WHERE kind IN (?,?) AND json_extract(config, '$.subject')=?"
        params: list[Any] = [AGENT_RESEARCH_KIND, MCP_RESEARCH_KIND, subject]
        if strategy_id:
            where += " AND json_extract(config, '$.strategy_id')=?"
            params.append(strategy_id)
        with self.connection() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM jobs {where}", params).fetchone()[0])
            jobs = conn.execute(
                f"SELECT * FROM jobs {where} ORDER BY created_at DESC, rowid DESC", params,
            ).fetchall()
        items = [self._row_to_dict(r) for r in jobs]
        return items[offset:offset + limit], total

    def next_queued(self, *, research_enabled: bool = False) -> dict[str, Any] | None:
        """Atomically claim the oldest queued local job (mark running)."""
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM jobs WHERE state='queued' AND dispatch='local' "
                "AND (? OR kind<>?) "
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
            logger.info("research job %s cancelled by %s (subject=%s)", job_id, actor, data["config"]["subject"])
            conn.commit()
            return True

    def recover_interrupted(self) -> int:
        """On startup, mark any active job interrupted (its worker is gone)."""
        count = 0
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                f"SELECT id FROM jobs WHERE state IN ({','.join('?' * len(ACTIVE))}) "
                "AND dispatch!='remote' "
                "AND (state<>'queued' OR (request_key NOT LIKE ? AND request_key NOT LIKE ?))",
                (*ACTIVE, RESEARCH_KEY_PREFIX + "%", STRATEGY_ASSESSMENT_KEY_PREFIX + "%"),
            ).fetchall()
            for (job_id,) in rows:
                conn.execute(
                    "UPDATE jobs SET state='interrupted', error=?, finished_at=? WHERE id=?",
                    ("服务重启, 任务被中断, 可重新运行", now(), job_id),
                )
                conn.execute(
                    "UPDATE jobs SET research_window=NULL, research_window_revealed=0 "
                    "WHERE id=? AND research_window_revealed=0",
                    (job_id,),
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
                conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            conn.commit()
        for job_id in remove:
            self.result_path(job_id).unlink(missing_ok=True)
            self.signal_detail_path(job_id).unlink(missing_ok=True)
        # 初检结果不随任务淘汰，但逐条明细按对象保留最近 N 份，其余只保留统计结果。
        try:
            from app.services.assessment_storage import prune_assessment_details

            prune_assessment_details(self)
        except Exception:  # noqa: BLE001 — 明细清理失败不能阻塞任务清理
            import logging

            logging.getLogger(__name__).exception("初检明细清理失败")
        return len(remove)

    def pending_count(self) -> int:
        with self.connection() as conn:
            return conn.execute("SELECT count(*) FROM jobs WHERE state='queued'").fetchone()[0]

    # ---------- remote workers ----------

    @staticmethod
    def _node_row(row: sqlite3.Row | tuple) -> dict[str, Any]:
        keys = (
            "id", "name", "token_hash", "status", "last_seen_at", "app_version",
            "protocol_version", "platform", "data_revision", "created_at", "approved_at",
            "activity", "activity_progress", "machine_key", "instance_id",
        )
        return dict(zip(keys, row, strict=False))

    def create_worker_node(
        self, *, name: str, token_hash: str, app_version: str | None,
        protocol_version: str | None, platform: str | None,
        machine_key: str | None = None,
    ) -> dict[str, Any]:
        node_id = uuid.uuid4().hex[:16]
        created = now()
        safe_name = (name or "worker").strip()[:120] or "worker"
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO worker_nodes(id,name,token_hash,status,app_version,protocol_version,platform,created_at,machine_key) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (node_id, safe_name, token_hash, "pending", app_version, protocol_version, platform, created, machine_key),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM worker_nodes WHERE id=?", (node_id,)).fetchone()
        return self._node_row(row)

    def register_worker_node(
        self, *, name: str, token_hash: str, app_version: str | None,
        protocol_version: str | None, platform: str | None,
        machine_key: str | None = None,
    ) -> dict[str, Any]:
        """Find-or-create a worker node bound to a stable machine identity.

        Re-registering from the same machine rotates the token on the existing
        row instead of creating a duplicate pending node, preserving approval
        state and historical task ownership.
        """
        if not machine_key:
            return self.create_worker_node(
                name=name, token_hash=token_hash, app_version=app_version,
                protocol_version=protocol_version, platform=platform,
            )
        node_id = uuid.uuid4().hex[:16]
        created = now()
        safe_name = (name or "worker").strip()[:120] or "worker"
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT id FROM worker_nodes WHERE machine_key=?", (machine_key,)
            ).fetchone()
            if row is not None:
                existing_id = row[0]
                conn.execute(
                    "UPDATE worker_nodes SET name=?, token_hash=?, app_version=?, "
                    "protocol_version=?, platform=? WHERE id=?",
                    (safe_name, token_hash, app_version, protocol_version, platform, existing_id),
                )
                conn.commit()
                updated = conn.execute("SELECT * FROM worker_nodes WHERE id=?", (existing_id,)).fetchone()
                return self._node_row(updated)
            conn.execute(
                "INSERT INTO worker_nodes(id,name,token_hash,status,app_version,protocol_version,platform,created_at,machine_key) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (node_id, safe_name, token_hash, "pending", app_version, protocol_version, platform, created, machine_key),
            )
            conn.commit()
            inserted = conn.execute("SELECT * FROM worker_nodes WHERE id=?", (node_id,)).fetchone()
        return self._node_row(inserted)

    def get_worker_node(self, node_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM worker_nodes WHERE id=?", (node_id,)).fetchone()
        return self._node_row(row) if row else None

    def get_worker_node_by_token_hash(self, token_hash: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM worker_nodes WHERE token_hash=?", (token_hash,)).fetchone()
        return self._node_row(row) if row else None

    def get_worker_node_by_machine_key(self, machine_key: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM worker_nodes WHERE machine_key=?", (machine_key,)
            ).fetchone()
        return self._node_row(row) if row else None

    def list_worker_nodes(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT n.*, (SELECT j.id FROM jobs j WHERE j.worker_id=n.id "
                "AND j.state IN ('running','cancelling') ORDER BY j.started_at DESC LIMIT 1) "
                "FROM worker_nodes n ORDER BY n.created_at DESC"
            ).fetchall()
        out = []
        for row in rows:
            node = self._node_row(row[:15])
            node["current_job_id"] = row[15]
            out.append(node)
        return out

    def approve_worker_node(self, node_id: str) -> bool:
        with self.connection() as conn:
            cur = conn.execute(
                "UPDATE worker_nodes SET status='enabled', approved_at=? WHERE id=? AND status='pending'",
                (now(), node_id),
            )
            conn.commit()
        return cur.rowcount > 0

    def set_worker_node_status(self, node_id: str, status: str) -> bool:
        if status not in ("enabled", "disabled", "pending"):
            return False
        with self.connection() as conn:
            cur = conn.execute("UPDATE worker_nodes SET status=? WHERE id=?", (status, node_id))
            conn.commit()
        return cur.rowcount > 0

    def delete_worker_node(self, node_id: str) -> bool:
        with self.connection() as conn:
            cur = conn.execute("DELETE FROM worker_nodes WHERE id=?", (node_id,))
            conn.commit()
        return cur.rowcount > 0

    def reset_worker_token(self, node_id: str, token_hash: str) -> bool:
        with self.connection() as conn:
            cur = conn.execute("UPDATE worker_nodes SET token_hash=? WHERE id=?", (token_hash, node_id))
            conn.commit()
        return cur.rowcount > 0

    @staticmethod
    def _interrupt_worker_jobs(
        conn: sqlite3.Connection, node_id: str, *,
        at: str, running_error: str,
    ) -> int:
        rows = conn.execute(
            "SELECT id, state FROM jobs WHERE worker_id=? AND state IN ('running','cancelling')",
            (node_id,),
        ).fetchall()
        changed = 0
        for job_id, state in rows:
            if state == "cancelling":
                conn.execute(
                    "UPDATE jobs SET state='cancelled', error='任务已取消', finished_at=?, "
                    "worker_id=NULL, worker_lease_until=NULL, worker_heartbeat_at=NULL WHERE id=?",
                    (at, job_id),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET state='interrupted', error=?, finished_at=?, "
                    "worker_id=NULL, worker_lease_until=NULL, worker_heartbeat_at=NULL WHERE id=?",
                    (running_error, at, job_id),
                )
            changed += 1
        return changed

    def heartbeat_worker(
        self, node_id: str, *, app_version: str | None, protocol_version: str | None,
        platform: str | None, data_revision: str | None,
        running_job_id: str | None = None, progress: list[dict[str, Any]] | None = None,
        activity: str | None = None, activity_progress: dict[str, Any] | None = None,
        lock_seconds: int = 90, machine_key: str | None = None,
        instance_id: str | None = None,
    ) -> dict[str, Any]:
        at = now()
        lock_until = (datetime.now(UTC) + timedelta(seconds=lock_seconds)).isoformat()
        activity_progress_raw = (
            json.dumps(activity_progress, ensure_ascii=False, default=str)
            if activity_progress is not None else None
        )
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            own = conn.execute(
                "SELECT machine_key, instance_id FROM worker_nodes WHERE id=?", (node_id,)
            ).fetchone()
            bind_machine_key = False
            if machine_key and own is not None and not own[0]:
                owner = conn.execute(
                    "SELECT id FROM worker_nodes WHERE machine_key=? AND id<>?",
                    (machine_key, node_id),
                ).fetchone()
                bind_machine_key = owner is None
            # 同一节点来了新的 worker 进程: 旧进程遗留的远程任务立即中断，
            # 不能静默重新排队后被新进程再次领取。只接受空闲/同步心跳来切换
            # 实例，避免旧进程延迟到达的任务心跳覆盖新实例或误伤新任务。
            previous_instance = own[1] if own is not None else None
            set_instance: str | None = None
            stale_instance = False
            if instance_id and own is not None:
                if previous_instance is None:
                    if not running_job_id:
                        self._interrupt_worker_jobs(
                            conn, node_id, at=at,
                            running_error="worker 实例已重启，任务已中断，可重新运行",
                        )
                    set_instance = instance_id
                elif previous_instance == instance_id:
                    set_instance = instance_id
                elif not running_job_id:
                    self._interrupt_worker_jobs(
                        conn, node_id, at=at,
                        running_error="worker 实例已重启，任务已中断，可重新运行",
                    )
                    set_instance = instance_id
                else:
                    stale_instance = True
            conn.execute(
                "UPDATE worker_nodes SET last_seen_at=?, app_version=coalesce(?,app_version), "
                "protocol_version=coalesce(?,protocol_version), platform=coalesce(?,platform), "
                "data_revision=coalesce(?,data_revision), activity=coalesce(?,activity), "
                "activity_progress=coalesce(?,activity_progress), "
                "instance_id=coalesce(?,instance_id)"
                + (", machine_key=?" if bind_machine_key else "")
                + " WHERE id=?",
                (at, app_version, protocol_version, platform, data_revision,
                 activity, activity_progress_raw, set_instance)
                + ((machine_key,) if bind_machine_key else ())
                + (node_id,),
            )
            task_ok = not stale_instance
            cancel = False
            if running_job_id and not stale_instance:
                row = conn.execute(
                    "SELECT state FROM jobs WHERE id=? AND worker_id=?",
                    (running_job_id, node_id),
                ).fetchone()
                if row is None:
                    task_ok = False
                elif row[0] in ("cancelling", "cancelled", "failed", "succeeded", "interrupted"):
                    cancel = row[0] == "cancelling"
                    task_ok = row[0] == "running"
                else:
                    conn.execute(
                        "UPDATE jobs SET worker_lease_until=?, worker_heartbeat_at=? "
                        "WHERE id=? AND worker_id=?",
                        (lock_until, at, running_job_id, node_id),
                    )
                if progress:
                    current = conn.execute("SELECT progress FROM jobs WHERE id=?", (running_job_id,)).fetchone()
                    if current and current[0]:
                        try:
                            merged = json.loads(current[0])
                        except (TypeError, json.JSONDecodeError):
                            merged = []
                    else:
                        merged = []
                    merged.extend(progress)
                    conn.execute("UPDATE jobs SET progress=? WHERE id=?",
                                 (json.dumps(merged, ensure_ascii=False, default=str), running_job_id))
            conn.commit()
        return {"task_valid": task_ok, "cancel": cancel}

    def expire_worker_leases(self) -> int:
        at = now()
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT id, worker_id, state FROM jobs WHERE worker_id IS NOT NULL "
                "AND worker_lease_until IS NOT NULL "
                "AND state IN ('running','cancelling') AND worker_lease_until < ?",
                (at,),
            ).fetchall()
            count = 0
            for job_id, _worker_id, state in rows:
                if state == "cancelling":
                    conn.execute(
                        "UPDATE jobs SET state='cancelled', error='任务已取消', finished_at=?, "
                        "worker_id=NULL, worker_lease_until=NULL, worker_heartbeat_at=NULL WHERE id=?",
                        (at, job_id),
                    )
                else:
                    conn.execute(
                        "UPDATE jobs SET state='interrupted', error=?, finished_at=?, "
                        "worker_id=NULL, worker_lease_until=NULL, worker_heartbeat_at=NULL WHERE id=?",
                        ("worker 心跳超时，任务已中断，可重新运行", at, job_id),
                    )
                count += 1
            conn.commit()
        return count

    def claim_worker_task(
        self, *, node_id: str, lock_seconds: int = 90,
        expected_data_revision: str | None = None,
        current_data_revision: str | None = None,
    ) -> dict[str, Any] | None:
        """领取一条可远程执行的任务（所有任务类型均可派发）。

        expected_data_revision/current_data_revision 同时提供时，仅当存在可领取
        的 queued 任务且 worker 数据版本过期才返回 {"_needs_sync": True, ...}，
        让 worker 先同步再重新领取；没有任务时直接返回 None，不触发空闲同步。
        """
        at = now()
        lease_until = (datetime.now(UTC) + timedelta(seconds=lock_seconds)).isoformat()
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            node = conn.execute("SELECT status FROM worker_nodes WHERE id=?", (node_id,)).fetchone()
            if node is None or node[0] != "enabled":
                conn.rollback()
                return None
            active = conn.execute(
                "SELECT 1 FROM jobs WHERE worker_id=? AND state IN ('running','cancelling') LIMIT 1",
                (node_id,),
            ).fetchone()
            if active is not None:
                conn.rollback()
                return None
            row = conn.execute(
                "SELECT * FROM jobs WHERE state='queued' AND dispatch='remote' "
                "ORDER BY created_at ASC, rowid ASC LIMIT 1"
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            if (
                expected_data_revision
                and current_data_revision
                and expected_data_revision != current_data_revision
            ):
                conn.rollback()
                return {"_needs_sync": True, "current_data_revision": current_data_revision}
            job = self._row_to_dict(row)
            cur = conn.execute(
                "UPDATE jobs SET state='running', started_at=?, worker_id=?, "
                "worker_lease_until=?, worker_heartbeat_at=? WHERE id=? AND state='queued'",
                (at, node_id, lease_until, at, job["id"]),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return None
            conn.commit()
        job.update(
            state="running", started_at=at, worker_id=node_id,
            worker_lease_until=lease_until, worker_heartbeat_at=at,
        )
        return job

    def get_worker_task_for_upload(self, job_id: str, node_id: str) -> dict[str, Any] | None:
        """校验结果上传归属；不再要求与云端当前数据版本一致。"""
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return None
        data = self._row_to_dict(row)
        if data.get("worker_id") != node_id:
            return None
        if data["state"] == "succeeded":
            return {**data, "_idempotent": True}
        if data["state"] in ("failed", "interrupted") and data.get("reupload_requested_at"):
            return {**data, "_reupload": True}
        if data["state"] != "running":
            return None
        return data

    def request_reupload(self, job_id: str) -> dict[str, Any] | None:
        """标记远程任务需要 worker 重新上传本机保存的结果快照。"""
        at = now()
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE jobs SET reupload_requested_at=coalesce(reupload_requested_at, ?), "
                "reupload_error=NULL WHERE id=? AND dispatch='remote' AND worker_id IS NOT NULL "
                "AND state IN ('failed', 'interrupted')",
                (at, job_id),
            )
            conn.commit()
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._row_to_dict(row)

    def pending_reupload_jobs(self, node_id: str, *, limit: int = 5) -> list[str]:
        """返回该节点待重新上传结果的失败任务（按请求时间先后）。"""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT id FROM jobs WHERE worker_id=? AND state IN ('failed', 'interrupted') "
                "AND reupload_requested_at IS NOT NULL "
                "ORDER BY reupload_requested_at ASC, rowid ASC LIMIT ?",
                (node_id, max(1, int(limit))),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def finish_reupload_request(
        self, job_id: str, node_id: str, *, error: str | None = None,
    ) -> dict[str, Any] | None:
        """worker 无法重新上传时清理请求并记录原因（任务保持原失败状态）。"""
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE jobs SET reupload_requested_at=NULL, reupload_error=? "
                "WHERE id=? AND worker_id=? AND reupload_requested_at IS NOT NULL",
                (error, job_id, node_id),
            )
            conn.commit()
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._row_to_dict(row)

    def complete_worker_task(
        self, job_id: str, node_id: str, *, result_path: str | None,
        metrics: dict[str, Any] | None, state: str, error: str | None = None,
        data_revision: str | None = None,
    ) -> dict[str, Any] | None:
        at = now()
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                conn.rollback()
                return None
            job = self._row_to_dict(row)
            if job.get("worker_id") != node_id:
                conn.rollback()
                return None
            if job["state"] == "succeeded":
                conn.rollback()
                return {**job, "_idempotent": True}
            reupload = (
                job["state"] in ("failed", "interrupted")
                and bool(job.get("reupload_requested_at"))
            )
            if job["state"] not in ("running", "cancelling") and not reupload:
                conn.rollback()
                return None
            if job["state"] == "cancelling":
                state, error = "cancelled", "任务已取消"
            duration_ms = None
            if reupload and job.get("duration_ms") is not None:
                # 重新上传保留原执行耗时，不把失败后等待重传的时间算进去。
                duration_ms = job.get("duration_ms")
            elif job.get("started_at"):
                try:
                    duration_ms = int((datetime.fromisoformat(at) - datetime.fromisoformat(job["started_at"])).total_seconds() * 1000)
                except (TypeError, ValueError):
                    pass
            conn.execute(
                "UPDATE jobs SET state=?, error=?, result_path=?, metrics=?, finished_at=?, "
                "duration_ms=?, worker_lease_until=NULL, worker_heartbeat_at=?, "
                "worker_data_revision=coalesce(?, worker_data_revision), "
                "reupload_requested_at=NULL, reupload_error=NULL WHERE id=?",
                (state, error, result_path,
                 json.dumps(metrics or {}, ensure_ascii=False, default=str),
                 at, duration_ms, at, data_revision, job_id),
            )
            if job["kind"] == AGENT_RESEARCH_KIND:
                if state == "succeeded" and result_path:
                    conn.execute("UPDATE jobs SET research_window_revealed=1 WHERE id=?", (job_id,))
                    row = conn.execute(
                        "SELECT json_extract(config,'$.subject'), research_window FROM jobs WHERE id=?", (job_id,)
                    ).fetchone()
                    if row is not None:
                        self._save_revealed_window(row[0], job_id, row[1])
                elif state not in ACTIVE:
                    conn.execute(
                        "UPDATE jobs SET research_window=NULL, research_window_revealed=0 "
                        "WHERE id=? AND research_window_revealed=0",
                        (job_id,),
                    )
            conn.commit()
            updated = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._row_to_dict(updated)

    def list_worker_tasks(self, node_id: str, *, limit: int = 50, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        with self.connection() as conn:
            total = conn.execute(
                "SELECT count(*) FROM jobs WHERE worker_id=?", (node_id,),
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT * FROM jobs WHERE worker_id=? "
                "ORDER BY coalesce(started_at, created_at) DESC, rowid DESC LIMIT ? OFFSET ?",
                (node_id, limit, offset),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows], total
