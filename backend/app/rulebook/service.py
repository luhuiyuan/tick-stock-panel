"""全局过滤规则编排：从信号库注册、后台评估、人工确认/启停、迁移与总览。"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.rulebook.dsl import (
    build_signal_snapshot,
    signal_snapshot_hash,
    snapshot_fields,
    snapshot_hit_expr,
)
from app.rulebook.evaluator import FilterWindowAccumulator, judge_filter_candidate, sanitize
from app.rulebook.store import RulebookStore, now_iso
from app.rulebook.streaming import (
    data_version_for_range,
    iter_feature_chunks,
    list_trading_dates,
)
from app.strategy import custom_signals

logger = logging.getLogger(__name__)
_STATUS_CACHE_LOCK = threading.Lock()
_EVAL_GUARD = threading.Lock()
_EVALUATING: set[tuple[str, str]] = set()


def _catalog(data_dir: Path) -> dict[str, dict]:
    return {s["id"]: s for s in custom_signals.load_all(data_dir) if isinstance(s, dict) and s.get("id")}


def _snapshot_current_hash(data_dir: Path, signal_id: str, catalog: dict[str, dict] | None = None) -> str | None:
    cat = catalog if catalog is not None else _catalog(data_dir)
    sig = cat.get(signal_id)
    if sig is None:
        return None
    try:
        snap = build_signal_snapshot(sig, cat)
        return signal_snapshot_hash(snap)
    except ValueError:
        return None


def _parse_day(v: str | date | None) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


class RulebookService:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.store = RulebookStore(self.data_dir)
        self.store.ensure_initialized()
        try:
            self.store.archive_legacy_daily_files()
            self.migrate_legacy()
        except Exception:
            logger.exception("rulebook legacy migration failed")

    # ══ 设置 ══
    def get_settings(self) -> dict:
        return self.store.load_settings()

    def update_settings(self, updates: dict) -> dict:
        return self.store.save_settings(updates)

    # ══ 信号库引用与注册 ══
    def _snapshot_for(self, signal_id: str) -> tuple[dict, str]:
        cat = _catalog(self.data_dir)
        sig = cat.get(signal_id)
        if sig is None:
            raise ValueError(f"信号库中不存在信号: {signal_id}")
        snap = build_signal_snapshot(sig, cat)
        return snap, signal_snapshot_hash(snap)

    def list_rules(
        self,
        *,
        status: str | None = None,
        include_legacy: bool = False,
        source: str | None = None,
    ) -> list[dict]:
        cat = _catalog(self.data_dir)
        out: list[dict] = []
        for r in self.store.list_rules():
            if r.get("removed"):
                continue
            if r.get("legacy"):
                if not include_legacy:
                    continue
            else:
                if status and r.get("status") != status:
                    continue
                if source and r.get("source") != source:
                    continue
                cur = _snapshot_current_hash(self.data_dir, r.get("signal_id") or "", cat)
                r = {**r, "snapshot_outdated": bool(cur and cur != r.get("signal_version")),
                     "signal_missing": cur is None}
                r["removal_ratio"] = self._latest_removal_ratio(r)
            out.append(r)
        return out

    def _latest_removal_ratio(self, rule: dict) -> float | None:
        val = rule.get("validation") or {}
        dev = val.get("dev") or {}
        return (dev.get("removal") or {}).get("avg_removal_ratio") or val.get("avg_removal_ratio")

    def get_rule(self, rule_id: str, *, include_legacy: bool = True) -> dict | None:
        rule = self.store.get_rule(rule_id)
        if rule is not None and rule.get("legacy") and not include_legacy:
            return None
        if rule is not None and not rule.get("legacy"):
            cat = _catalog(self.data_dir)
            cur = _snapshot_current_hash(self.data_dir, rule.get("signal_id") or "", cat)
            rule = {**rule, "snapshot_outdated": bool(cur and cur != rule.get("signal_version")),
                    "signal_missing": cur is None}
            rule["removal_ratio"] = self._latest_removal_ratio(rule)
        return rule

    def register_rule(self, signal_id: str, *, source: str = "面板录入", background: bool = False) -> dict:
        if source not in ("面板录入", "MCP"):
            source = "面板录入"
        snap, version = self._snapshot_for(signal_id)
        with self.store.lock:
            state = self.store.load_state()
            for r in state["rules"]:
                if r.get("removed") or r.get("legacy"):
                    continue
                if r.get("signal_id") == signal_id and r.get("signal_version") == version:
                    raise ValueError(f"该信号已注册为过滤规则（状态：{r.get('status')}），无需重复注册")
            ts = now_iso()
            rule = {
                "rule_id": "fr_" + uuid.uuid4().hex[:10],
                "signal_id": signal_id,
                "signal_version": version,
                "signal_snapshot": snap,
                "status": "candidate",
                "evaluation_status": "pending",
                "validation": None,
                "created_at": ts,
                "updated_at": ts,
                "source": source,
                "confirmed_at": None,
                "confirmed_by": None,
            }
            state["rules"].append(rule)
            self.store.save_state(state)
        self.store.append_audit({
            "ts": now_iso(), "action": "register_filter_rule", "rule_id": rule["rule_id"],
            "signal_id": signal_id, "signal_version": version, "source": source,
            "status": rule["status"],
        })
        if background:
            self._start_background_eval(rule["rule_id"])
        return self.get_rule(rule["rule_id"]) or rule

    def submit_candidate(self, signal_id: str, *, source: str = "MCP", background: bool = True) -> dict:
        """MCP 提交候选：只引用信号库已有信号；相同信号版本重复提交直接复用，避免重试产生重复候选。"""
        if not isinstance(signal_id, str) or not signal_id:
            raise ValueError("signal_id 必填")
        _, version = self._snapshot_for(signal_id)
        with self.store.lock:
            state = self.store.load_state()
            for r in state["rules"]:
                if r.get("removed") or r.get("legacy"):
                    continue
                if (r.get("signal_id") == signal_id and r.get("signal_version") == version
                        and r.get("status") in ("candidate", "active")):
                    return {**r, "deduplicated": True}
        try:
            rule = self.register_rule(signal_id, source=source, background=False)
        except ValueError as e:
            if "已注册" in str(e):
                for r in self.list_rules(include_legacy=False):
                    if r.get("signal_id") == signal_id and r.get("signal_version") == version:
                        return {**r, "deduplicated": True}
            raise
        if background:
            self._start_background_eval(rule["rule_id"])
        return {**rule, "deduplicated": False}

    # ══ 评估 ══
    def _start_background_eval(self, rule_id: str) -> threading.Thread:
        # 标记 evaluating（在锁内），避免同一规则并发评估
        with self.store.lock:
            state = self.store.load_state()
            rec = next((r for r in state["rules"] if r.get("rule_id") == rule_id), None)
            if rec is None:
                raise KeyError(rule_id)
            if rec.get("evaluation_status") == "evaluating":
                return threading.Thread()
            rec["evaluation_status"] = "evaluating"
            rec["updated_at"] = now_iso()
            self.store.save_state(state)
        t = threading.Thread(target=self._evaluate_after_marked, args=(rule_id,),
                             name=f"filter-eval-{rule_id}", daemon=True)
        t.start()
        return t

    def _evaluate_after_marked(self, rule_id: str) -> None:
        try:
            self._evaluate_rule_unlocked(rule_id, already_marked=True)
        except Exception as e:
            logger.exception("filter rule background evaluation failed: %s", rule_id)
            with self.store.lock:
                state = self.store.load_state()
                rec = next((r for r in state["rules"] if r.get("rule_id") == rule_id), None)
                if rec is not None:
                    rec["evaluation_status"] = "failed"
                    rec["updated_at"] = now_iso()
                    rec["validation"] = {
                        "evaluation_id": "ev_" + uuid.uuid4().hex[:10],
                        "passed": False,
                        "reasons": [f"后台评估异常: {e}"],
                        "evaluated_at": now_iso(),
                        "error": str(e),
                    }
                    if rec.get("status") == "candidate":
                        rec["status"] = "rejected"
                    self.store.save_state(state)

    def evaluate_rule(self, rule_id: str) -> dict:
        return self._evaluate_rule_unlocked(rule_id, already_marked=False)

    def evaluate_rule_background(self, rule_id: str) -> dict:
        rec = self.store.get_rule(rule_id)
        if rec is None or rec.get("removed"):
            raise KeyError(rule_id)
        if rec.get("legacy") or not rec.get("signal_snapshot"):
            raise ValueError("历史遗留规则没有可评估的信号快照，仅保留只读记录")
        self._start_background_eval(rule_id)
        return self.get_rule(rule_id) or rec

    def _evaluate_rule_unlocked(self, rule_id: str, *, already_marked: bool) -> dict:
        with self.store.lock:
            state = self.store.load_state()
            rec = next((r for r in state["rules"] if r.get("rule_id") == rule_id), None)
            if rec is None or rec.get("removed"):
                raise KeyError(rule_id)
            if rec.get("legacy") or not rec.get("signal_snapshot"):
                raise ValueError("历史遗留规则没有可评估的信号快照，仅保留只读记录")
            snapshot = deepcopy(rec["signal_snapshot"])
            rule_source = rec.get("source")
            if not already_marked:
                rec["evaluation_status"] = "evaluating"
                rec["updated_at"] = now_iso()
                self.store.save_state(state)
        guard_key = (str(self.data_dir), rule_id)
        with _EVAL_GUARD:
            if already_marked is False and guard_key in _EVALUATING:
                raise ValueError("该规则正在评估中，请稍后再试")
            _EVALUATING.add(guard_key)
        try:
            cfg = self.store.load_settings()
            horizons = sorted({int(h) for h in cfg.get("horizons", [1, 5, 10, 20])}
                              | {int(cfg.get("main_horizon", 5))})
            main_horizon = int(cfg.get("main_horizon", 5))
            all_dates = list_trading_dates(self.data_dir)
            if not all_dates:
                raise ValueError("本地日线数据不足或为空")
            max_date = all_dates[-1]
            eval_start = max(all_dates[0], max_date - timedelta(days=int(int(cfg.get("eval_years", 5)) * 365.25)))
            eval_end = max_date
            hold_start = max(eval_end - timedelta(days=int(int(cfg.get("holdout_months", 6)) * 30.44)), eval_start)
            dev_end = hold_start - timedelta(days=1)
            if dev_end < eval_start:
                dev_end = eval_start

            # 其余已启用规则（候选自身若处于 active 也剔除）
            active_records = [
                r for r in self.store.list_rules(include_all=False)
                if r.get("rule_id") != rule_id and not r.get("legacy") and r.get("signal_snapshot")
            ]
            active_exprs: dict[str, pl.Expr] = {}
            needed = snapshot_fields(snapshot)
            for ar in active_records:
                try:
                    active_exprs[ar["rule_id"]] = snapshot_hit_expr(ar["signal_snapshot"])
                    needed |= snapshot_fields(ar["signal_snapshot"])
                except Exception as e:  # noqa: BLE001
                    logger.warning("skip active filter rule %s in evaluation: %s", ar.get("rule_id"), e)
            candidate_expr = snapshot_hit_expr(snapshot)
            dev_acc = FilterWindowAccumulator(
                candidate_expr, active_exprs, cfg,
                start=eval_start, end=dev_end, horizons=horizons, main_horizon=main_horizon,
            )
            hold_acc = FilterWindowAccumulator(
                candidate_expr, active_exprs, cfg,
                start=hold_start, end=eval_end, horizons=horizons, main_horizon=main_horizon,
            )
            window_dates = [d for d in all_dates if eval_start <= d <= eval_end]
            for _cs, _ce, chunk in iter_feature_chunks(self.data_dir, needed, window_dates, horizons=horizons):
                dev_acc.add(chunk)
                hold_acc.add(chunk)
                del chunk
            dev = dev_acc.finalize(window_label="dev", data_note=cfg.get("data_note", ""))
            holdout = hold_acc.finalize(window_label="holdout", data_note=cfg.get("data_note", ""))
            passed, reasons, checks = judge_filter_candidate(dev, holdout, cfg)
            dv = data_version_for_range(self.data_dir, eval_start, eval_end)
            thresholds = {
                "min_eval_samples": cfg.get("min_eval_samples"),
                "min_discrimination": cfg.get("min_discrimination"),
                "max_negative_month_ratio": cfg.get("max_negative_month_ratio"),
                "max_removal_ratio": cfg.get("max_removal_ratio"),
                "min_pool_size": cfg.get("min_pool_size"),
                "min_pool_ratio": cfg.get("min_pool_ratio"),
                "redundancy_threshold": cfg.get("redundancy_threshold"),
                "holdout_discrimination": 0.0,
            }
            evaluation_id = "ev_" + uuid.uuid4().hex[:10]
            ts = now_iso()
            report = sanitize({
                "evaluation_id": evaluation_id,
                "rule_id": rule_id,
                "signal_id": rec.get("signal_id"),
                "signal_version": signal_snapshot_hash(snapshot),
                "evaluated_at": ts,
                "passed": passed,
                "reasons": reasons,
                "checks": checks,
                "thresholds": thresholds,
                "eval_window": {
                    "start": str(eval_start), "dev_end": str(dev_end),
                    "holdout_start": str(hold_start), "end": str(eval_end),
                    "data_end": str(max_date),
                },
                "active_rules": sorted(active_exprs),
                "dev": dev,
                "holdout": holdout,
                "data_version": dv,
                "data_note": cfg.get("data_note", ""),
            })
            self.store.append_evaluation(report)
            summary = {
                "evaluation_id": evaluation_id,
                "passed": passed,
                "reasons": reasons,
                "warnings": checks.get("warnings") or [],
                "evaluated_at": ts,
                "signal_version": report["signal_version"],
                "avg_removal_ratio": (dev.get("removal") or {}).get("avg_removal_ratio"),
                "dev": dev,
                "holdout": holdout,
                "checks": checks,
                "thresholds": thresholds,
                "eval_window": report["eval_window"],
                "data_version": dv,
                "active_rules": report["active_rules"],
            }
            with self.store.lock:
                state = self.store.load_state()
                cur = next((r for r in state["rules"] if r.get("rule_id") == rule_id), None)
                if cur is None:
                    raise KeyError(rule_id)
                cur["validation"] = summary
                cur["evaluation_status"] = "done"
                cur["evaluated_at"] = ts
                cur["updated_at"] = ts
                if not cur.get("legacy") and cur.get("status") in ("candidate", "rejected"):
                    cur["status"] = "candidate" if passed else "rejected"
                self.store.save_state(state)
            self.store.append_audit({
                "ts": ts, "action": "evaluate_filter_rule", "rule_id": rule_id,
                "signal_id": rec.get("signal_id"), "passed": passed, "reasons": reasons,
                "evaluation_id": evaluation_id, "source": rule_source,
            })
            return self.get_rule(rule_id) or rec
        except Exception:
            with self.store.lock:
                state = self.store.load_state()
                cur = next((r for r in state["rules"] if r.get("rule_id") == rule_id), None)
                if cur is not None:
                    cur["evaluation_status"] = "failed"
                    cur["updated_at"] = now_iso()
                    self.store.save_state(state)
            raise
        finally:
            with _EVAL_GUARD:
                _EVALUATING.discard(guard_key)

    def evaluations_for(self, rule_id: str) -> list[dict]:
        return list(reversed(self.store.evaluations_for(rule_id)))

    # ══ 启停 / 确认 / 移除 ══
    def _update_rule(self, rule_id: str, updater) -> dict:
        with self.store.lock:
            state = self.store.load_state()
            rec = next((r for r in state["rules"] if r.get("rule_id") == rule_id), None)
            if rec is None or rec.get("removed"):
                raise KeyError(rule_id)
            if rec.get("legacy"):
                raise ValueError("历史遗留规则已停用，仅保留只读记录")
            updater(rec)
            rec["updated_at"] = now_iso()
            self.store.save_state(state)
            return self.get_rule(rule_id) or rec

    def confirm_candidate(self, rule_id: str, *, confirmed_by: str | None = None) -> dict:
        def _do(rec: dict):
            if rec.get("status") not in ("candidate",):
                raise ValueError(f"候选当前状态为 {rec.get('status')}，只有评估通过的候选才能确认生效")
            val = rec.get("validation") or {}
            if rec.get("evaluation_status") == "evaluating":
                raise ValueError("规则正在评估中，请等待评估完成")
            if not val.get("passed"):
                raise ValueError("规则评估尚未通过，不能确认生效")
            if val.get("signal_version") != rec.get("signal_version"):
                raise ValueError("评估结论与当前规则快照版本不一致，请重新评估")
            ts = now_iso()
            rec["status"] = "active"
            rec["confirmed_at"] = ts
            rec["confirmed_by"] = confirmed_by or "面板用户"
        rule = self._update_rule(rule_id, _do)
        self.store.append_audit({"ts": now_iso(), "action": "confirm_filter_rule", "rule_id": rule_id,
                                 "signal_id": rule.get("signal_id")})
        return rule

    def enable_rule(self, rule_id: str) -> dict:
        def _do(rec: dict):
            if rec.get("status") == "active":
                return
            if rec.get("status") == "disabled":
                rec["status"] = "active"
                rec["confirmed_at"] = rec.get("confirmed_at") or now_iso()
                return
            raise ValueError("候选规则需先评估通过并确认；被拒绝的规则请重新评估")
        rule = self._update_rule(rule_id, _do)
        self.store.append_audit({"ts": now_iso(), "action": "enable_filter_rule", "rule_id": rule_id,
                                 "signal_id": rule.get("signal_id")})
        return rule

    def disable_rule(self, rule_id: str) -> dict:
        def _do(rec: dict):
            if rec.get("status") != "active":
                raise ValueError("只有生效中的过滤规则可以停用")
            rec["status"] = "disabled"
            rec["disabled_at"] = now_iso()
        rule = self._update_rule(rule_id, _do)
        self.store.append_audit({"ts": now_iso(), "action": "disable_filter_rule", "rule_id": rule_id,
                                 "signal_id": rule.get("signal_id")})
        return rule

    def remove_rule(self, rule_id: str) -> dict:
        def _do(rec: dict):
            if rec.get("status") == "active":
                raise ValueError("生效中的规则请先停用再移除")
            rec["removed"] = True
            rec["removed_at"] = now_iso()
            if rec.get("status") == "candidate":
                rec["status"] = "rejected"
        rule = self._update_rule(rule_id, _do)
        self.store.append_audit({"ts": now_iso(), "action": "remove_filter_rule", "rule_id": rule_id,
                                 "signal_id": rule.get("signal_id")})
        return rule

    # ══ 存量迁移 ══
    def migrate_legacy(self) -> dict:
        """把旧规则库（种子规则/自定义条件规则/买卖/风控记录）迁移为 disabled + legacy 只读记录。

        可重复执行：按 legacy_key 去重，不覆盖已有记录，不删除旧文件与调权历史。
        """
        old_rules_path = self.store.legacy_rules_path
        old_candidates_path = self.store.legacy_candidates_path
        if not old_rules_path.is_file() and not old_candidates_path.is_file():
            return {"migrated": 0, "skipped": 0}
        try:
            old_rules = json.loads(old_rules_path.read_text(encoding="utf-8")).get("rules", []) if old_rules_path.is_file() else []
        except Exception:  # noqa: BLE001
            old_rules = []
        try:
            old_cands = json.loads(old_candidates_path.read_text(encoding="utf-8")).get("candidates", []) if old_candidates_path.is_file() else []
        except Exception:  # noqa: BLE001
            old_cands = []
        cand_by_rule: dict[str, list[dict]] = {}
        for c in old_cands:
            rid = (c.get("rule") or {}).get("id")
            if rid:
                cand_by_rule.setdefault(rid, []).append(c)

        migrated = 0
        skipped = 0
        with self.store.lock:
            state = self.store.load_state()
            existing_keys = {r.get("legacy_key") for r in state["rules"] if r.get("legacy_key")}
            ts = now_iso()
            def _add(key: str, old: dict, rule_def: dict, validation: dict | None):
                nonlocal migrated, skipped
                if key in existing_keys:
                    skipped += 1
                    return
                existing_keys.add(key)
                state["rules"].append({
                    "rule_id": "legacy_" + key[:32],
                    "signal_id": rule_def.get("id"),
                    "signal_version": "legacy",
                    "signal_snapshot": None,
                    "status": "disabled",
                    "legacy": True,
                    "legacy_key": key,
                    "legacy_type": rule_def.get("type"),
                    "legacy_status": old.get("status"),
                    "legacy_definition": rule_def,
                    "validation": validation,
                    "created_at": old.get("created_at") or ts,
                    "updated_at": ts,
                    "source": old.get("source") or "旧规则库",
                    "note": "历史规则库记录，已停用且不参与过滤，仅保留只读查看",
                })
                migrated += 1

            for r in old_rules:
                if not isinstance(r, dict) or not r.get("id"):
                    continue
                key = "rule:" + str(r["id"])
                cands = cand_by_rule.get(r["id"]) or []
                validation = None
                if cands:
                    latest = sorted(cands, key=lambda c: c.get("evaluated_at") or "")[-1]
                    validation = {
                        "evaluation_id": latest.get("candidate_id") or ("legacy_" + str(r["id"])),
                        "passed": latest.get("passed"),
                        "reasons": latest.get("reasons") or [],
                        "evaluated_at": latest.get("evaluated_at"),
                        "legacy_metrics": latest.get("metrics"),
                        "legacy_holdout_metrics": latest.get("holdout_metrics"),
                        "legacy_status": latest.get("status"),
                    }
                _add(key, r, r, validation)
            rule_ids = {r.get("id") for r in old_rules if isinstance(r, dict)}
            for c in old_cands:
                if not isinstance(c, dict):
                    continue
                rule_def = c.get("rule") or {}
                rid = rule_def.get("id")
                if rid in rule_ids:
                    continue  # 已随旧规则记录迁移并附带报告
                key = "candidate:" + str(c.get("candidate_id") or rid or uuid.uuid4().hex[:8])
                validation = {
                    "evaluation_id": c.get("candidate_id"),
                    "passed": c.get("passed"),
                    "reasons": c.get("reasons") or [],
                    "evaluated_at": c.get("evaluated_at"),
                    "legacy_metrics": c.get("metrics"),
                    "legacy_holdout_metrics": c.get("holdout_metrics"),
                    "legacy_status": c.get("status"),
                }
                _add(key, c, rule_def, validation)
            if migrated:
                state["legacy_migrated_at"] = ts
                self.store.save_state(state)
        if migrated:
            self.store.append_audit({"ts": now_iso(), "action": "migrate_legacy_filter_rules",
                                     "migrated": migrated, "skipped": skipped})
        return {"migrated": migrated, "skipped": skipped}

    # ══ 总览与数据状态 ══
    def overview(self) -> dict:
        raw_rules = [r for r in self.store.list_rules() if not r.get("removed")]
        active_rules = [r for r in raw_rules if not r.get("legacy") and r.get("status") == "active"]
        candidates = [r for r in raw_rules if not r.get("legacy") and r.get("status") == "candidate"]
        days = self.store.list_daily_days()
        latest_day = days[-1] if days else None
        daily = self.store.load_daily(latest_day) if latest_day else None
        return {
            "initialized": True,
            "rule_counts": {
                "total": len([r for r in raw_rules if not r.get("legacy")]),
                "active": len(active_rules),
                "candidate": len(candidates),
                "pending_confirm": sum(1 for r in candidates if (r.get("validation") or {}).get("passed")),
                "disabled": sum(1 for r in raw_rules if not r.get("legacy") and r.get("status") == "disabled"),
                "rejected": sum(1 for r in raw_rules if not r.get("legacy") and r.get("status") == "rejected"),
                "legacy": sum(1 for r in raw_rules if r.get("legacy")),
            },
            "latest_daily_date": latest_day,
            "daily_summary": None if not daily else {
                "date": daily.get("date"),
                "pool_count": len(daily.get("pool") or []),
                "rejected_count": len(daily.get("rejected") or daily.get("not_in_pool") or []),
                "universe_count": daily.get("universe_count"),
                "rejected_return_stats": daily.get("rejected_return_stats"),
                "active_rules": daily.get("active_rules") or [],
            },
            "data_status": self.data_status(),
            "settings": self.store.load_settings(),
        }

    def data_status(self) -> dict:
        daily_dir = self.data_dir / "kline_daily"
        try:
            with os.scandir(daily_dir) as it:
                names = sorted(e.name for e in it if e.name.startswith("date=") and e.is_dir())
        except OSError:
            names = []
        days = [name.split("=", 1)[-1] for name in names]
        try:
            with os.scandir(self.data_dir / "adj_factor") as it:
                adj_parts = sorted(Path(e.path) for e in it if e.name.endswith(".parquet") and e.is_file())
        except OSError:
            adj_parts = []
        industry = self.data_dir / "qatdx" / "industry.parquet"
        last_part = daily_dir / names[-1] / "part.parquet" if names else None
        file_sig = []
        for p in [*([last_part] if last_part is not None else []), *adj_parts, *([industry] if industry.exists() else [])]:
            try:
                st = p.stat()
                file_sig.append(f"{p}:{st.st_size}:{st.st_mtime_ns}")
            except OSError:
                file_sig.append(f"{p}:missing")
        sig = f"{len(names)}:{days[0] if days else ''}:{days[-1] if days else ''}:" + "|".join(file_sig)
        cache_path = self.store.root / "_data_status_cache.json"
        with _STATUS_CACHE_LOCK:
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                cached = {}
            if isinstance(cached, dict) and cached.get("sig") == sig and isinstance(cached.get("status"), dict):
                return cached["status"]
            rows = 0
            symbols = 0
            if names:
                try:
                    parts = [str(daily_dir / name / "part.parquet") for name in names]
                    lf = pl.scan_parquet(parts, extra_columns="ignore")
                    agg = lf.select(pl.len().alias("rows"), pl.col("symbol").n_unique().alias("symbols")).collect()
                    rows = int(agg["rows"][0] or 0)
                    symbols = int(agg["symbols"][0] or 0)
                except Exception as e:  # noqa: BLE001
                    logger.warning("rulebook data_status 聚合统计失败: %s", e)
            status = {
                "daily_rows": rows, "symbols": symbols,
                "first_date": days[0] if days else None, "last_date": days[-1] if days else None,
                "trading_days": len(days),
                "has_adj_factor": bool(adj_parts),
                "has_industry": industry.exists(),
                "note": "过滤规则只使用本地日线；数据源不提供历史 ST/停牌/退市/新股状态，评估结果存在口径限制。",
            }
            try:
                tmp = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps({"sig": sig, "status": status}, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, cache_path)
            except OSError as e:
                logger.warning("rulebook data_status 缓存写入失败: %s", e)
            return status