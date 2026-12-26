"""Locked strategy research plans on the existing backtest task queue."""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import asdict
from pathlib import Path

from app.backtest.performance_selection import SelectionRules, evaluate_candidate
from app.services.backtest_job_store import (
    FORMAL_KEY_PREFIX,
    RESEARCH_KEY_PREFIX,
    BacktestJobStore,
    now,
)

MAX_CONFIRM = 20
MAX_ATTEMPTS = 2


class ResearchConflictError(ValueError):
    pass


def dependency_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_dependencies(data_dir: Path, locked: dict[str, str]) -> None:
    if not locked:
        raise ResearchConflictError("未锁定研究依赖")
    root = data_dir.resolve()
    for relative, digest in locked.items():
        path = (root / relative).resolve()
        if not path.is_relative_to(root):
            raise ResearchConflictError("研究依赖不在数据目录内")
        try:
            if dependency_digest(path) == digest:
                continue
        except OSError as exc:
            raise ResearchConflictError("锁定的研究依赖已不可读取，请重新准备研究") from exc
        raise ResearchConflictError("锁定的研究依赖已变化，请重新准备研究")


logger = logging.getLogger(__name__)


class PerformanceQueue:
    def __init__(self, store: BacktestJobStore):
        self.store = store
        with store.connection() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS performance_plans (
                id TEXT PRIMARY KEY, payload TEXT NOT NULL, job_id TEXT UNIQUE,
                created_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS performance_candidates (
                plan_id TEXT PRIMARY KEY, state TEXT NOT NULL, evidence TEXT NOT NULL,
                reviewed_at TEXT, submitted_at TEXT NOT NULL, previous_state TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS performance_approvals (
                plan_id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL, job_id TEXT NOT NULL UNIQUE,
                source_path TEXT NOT NULL, source_digest TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS performance_attempts (
                plan_id TEXT NOT NULL, attempt INTEGER NOT NULL, event TEXT NOT NULL,
                time TEXT NOT NULL, error TEXT, PRIMARY KEY(plan_id,attempt,event))""")

    def register(self, config: dict, *, baseline: str, versions: dict[str, str], template: str,
                 batch: str, dependencies: dict[str, str], rules: SelectionRules | None = None,
                 baselines: tuple[str, ...] = (), local_inputs: dict | None = None, db=None) -> str:
        """Internal plan producer only. No HTTP endpoint accepts executable config."""
        from app.backtest.worker import _decode_backtest_config

        runner = _decode_backtest_config(config)
        if (runner.research_strategy is None or (runner.snapshot is None and local_inputs is None)
                or not dependencies or not baseline or not versions or not template or not batch):
            raise ResearchConflictError("研究计划缺少锁定快照、基准、版本或卖出模板")
        raw = runner.research_strategy
        if not isinstance(raw, dict) or not isinstance(raw.get("entry_signals"), list):
            raise ResearchConflictError("研究计划缺少入场信号")
        if any(not isinstance(signal, str) for signal in raw["entry_signals"]):
            raise ResearchConflictError("入场信号必须是字符串")
        if set(raw["entry_signals"]) - versions.keys():
            raise ResearchConflictError("研究计划缺少入场信号计算版本")
        if local_inputs is not None and (runner.snapshot is not None or not baseline.startswith("local:")
                                         or local_inputs.get("facts") not in dependencies
                                         or set(local_inputs.get("signals", {})) != set(raw["entry_signals"])):
            raise ResearchConflictError("本机研究缺少冻结日线或信号定义")
        payload = json.dumps({"config": config, "baseline": baseline, "versions": versions,
                              "template": template, "batch": batch, "dependencies": dependencies,
                              "rules": asdict(rules) if rules else None, "baselines": baselines,
                              **({"local_inputs": local_inputs} if local_inputs is not None else {})},
                             sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        key = hashlib.sha256(payload.encode()).hexdigest()
        statement = "INSERT OR IGNORE INTO performance_plans (id,payload,created_at) VALUES (?,?,?)"
        values = (key, payload, now())
        if db is None:
            with self.store.connection() as connection:
                connection.execute(statement, values)
        else:
            db.execute(statement, values)
        return key

    def list(self) -> list[dict]:
        with self.store.connection() as db:
            rows = db.execute("""SELECT p.id,p.payload,p.job_id,j.state,p.created_at,p.attempts,j.error,
                    CASE WHEN (SELECT a.event FROM performance_attempts a WHERE a.plan_id=p.id
                     AND a.event IN ('screened','screening_failed') ORDER BY a.attempt DESC,a.time DESC LIMIT 1)='screening_failed'
                     THEN (SELECT a.error FROM performance_attempts a WHERE a.plan_id=p.id
                     AND a.event='screening_failed' ORDER BY a.attempt DESC,a.time DESC LIMIT 1) END,
                    (SELECT a.time FROM performance_attempts a WHERE a.plan_id=p.id
                     AND a.event IN ('screened','screening_failed') ORDER BY a.attempt DESC,a.time DESC LIMIT 1),
                    c.evidence
                FROM performance_plans p LEFT JOIN jobs j ON p.job_id=j.id
                LEFT JOIN performance_candidates c ON c.plan_id=p.id
                ORDER BY p.created_at DESC,p.id LIMIT 100""")
            plans = [self._summary(*row) for row in rows]
            self._attach_comparisons(db, plans)
            return plans

    @staticmethod
    def _attach_comparisons(db, plans):
        ids = sorted({reference for plan in plans for reference in plan["baselines"]})
        refs = {}
        if ids:
            placeholders = ",".join("?" for _ in ids)
            rows = db.execute(f"""SELECT p.id,p.job_id,j.state,json_extract(p.payload,'$.versions')
                FROM performance_plans p LEFT JOIN jobs j ON j.id=p.job_id
                WHERE p.id IN ({placeholders})""", ids)
            refs = {key: {"id": key, "job_id": job_id, "status": state or "awaiting_confirmation",
                          "versions": json.loads(versions)} for key, job_id, state, versions in rows}
        for plan in plans:
            plan["comparison_plans"] = [refs.get(key, {"id": key, "job_id": None, "status": "unavailable",
                                                       "versions": {}}) for key in plan["baselines"]]

    def batches(self, *, limit: int = 100) -> list[dict]:
        """Return bounded batch-level progress and candidate outcome summaries."""
        limit = max(1, min(int(limit), 500))
        with self.store.connection() as db:
            rows = db.execute("""SELECT
                    json_extract(p.payload,'$.batch') AS batch,
                    json_extract(p.payload,'$.baseline') AS baseline,
                    json_extract(p.payload,'$.template') AS template,
                    MIN(p.created_at), MAX(COALESCE(j.finished_at,p.created_at)), COUNT(*),
                    SUM(CASE WHEN p.job_id IS NULL THEN 1 ELSE 0 END),
                    SUM(CASE WHEN j.state='queued' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN j.state IN ('running','cancelling') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN j.state='succeeded' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN j.state='failed' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN j.state='interrupted' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN j.state='cancelled' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN c.state='pending' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN c.state='research_only' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN c.state='not_retained' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN c.state IN ('approved','rejected','archived') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN (SELECT a.event FROM performance_attempts a WHERE a.plan_id=p.id
                        AND a.event IN ('screened','screening_failed')
                        ORDER BY a.attempt DESC,a.time DESC LIMIT 1)='screening_failed' THEN 1 ELSE 0 END),
                    MAX(CASE WHEN j.error IS NOT NULL THEN j.error END)
                FROM performance_plans p
                LEFT JOIN jobs j ON j.id=p.job_id
                LEFT JOIN performance_candidates c ON c.plan_id=p.id
                GROUP BY batch,baseline,template
                ORDER BY MAX(p.created_at) DESC LIMIT ?""", (limit,)).fetchall()
        keys = ("batch", "baseline", "template", "created_at", "updated_at", "plans_total",
                "awaiting_confirmation", "queued", "running", "succeeded", "failed", "interrupted",
                "cancelled", "candidates_pending", "candidates_research_only", "candidates_not_retained",
                "candidates_reviewed", "screening_failed", "failure_sample")
        return [dict(zip(keys, row, strict=True)) for row in rows]

    @staticmethod
    def _summary(plan_id, payload, job_id, state, stamp, attempts, error, screening_error, screening_at, evidence):
        locked = json.loads(payload)
        return {"id": plan_id, "job_id": job_id, "status": state or "awaiting_confirmation",
                "error": error, "screening_error": screening_error, "screening_at": screening_at,
                "screening_evidence": json.loads(evidence) if evidence else None,
                "created_at": stamp, "attempts": attempts, "batch": locked["batch"],
                "baseline": locked["baseline"], "versions": locked["versions"], "template": locked["template"],
                "research_only": "local_inputs" in locked, "baselines": locked["baselines"],
                "start": locked["config"]["start"], "end": locked["config"]["end"]}

    def confirm(self, ids: list[str]) -> list[dict]:
        ids = list(dict.fromkeys(ids))
        if not 1 <= len(ids) <= MAX_CONFIRM:
            raise ResearchConflictError(f"每批确认 1 至 {MAX_CONFIRM} 项研究")
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            plans = []
            for key in ids:
                row = db.execute("SELECT payload,job_id FROM performance_plans WHERE id=?", (key,)).fetchone()
                if row is None:
                    raise ResearchConflictError("研究计划不存在或已过期")
                locked = json.loads(row[0])
                if row[1] is None and ("local_inputs" in locked or locked["batch"].startswith("formal:")):
                    for reference in locked["baselines"]:
                        if reference not in ids and db.execute(
                            "SELECT job_id FROM performance_plans WHERE id=? AND job_id IS NOT NULL", (reference,),
                        ).fetchone() is None:
                            raise ResearchConflictError("请同时确认组合所需的两个单信号对照，或先确认对照")
                plans.append((key, *row))
            jobs = []
            for key, payload, previous in plans:
                job_id = previous
                if job_id is None:
                    job_id = uuid.uuid4().hex[:20]
                    stamp = now()
                    from app.services.remote_dispatch import dispatch_for_job

                    plan_config = json.loads(payload)["config"]
                    db.execute("""INSERT INTO jobs (id,request_key,kind,state,config,created_at,dispatch)
                        VALUES (?,?,'strategy','queued',?,?,?)""", (job_id, RESEARCH_KEY_PREFIX + key,
                        json.dumps(plan_config, ensure_ascii=False), stamp,
                        dispatch_for_job("strategy", plan_config)))
                    db.execute("UPDATE performance_plans SET job_id=?, attempts=1 WHERE id=?", (job_id, key))
                    db.execute("INSERT INTO performance_attempts VALUES (?,1,'queued',?,NULL)", (key, stamp))
                jobs.append({"id": key, "job_id": job_id,
                             "status": db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0]})
            db.commit()
        return jobs

    def locked_for_job(self, job_id: str) -> dict:
        with self.store.connection() as db:
            row = db.execute("SELECT payload FROM performance_plans WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise ResearchConflictError("未找到已确认的研究输入")
        return json.loads(row[0])

    def retry(self, job_id: str) -> dict:
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT p.id,p.attempts,j.state,j.error,j.finished_at,j.result_path FROM performance_plans p
                JOIN jobs j ON p.job_id=j.id WHERE p.job_id=?""", (job_id,)).fetchone()
            formal = row is None
            if formal:
                row = db.execute("""SELECT 'formal:' || a.plan_id,
                    (SELECT COUNT(*) FROM performance_attempts
                     WHERE plan_id='formal:' || a.plan_id AND event='queued'),
                    j.state,j.error,j.finished_at,j.result_path FROM performance_approvals a
                    JOIN jobs j ON j.id=a.job_id WHERE j.id=?""", (job_id,)).fetchone()
            if row is None or row[2] not in {"failed", "interrupted", "cancelled"} or row[5]:
                raise ResearchConflictError("只有未发布结果的失败、取消或中断研究可以重跑")
            key, attempt, state, error, finished, _ = row
            if attempt >= MAX_ATTEMPTS:
                raise ResearchConflictError("已达到研究重跑上限")
            stamp = now()
            db.execute("INSERT OR REPLACE INTO performance_attempts VALUES (?,?,?,?,?)",
                       (key, attempt, state, finished or stamp, error))
            db.execute("INSERT INTO performance_attempts VALUES (?,?,'queued',?,NULL)", (key, attempt + 1, stamp))
            if not formal:
                db.execute("UPDATE performance_plans SET attempts=? WHERE id=?", (attempt + 1, key))
            from app.services.remote_dispatch import dispatch_for_job

            db.execute("""UPDATE jobs SET state='queued',progress='[]',started_at=NULL,
                finished_at=NULL,error=NULL,duration_ms=NULL,dispatch=?,
                worker_id=NULL,worker_lease_until=NULL,worker_heartbeat_at=NULL,
                worker_data_revision=NULL WHERE id=?""",
                (dispatch_for_job("strategy"), job_id))
            db.commit()
        return {"job_id": job_id, "status": "queued", "reused": True}


    def record_terminal_outcome(self, job_id: str) -> None:
        """Persist the terminal state of a strategy research attempt."""
        with self.store.connection() as db:
            row = db.execute("""SELECT p.id,p.attempts,j.state,j.finished_at,j.error
                FROM performance_plans p JOIN jobs j ON j.id=p.job_id WHERE j.id=?""", (job_id,)).fetchone()
            if row is None or row[2] not in {"succeeded", "failed", "interrupted", "cancelled"}:
                return
            plan_id, attempt, state, finished_at, error = row
            db.execute("INSERT OR REPLACE INTO performance_attempts VALUES (?,?,?,?,?)",
                       (plan_id, attempt, state, finished_at or now(), error))

    def record_screening_failure(self, job_id: str, error: Exception) -> None:
        with self.store.connection() as db:
            row = db.execute("SELECT id,attempts FROM performance_plans WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                return
            plan_id, attempt = row
            db.execute("INSERT OR REPLACE INTO performance_attempts VALUES (?,?, 'screening_failed', ?,?)",
                       (plan_id, max(1, int(attempt or 0)), now(), str(error)))

    def reconcile_terminal_outcomes(self) -> int:
        """Backfill attempt events for jobs marked terminal during startup recovery."""
        with self.store.connection() as db:
            rows = db.execute("""SELECT p.id,p.attempts,j.state,j.finished_at,j.error
                FROM performance_plans p JOIN jobs j ON j.id=p.job_id
                WHERE j.state IN ('succeeded','failed','interrupted','cancelled')""").fetchall()
            for plan_id, attempt, state, finished_at, error in rows:
                db.execute("INSERT OR REPLACE INTO performance_attempts VALUES (?,?,?,?,?)",
                           (plan_id, attempt, state, finished_at or now(), error))
        return len(rows)

    def reconcile_screening(self) -> int:
        """Retry idempotent candidate screening for completed research jobs after restart."""
        with self.store.connection() as db:
            job_ids = [row[0] for row in db.execute("""SELECT j.id FROM jobs j
                JOIN performance_plans p ON p.job_id=j.id
                LEFT JOIN performance_candidates c ON c.plan_id=p.id
                WHERE j.state='succeeded' AND c.plan_id IS NULL
                AND json_type(p.payload,'$.rules')='object'
                ORDER BY j.finished_at,j.id""")]
        recovered = 0
        for job_id in job_ids:
            try:
                self.screen_batch(job_id)
                recovered += 1
            except Exception as exc:
                try:
                    self.record_screening_failure(job_id, exc)
                except Exception:
                    logger.exception("候选筛选失败原因写入失败: %s", job_id)
                logger.exception("重试已完成策略研究的候选筛选失败: %s", job_id)
        return recovered

    def screen_batch(self, job_id: str) -> None:
        """Publish decisions when the required independent execution reports are ready."""
        locked = self.locked_for_job(job_id)
        with self.store.connection() as db:
            rows = db.execute("""SELECT p.id,p.payload,p.job_id FROM performance_plans p
                JOIN jobs j ON j.id=p.job_id LEFT JOIN performance_candidates c ON c.plan_id=p.id
                WHERE c.plan_id IS NULL AND j.state='succeeded'
                AND json_extract(p.payload,'$.batch')=? AND json_extract(p.payload,'$.baseline')=?""",
                (locked["batch"], locked["baseline"])).fetchall()
            for key, payload, report_job in rows:
                plan = json.loads(payload)
                if not plan.get("rules"):
                    continue
                cfg, refs = plan["config"], plan.get("baselines", [])
                signals = cfg["research_strategy"]["entry_signals"]
                reports = []
                same = {k: v for k, v in cfg.items() if k not in {"research_strategy", "entry_signal_logic"}}
                if len(refs) != (2 if len(signals) == 2 else 0):
                    continue
                for signal, reference in zip(signals, refs, strict=False):
                    row = db.execute("""SELECT p.payload,j.id FROM performance_plans p
                        JOIN jobs j ON p.job_id=j.id WHERE p.id=? AND j.state='succeeded'""", (reference,)).fetchone()
                    if row is None:
                        break
                    ref, ref_job = json.loads(row[0]), row[1]
                    ref_cfg = ref["config"]
                    ref_same = {k: v for k, v in ref_cfg.items() if k not in {"research_strategy", "entry_signal_logic"}}
                    ref_rules = ref_cfg["research_strategy"]
                    if (ref_same != same or ref["batch"] != plan["batch"] or ref["baseline"] != plan["baseline"]
                            or ref["template"] != plan["template"] or ref_rules["entry_signals"] != [signal]
                            or ref["versions"].get(signal) != plan["versions"].get(signal)
                            or {k: v for k, v in ref_rules.items() if k != "entry_signals"}
                            != {k: v for k, v in cfg["research_strategy"].items() if k != "entry_signals"}):
                        break
                    reports.append(self.store.read_result(ref_job) or {})
                if len(reports) != len(refs):
                    continue
                try:
                    result = evaluate_candidate(self.store.read_result(report_job) or {}, reports,
                                                signal_count=len(signals), rules=SelectionRules(**plan["rules"]))
                    state = "research_only" if "local_inputs" in plan else ("pending" if result["status"] == "passed" else "not_retained")
                    stamp = now()
                    db.execute("INSERT OR IGNORE INTO performance_candidates VALUES (?,?,?,NULL,?,NULL)",
                               (key, state, json.dumps(result, ensure_ascii=False), stamp))
                    if db.execute("SELECT 1 FROM performance_candidates WHERE plan_id=?", (key,)).fetchone():
                        db.execute("INSERT OR REPLACE INTO performance_attempts VALUES (?,?, 'screened', ?,NULL)",
                                   (key, self._plan_attempt(db, key), stamp))
                except Exception as exc:
                    db.execute("INSERT OR REPLACE INTO performance_attempts VALUES (?,?, 'screening_failed', ?,?)",
                               (key, self._plan_attempt(db, key), now(), str(exc)))
                    raise

    @staticmethod
    def _plan_attempt(db, plan_id: str) -> int:
        row = db.execute("SELECT attempts FROM performance_plans WHERE id=?", (plan_id,)).fetchone()
        return max(1, int(row[0] or 0))

    def approve(self, plan_id: str, name: str, *, data_dir: Path, engine) -> dict:
        from app.api.strategy import StrategyCodeSaveRequest, save_strategy_code_core
        from app.backtest.snapshot import SnapshotDailySource
        from app.backtest.strategy import StrategyBacktestService, _normalize_signal_name
        from app.backtest.worker import _decode_backtest_config
        from app.services.performance_catalog import PerformanceCatalog
        from app.strategy import custom_signals

        catalog = PerformanceCatalog(self.store)
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT c.state,p.payload,p.job_id FROM performance_candidates c
                JOIN performance_plans p ON p.id=c.plan_id WHERE c.plan_id=?""", (plan_id,)).fetchone()
            if row is None:
                raise ResearchConflictError("候选不存在")
            previous = db.execute("SELECT strategy_id,job_id FROM performance_approvals WHERE plan_id=?",
                                  (plan_id,)).fetchone()
            if previous:
                return {"strategy_id": previous[0], "job_id": previous[1], "reused": True}
            plan, research_job = json.loads(row[1]), row[2]
            if "local_inputs" in plan:
                raise ResearchConflictError("现有数据研究结果不能批准入库")
            if row[0] != "pending":
                raise ResearchConflictError("只有待审核的达标候选可以批准")
            report = self.store.read_result(research_job) or {}
            stats = report.get("stats", {})
            if (stats.get("mode"), stats.get("full_kind")) != ("full", "candidate_execution"):
                raise ResearchConflictError("候选缺少可核实的全量研究报告")
            verify_dependencies(data_dir, plan["dependencies"])
            config = _decode_backtest_config(plan["config"])
            SnapshotDailySource.open(data_dir, config.snapshot).validate_config(config)
            definition = StrategyBacktestService(None, engine)._resolve_strategy_definition(config)
            columns = {_normalize_signal_name(v) for v in (*definition.entry_signals, *definition.exit_signals)}
            active = {custom_signals.resolve_column(s): s["id"] for s in custom_signals.load_all(data_dir)
                      if s.get("timeframe") != "intraday" and s.get("enabled") is not False}
            for column in columns:
                if column.startswith("csg_") and (column not in active or
                        f"user_data/custom_signals/{active[column]}.json" not in plan["dependencies"]):
                    raise ResearchConflictError(f"锁定信号版本无法恢复: {column}")

            strategy_id = f"custom_research_{plan_id}"
            name = name.strip() or " 且 ".join(definition.entry_signals)
            meta = {"id": strategy_id, "name": name, "tags": ["组合研究"], "limit": None,
                    "performance_research": {"plan_id": plan_id, **plan}}
            constants = {"BASIC_FILTER": {"enabled": False}, "ENTRY_SIGNAL_LOGIC": config.entry_signal_logic,
                         "REQUIRED_FEATURES": sorted(c for c in columns if c.startswith("csg_"))}
            constants.update({key.upper(): getattr(definition, key) for key in (
                "entry_signals", "exit_signals", "stop_loss", "take_profit", "trailing_stop",
                "trailing_take_profit_activate", "trailing_take_profit_drawdown", "max_hold_days",
            )})
            code = "import polars as pl\n\n" + f"META = {meta!r}\n"
            code += "".join(f"{key} = {value!r}\n" for key, value in constants.items())
            code += "\ndef filter(df, params):\n    return pl.lit(True)\n"
            path = data_dir / "strategies" / "custom" / f"{strategy_id}.py"
            # If a process stopped after the strategy save but before the SQLite commit,
            # resume only an identical write. Never overwrite an unrelated strategy.
            if path.exists():
                if path.read_text(encoding="utf-8") != code:
                    raise ResearchConflictError("正式策略文件已存在且与锁定候选不同")
                engine.reload()
                if engine.get(strategy_id).file_path != path:
                    raise ResearchConflictError("无法重新加载已保存的锁定候选")
            else:
                save_strategy_code_core(StrategyCodeSaveRequest(strategy_id=strategy_id, code=code), engine, data_dir)
            replay = {**plan["config"], "strategy_id": strategy_id, "research_strategy": None}
            job_id = uuid.uuid4().hex[:20]
            stamp = now()
            from app.services.remote_dispatch import dispatch_for_job

            db.execute("""INSERT INTO jobs (id,request_key,kind,state,config,created_at,dispatch)
                       VALUES (?,?,'strategy','queued',?,?,?)""",
                       (job_id, FORMAL_KEY_PREFIX + plan_id, json.dumps(replay, ensure_ascii=False), stamp,
                        dispatch_for_job("strategy", replay)))
            db.execute("INSERT INTO performance_attempts VALUES (?,1,'queued',?,NULL)",
                       ("formal:" + plan_id, stamp))
            db.execute("INSERT INTO performance_approvals VALUES (?,?,?,?,?)",
                       (plan_id, strategy_id, job_id, path.relative_to(data_dir).as_posix(), dependency_digest(path)))
            db.execute("UPDATE performance_candidates SET state='approved',reviewed_at=? WHERE plan_id=?",
                       (stamp, plan_id))
            catalog.bind_formal(db, data_dir, engine, strategy_id, job_id, plan["baseline"], stamp)
            db.commit()
        return {"strategy_id": strategy_id, "job_id": job_id, "reused": False}

    def formal_for_job(self, job_id: str) -> dict:
        with self.store.connection() as db:
            row = db.execute("""SELECT p.payload,a.strategy_id,a.source_path,a.source_digest,f.sequence
                FROM performance_approvals a JOIN performance_plans p ON p.id=a.plan_id
                JOIN performance_formal_checks f ON f.job_id=a.job_id WHERE a.job_id=?""",
                             (job_id,)).fetchone()
        if row is None:
            raise ResearchConflictError("找不到锁定的正式策略初检输入")
        plan = json.loads(row[0])
        return {"config": {**plan["config"], "strategy_id": row[1], "research_strategy": None},
                "dependencies": {**plan["dependencies"], row[2]: row[3]},
                "sequence": int(row[4])}

    def candidates(self) -> list[dict]:
        with self.store.connection() as db:
            rows = db.execute("""SELECT c.plan_id,c.state,c.evidence,c.submitted_at,p.job_id,p.payload,a.strategy_id,a.job_id
                FROM performance_candidates c JOIN performance_plans p ON p.id=c.plan_id
                LEFT JOIN performance_approvals a ON a.plan_id=c.plan_id
                WHERE c.state<>'not_retained' ORDER BY c.submitted_at ASC, c.plan_id LIMIT 100""")
            result = []
            for key, state, evidence, stamp, job, payload, strategy, formal_job in rows:
                locked = json.loads(payload)
                result.append({"id": key, "state": state, "submitted_at": stamp, "job_id": job,
                               "evidence": json.loads(evidence), "versions": locked["versions"],
                               "strategy_id": strategy, "formal_job_id": formal_job,
                               "locked_config": locked["config"],
                               "baselines": locked["baselines"], "template": locked["template"],
                               "baseline": locked["baseline"], "research_only": "local_inputs" in locked})
            self._attach_comparisons(db, result)
            return result

    def review(self, plan_id: str, action: str) -> None:
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state,previous_state FROM performance_candidates WHERE plan_id=?",
                             (plan_id,)).fetchone()
            if row is None:
                raise ResearchConflictError("候选不存在")
            state, previous = row
            if action == "reject" and state == "pending":
                next_state, previous = "rejected", None
            elif action == "archive" and state in {"pending", "rejected", "approved", "research_only"}:
                next_state, previous = "archived", state
            elif action == "restore" and state == "archived" and previous in {"pending", "rejected", "approved", "research_only"}:
                next_state, previous = previous, None
            else:
                raise ResearchConflictError("当前候选状态不允许该操作")
            db.execute("UPDATE performance_candidates SET state=?,previous_state=?,reviewed_at=? WHERE plan_id=?",
                       (next_state, previous, now(), plan_id))
            db.commit()
