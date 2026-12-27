"""Automatic initial checks for registered daily strategies."""
from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from app.services.backtest_job_store import ACTIVE, STRATEGY_ASSESSMENT_KEY_PREFIX, BacktestJobStore
from app.services.performance_catalog import PerformanceCatalog, collect_objects
from app.services.performance_queue import ResearchConflictError
from app.services.remote_dispatch import FORMAL_INPUT

STRATEGY_ASSESSMENT_NOTICE = (
    "已使用本机日线运行全量策略回测；历史股票资格、ST、停牌及退市估值事实未核验，"
    "结果仅供研究，不是正式初检或入库依据。"
)
FORMAL_NOTICE = "已使用冻结输入运行正式策略初检；不使用候选研究成绩。"
STRATEGY_DEFAULT_DAYS = 365 * 3


class PerformanceStrategyJobs:
    def __init__(self, store: BacktestJobStore):
        self.store = store
        with store.connection() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS performance_strategy_checks (
                sequence INTEGER PRIMARY KEY, job_id TEXT UNIQUE, baseline TEXT NOT NULL,
                reason TEXT)""")

    @staticmethod
    def request_key(sequence: int, baseline: str) -> str:
        return f"{STRATEGY_ASSESSMENT_KEY_PREFIX}{sequence}:{baseline.rsplit(':', 1)[-1]}"

    def reconcile(
        self,
        objects: list[tuple],
        *,
        earliest: date | None,
        latest: date | None,
        data_revisions: dict[str, str] | None = None,
        limit: int = 10,
        formal_inputs: dict | None = None,
        exact: bool = False,
        pinned: bool = False,
    ) -> int:
        """Bound automatic checks; a correction rechecks the same window and retains the old report."""
        PerformanceCatalog(self.store).reconcile(objects, kind="strategy")
        with self.store.connection() as db:
            rows = db.execute("""SELECT v.sequence,c.object_id,v.fingerprint,p.job_id,j.config,
                j.data_revisions,p.baseline,j.state
                FROM performance_current c JOIN performance_versions v ON v.sequence=c.sequence
                LEFT JOIN performance_strategy_checks p ON p.sequence=v.sequence
                LEFT JOIN jobs j ON j.id=p.job_id
                WHERE c.kind='strategy' AND v.daily=1 AND NOT EXISTS (
                    SELECT 1 FROM performance_formal_checks f WHERE f.sequence=v.sequence)
                ORDER BY (j.id IS NOT NULL),v.sequence DESC""").fetchall()
            active = db.execute("""SELECT COUNT(*) FROM jobs WHERE request_key LIKE ?
                AND state IN ('queued','running','cancelling')""", (STRATEGY_ASSESSMENT_KEY_PREFIX + "%",)).fetchone()[0]
        revisions = data_revisions or {}
        available = max(0, limit - active)
        dispatched = 0
        from app.backtest.strategy import StrategyBacktestConfig
        from app.backtest.worker import encode_backtest_config

        for sequence, object_id, fingerprint, prior_job, prior_config, prior_revisions_raw, prior_baseline, state in rows:
            if state in ACTIVE:
                continue
            if dispatched >= available:
                break
            config = None
            notice = STRATEGY_ASSESSMENT_NOTICE
            job_revisions = revisions
            formal = (formal_inputs or {}).get(object_id)
            previous = json.loads(prior_config) if prior_config else {}
            if formal and formal[0] == fingerprint:
                from app.backtest.snapshot import SnapshotDailySource
                from app.services.formal_performance_plans import verify_initial_check_dependencies

                _, frozen, locked = formal
                candidate = {**encode_backtest_config(frozen), FORMAL_INPUT: locked}
                if candidate == previous and state == 'succeeded':
                    continue
                try:
                    data_dir = self.store.root.parent
                    verify_initial_check_dependencies(data_dir, locked)
                    SnapshotDailySource.open(data_dir, frozen.snapshot).validate_config(frozen)
                except (OSError, ValueError):
                    pass
                else:
                    config, job_revisions, notice = candidate, {}, FORMAL_NOTICE
            if config is None:
                if earliest is None or latest is None or earliest > latest:
                    if prior_job is None:
                        self._record_no_data(sequence)
                    continue
                revisions_changed = (json.loads(prior_revisions_raw) if prior_revisions_raw else {}) != job_revisions
                config = previous if (
                    previous and FORMAL_INPUT not in previous
                    and (not revisions_changed or not pinned)
                ) else encode_backtest_config(
                    StrategyBacktestConfig(
                        strategy_id=object_id, symbols=None,
                        start=earliest if exact else max(earliest, latest - timedelta(days=STRATEGY_DEFAULT_DAYS)),
                        end=latest,
                        matching="open_t+1", mode="full", price_basis="qfq",
                    ),
                )
            baseline = self._baseline(sequence, fingerprint, config, job_revisions)
            if baseline == prior_baseline:
                continue
            job = self.store.create(request_key=self.request_key(sequence, baseline), kind="strategy",
                                    config=config, data_revisions=job_revisions)
            with self.store.connection() as db:
                db.execute("""INSERT INTO performance_strategy_checks(sequence,job_id,baseline,reason)
                    VALUES (?,?,?,?) ON CONFLICT(sequence) DO UPDATE SET
                    job_id=excluded.job_id,baseline=excluded.baseline,reason=excluded.reason
                    WHERE performance_strategy_checks.job_id IS ?""",
                    (sequence, job["id"], baseline, notice, prior_job))
            dispatched += 1
        return dispatched

    @staticmethod
    def _baseline(sequence, fingerprint, config, revisions) -> str:
        material = json.dumps({"version": sequence, "fingerprint": fingerprint, "config": config,
                               "data_revisions": revisions}, sort_keys=True, ensure_ascii=False, default=str)
        prefix = "formal:strategy:" if FORMAL_INPUT in config else "local:strategy:"
        return prefix + hashlib.sha256(material.encode()).hexdigest()

    def retry(self, job_id: str, *, data_revisions: dict[str, str]) -> dict:
        job = self.store.get(job_id)
        if not job or strategy_assessment_sequence(job["request_key"]) is None:
            raise ValueError("不是策略自动初检任务")
        if job["state"] in ACTIVE:
            raise ValueError("任务正在运行，无法重试")
        # 成功任务允许重跑: 新建任务并保留旧报告, 不受失败重试的一次上限约束。
        rerun = job["state"] == "succeeded"
        sequence = strategy_assessment_sequence(job["request_key"])
        current = self._current_sequence_for_version(sequence)
        if current != sequence:
            raise ValueError("该策略版本已不是当前版本，不能自动重试")
        payload = dict(job["config"])
        formal = payload.get(FORMAL_INPUT)
        if formal is not None:
            from app.services.formal_performance_plans import verify_initial_check_dependencies

            verify_initial_check_dependencies(self.store.root.parent, formal)
        revision_payload = {} if formal is not None else dict(data_revisions)
        with self.store.connection() as db:
            linked = db.execute("SELECT job_id FROM performance_strategy_checks WHERE sequence=?", (sequence,)).fetchone()
        if linked is None or linked[0] != job_id:
            raise ValueError("该初检已被更新的任务替代")
        if revision_payload != (job.get("data_revisions") or {}):
            raise ValueError("日线数据修订已变化，系统将自动登记新任务")
        if not rerun and ":retry:" in job["request_key"]:
            raise ValueError("已达到初检重试上限")
        baseline = self._baseline(sequence, self._fingerprint(sequence), payload, revision_payload)
        if rerun:
            from uuid import uuid4

            suffix = f"rerun:{uuid4().hex[:12]}"
        else:
            suffix = f"retry:{job_id}"
        retried = self.store.create(
            request_key=f"{self.request_key(sequence, baseline)}:{suffix}",
            kind="strategy", config=payload, data_revisions=revision_payload,
        )
        with self.store.connection() as db:
            db.execute("UPDATE performance_strategy_checks SET job_id=?,baseline=?,reason=? WHERE sequence=? AND job_id=?",
                       (retried["id"], baseline, FORMAL_NOTICE if formal else STRATEGY_ASSESSMENT_NOTICE, sequence, job_id))
        return {"job_id": retried["id"], "status": retried["state"], "reused": False}

    def assess(self, object_id: str, *, earliest: date | None, latest: date | None,
               data_revisions: dict[str, str] | None = None, exact: bool = False) -> dict:
        """用户在列表上手动发起一次策略初检; 每次新建任务并保留旧报告。"""
        from uuid import uuid4

        from app.backtest.strategy import StrategyBacktestConfig
        from app.backtest.worker import encode_backtest_config

        with self.store.connection() as db:
            row = db.execute("""SELECT v.sequence,v.fingerprint,p.job_id,j.config,j.state
                FROM performance_current c JOIN performance_versions v ON v.sequence=c.sequence
                LEFT JOIN performance_strategy_checks p ON p.sequence=v.sequence
                LEFT JOIN jobs j ON j.id=p.job_id
                WHERE c.kind='strategy' AND c.object_id=?""", (object_id,)).fetchone()
        if row is None:
            raise ResearchConflictError("该策略没有当前计算版本")
        sequence, fingerprint, prior_job, prior_config, state = row
        if state in ACTIVE:
            return {"job_id": prior_job, "status": state, "reused": True}
        previous = json.loads(prior_config) if prior_config else {}
        same_window = bool(
            previous and (FORMAL_INPUT in previous or (
                earliest is not None and latest is not None
                and previous.get('start') == earliest.isoformat()
                and previous.get('end') == latest.isoformat()
            ))
        )
        if same_window:
            config = previous
            revisions = {} if FORMAL_INPUT in previous else dict(data_revisions or {})
        else:
            if earliest is None or latest is None or earliest > latest:
                raise ResearchConflictError("没有可用的本机日线数据，无法运行策略初检")
            config = encode_backtest_config(StrategyBacktestConfig(
                strategy_id=object_id, symbols=None,
                start=earliest if exact else max(earliest, latest - timedelta(days=STRATEGY_DEFAULT_DAYS)),
                end=latest,
                matching="open_t+1", mode="full", price_basis="qfq",
            ))
            revisions = dict(data_revisions or {})
        baseline = self._baseline(sequence, fingerprint, config, revisions)
        job = self.store.create(
            request_key=f"{self.request_key(sequence, baseline)}:manual:{uuid4().hex[:12]}",
            kind="strategy", config=config, data_revisions=revisions,
        )
        with self.store.connection() as db:
            db.execute("""INSERT INTO performance_strategy_checks(sequence,job_id,baseline,reason)
                VALUES (?,?,?,?) ON CONFLICT(sequence) DO UPDATE SET
                job_id=excluded.job_id,baseline=excluded.baseline,reason=excluded.reason""",
                (sequence, job["id"], baseline,
                 FORMAL_NOTICE if FORMAL_INPUT in config else STRATEGY_ASSESSMENT_NOTICE))
        return {"job_id": job["id"], "status": job["state"], "reused": False}

    def _current_sequence_for_version(self, sequence: int) -> int | None:
        with self.store.connection() as db:
            row = db.execute(
                "SELECT c.sequence FROM performance_current c JOIN performance_versions v "
                "ON v.kind=c.kind AND v.object_id=c.object_id WHERE v.sequence=? AND c.kind='strategy'",
                (sequence,),
            ).fetchone()
        return int(row[0]) if row else None

    def _fingerprint(self, sequence: int) -> str:
        with self.store.connection() as db:
            row = db.execute("SELECT fingerprint FROM performance_versions WHERE sequence=?", (sequence,)).fetchone()
        return str(row[0]) if row else ""

    def _record_no_data(self, sequence: int) -> None:
        with self.store.connection() as db:
            db.execute("""INSERT INTO performance_strategy_checks(sequence,job_id,baseline,reason)
                VALUES (?,NULL,'local:strategy:no-daily-data','没有可用的本机日线数据，暂未运行策略初检。')
                ON CONFLICT(sequence) DO NOTHING""", (sequence,))


def strategy_assessment_sequence(request_key: str) -> int | None:
    if not request_key.startswith(STRATEGY_ASSESSMENT_KEY_PREFIX):
        return None
    raw = request_key[len(STRATEGY_ASSESSMENT_KEY_PREFIX):].split(":", 1)[0]
    try:
        return int(raw)
    except ValueError:
        return None


def _sequence_is_current(store: BacktestJobStore, sequence: int) -> bool:
    with store.connection() as db:
        row = db.execute(
            "SELECT sequence FROM performance_current WHERE kind='strategy' AND object_id=("
            "SELECT object_id FROM performance_versions WHERE sequence=?)",
            (sequence,),
        ).fetchone()
    return bool(row and int(row[0]) == sequence)


def strategy_version_fingerprint(data_dir: Path, sequence: int) -> str | None:
    """Return the catalog fingerprint for a strategy version, for cross-machine checks."""
    store = BacktestJobStore(data_dir)
    with store.connection() as db:
        row = db.execute(
            "SELECT fingerprint FROM performance_versions WHERE kind='strategy' AND sequence=?",
            (sequence,),
        ).fetchone()
    return str(row[0]) if row else None


def strategy_version_is_current(data_dir: Path, sequence: int) -> bool:
    return _sequence_is_current(BacktestJobStore(data_dir), sequence)


def verify_strategy_definition(data_dir: Path, engine: Any, strategy_id: str, expected: str) -> str | None:
    """Compare a worker's local definition with the cloud fingerprint before/after a remote run."""
    if not engine.has(strategy_id):
        return (
            f"本机缺少策略定义「{strategy_id}」，无法执行策略任务；"
            "请先同步云端策略、自定义信号和因子定义后重试。"
        )
    from app.services.performance_catalog import strategy_definition_version

    try:
        current = strategy_definition_version(data_dir, engine, strategy_id)
    except ValueError as exc:
        return str(exc)
    if current != expected:
        return "策略版本已变化，本次自动初检结果未绑定到当前版本。"
    return None


def ensure_strategy_version_current(data_dir: Path, engine: Any, sequence: int) -> bool:
    """Refresh strategy catalog state and reject work against a superseded version."""
    store = BacktestJobStore(data_dir)
    catalog = PerformanceCatalog(store)
    catalog.reconcile(collect_objects(data_dir, engine), kind="strategy")
    return _sequence_is_current(store, sequence)
