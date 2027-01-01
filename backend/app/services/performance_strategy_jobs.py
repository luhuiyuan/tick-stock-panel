"""Automatic initial checks for registered daily strategies."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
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
SCALED_ASSESSMENT_KINDS = frozenset({"grid", "turtle"})


def strategy_assessment_asset_type(meta: Mapping[str, Any] | None) -> str:
    """策略自动/手动初检使用的资产类型: 优先股票, 仅支持 ETF 时切到 etf。"""
    meta = meta if isinstance(meta, Mapping) else {}
    raw = meta.get("asset_types")
    supported = {str(item) for item in raw} if isinstance(raw, (list, tuple, set)) else {"stock"}
    if "stock" in supported or "etf" not in supported:
        return "stock"
    return "etf"


def strategy_assessment_unavailable_reason(meta: Mapping[str, Any] | None) -> str | None:
    """分批账本策略不具备全量候选独立执行报告契约，不能作为策略初检运行。"""
    meta = meta if isinstance(meta, Mapping) else {}
    scaled = str(meta.get("scaled_execution") or "")
    if scaled not in SCALED_ASSESSMENT_KINDS:
        return None
    name = str(meta.get("name") or meta.get("id") or "该策略")
    return (
        f"策略「{name}」使用分批账本执行（scaled_execution={scaled}），"
        "不产出全量候选独立执行报告，暂不支持策略初检；请使用普通策略回测查看结果。"
    )


class PerformanceStrategyJobs:
    def __init__(self, store: BacktestJobStore):
        self.store = store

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
        unavailable = {}
        asset_types = {}
        for entry in objects:
            if entry[0] != "strategy":
                continue
            payload = entry[4] if len(entry) > 4 and isinstance(entry[4], dict) else {}
            meta = payload.get("meta")
            asset_types[entry[1]] = strategy_assessment_asset_type(meta)
            if reason := strategy_assessment_unavailable_reason(meta):
                unavailable[entry[1]] = reason
        with self.store.connection() as db:
            rows = db.execute("""SELECT v.sequence,v.object_id,v.fingerprint,v.check_job_id,j.config,
                j.data_revisions,v.check_baseline,j.state
                FROM performance_versions v
                LEFT JOIN jobs j ON j.id=v.check_job_id
                WHERE v.kind='strategy' AND v.is_current=1 AND v.daily=1 AND v.formal_job_id IS NULL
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
            expected_asset_type = asset_types.get(object_id, "stock")
            formal = (formal_inputs or {}).get(object_id)
            if object_id in unavailable and formal is None:
                with self.store.connection() as db:
                    db.execute(
                        """UPDATE performance_versions SET check_job_id=NULL,
                               check_baseline='local:strategy:scaled-unsupported', check_reason=?
                           WHERE sequence=? AND formal_job_id IS NULL""",
                        (unavailable[object_id], sequence),
                    )
                continue
            previous = json.loads(prior_config) if prior_config else {}
            if formal and formal[0] == fingerprint and expected_asset_type == "stock":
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
                previous_matches_asset = bool(
                    previous and previous.get("asset_type", "stock") == expected_asset_type
                )
                config = previous if (
                    previous_matches_asset and FORMAL_INPUT not in previous
                    and (not revisions_changed or not pinned)
                ) else encode_backtest_config(
                    StrategyBacktestConfig(
                        strategy_id=object_id, symbols=None,
                        start=earliest if exact else max(earliest, latest - timedelta(days=STRATEGY_DEFAULT_DAYS)),
                        end=latest,
                        matching="open_t+1", mode="full", price_basis="qfq",
                        asset_type=expected_asset_type,
                    ),
                )
            baseline = self._baseline(sequence, fingerprint, config, job_revisions)
            if baseline == prior_baseline:
                continue
            job = self.store.create(request_key=self.request_key(sequence, baseline), kind="strategy",
                                    config=config, data_revisions=job_revisions)
            with self.store.connection() as db:
                db.execute("""UPDATE performance_versions SET check_job_id=?,check_baseline=?,check_reason=?
                    WHERE sequence=? AND check_job_id IS ?""",
                    (job["id"], baseline, notice, sequence, prior_job))
            dispatched += 1
        return dispatched

    @staticmethod
    def _baseline(sequence, fingerprint, config, revisions) -> str:
        material = json.dumps({"version": sequence, "fingerprint": fingerprint, "config": config,
                               "data_revisions": revisions}, sort_keys=True, ensure_ascii=False, default=str)
        prefix = "formal:strategy:" if FORMAL_INPUT in config else "local:strategy:"
        return prefix + hashlib.sha256(material.encode()).hexdigest()

    def retry(self, job_id: str, *, data_revisions: dict[str, str], asset_type: str | None = None) -> dict:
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
        if asset_type is not None and formal is None:
            payload["asset_type"] = asset_type
        if formal is not None:
            from app.services.formal_performance_plans import verify_initial_check_dependencies

            verify_initial_check_dependencies(self.store.root.parent, formal)
        revision_payload = {} if formal is not None else dict(data_revisions)
        with self.store.connection() as db:
            linked = db.execute("SELECT check_job_id FROM performance_versions WHERE sequence=?", (sequence,)).fetchone()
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
            db.execute("UPDATE performance_versions SET check_job_id=?,check_baseline=?,check_reason=? "
                       "WHERE sequence=? AND check_job_id=?",
                       (retried["id"], baseline, FORMAL_NOTICE if formal else STRATEGY_ASSESSMENT_NOTICE, sequence, job_id))
        return {"job_id": retried["id"], "status": retried["state"], "reused": False}

    def assess(self, object_id: str, *, earliest: date | None, latest: date | None,
               data_revisions: dict[str, str] | None = None, exact: bool = False,
               asset_type: str = "stock") -> dict:
        """用户在列表上手动发起一次策略初检; 每次新建任务并保留旧报告。"""
        from uuid import uuid4

        from app.backtest.strategy import StrategyBacktestConfig
        from app.backtest.worker import encode_backtest_config

        with self.store.connection() as db:
            row = db.execute("""SELECT v.sequence,v.fingerprint,v.check_job_id,j.config,j.state
                FROM performance_versions v
                LEFT JOIN jobs j ON j.id=v.check_job_id
                WHERE v.kind='strategy' AND v.object_id=? AND v.is_current=1""", (object_id,)).fetchone()
        if row is None:
            raise ResearchConflictError("该策略没有当前计算版本")
        sequence, fingerprint, prior_job, prior_config, state = row
        if state in ACTIVE:
            return {"job_id": prior_job, "status": state, "reused": True}
        previous = json.loads(prior_config) if prior_config else {}
        previous_matches_asset = previous.get("asset_type", "stock") == asset_type
        same_window = bool(
            previous and previous_matches_asset and (FORMAL_INPUT in previous or (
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
                asset_type=asset_type,
            ))
            revisions = dict(data_revisions or {})
        baseline = self._baseline(sequence, fingerprint, config, revisions)
        job = self.store.create(
            request_key=f"{self.request_key(sequence, baseline)}:manual:{uuid4().hex[:12]}",
            kind="strategy", config=config, data_revisions=revisions,
        )
        with self.store.connection() as db:
            db.execute("""UPDATE performance_versions
                SET check_job_id=?,check_baseline=?,check_reason=? WHERE sequence=?""",
                (job["id"], baseline,
                 FORMAL_NOTICE if FORMAL_INPUT in config else STRATEGY_ASSESSMENT_NOTICE, sequence))
        return {"job_id": job["id"], "status": job["state"], "reused": False}

    def _current_sequence_for_version(self, sequence: int) -> int | None:
        with self.store.connection() as db:
            row = db.execute(
                "SELECT sequence FROM performance_versions WHERE sequence=? AND kind='strategy' AND is_current=1",
                (sequence,),
            ).fetchone()
        return int(row[0]) if row else None

    def _fingerprint(self, sequence: int) -> str:
        with self.store.connection() as db:
            row = db.execute("SELECT fingerprint FROM performance_versions WHERE sequence=?", (sequence,)).fetchone()
        return str(row[0]) if row else ""

    def _record_no_data(self, sequence: int) -> None:
        with self.store.connection() as db:
            db.execute("""UPDATE performance_versions
                SET check_job_id=NULL,check_baseline='local:strategy:no-daily-data',
                    check_reason='没有可用的本机日线数据，暂未运行策略初检。'
                WHERE sequence=? AND check_job_id IS NULL AND check_baseline IS NULL""", (sequence,))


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
            "SELECT 1 FROM performance_versions WHERE sequence=? AND kind='strategy' AND is_current=1",
            (sequence,),
        ).fetchone()
    return row is not None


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
        return (
            "策略版本已变化，本次自动初检结果未绑定到当前版本。"
            f"（云端期望指纹 {expected[:12]}，本机实际 {current[:12]}）"
        )
    return None


def ensure_strategy_version_current(data_dir: Path, engine: Any, sequence: int) -> bool:
    """Refresh strategy catalog state and reject work against a superseded version."""
    store = BacktestJobStore(data_dir)
    catalog = PerformanceCatalog(store)
    catalog.reconcile(collect_objects(data_dir, engine), kind="strategy")
    return _sequence_is_current(store, sequence)
