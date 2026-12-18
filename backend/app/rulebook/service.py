"""全局规则库编排：生命周期、候选评估、月度调权、版本与回滚。"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import uuid
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.rulebook.data import (
    add_forward_returns,
    build_features,
    load_adj_factors,
    load_raw_daily,
)
from app.rulebook.defaults import (
    WEIGHT_INIT,
    WEIGHT_MAX,
    WEIGHT_MIN,
    WEIGHT_STEP,
)
from app.rulebook.dsl import (
    future_leak_check,
    rule_fields,
    rule_hit_expr,
    validate_candidate_definition,
    variant_hash,
)
from app.rulebook.evaluator import judge_candidate, required_t_threshold
from app.rulebook.portfolio_review import run_portfolio_review_streaming
from app.rulebook.store import RulebookStore, now_iso
from app.rulebook.streaming import (
    HitCorrelationAccumulator,
    RuleStatsAccumulator,
    data_version_for_range,
    iter_feature_chunks,
    list_trading_dates,
)

logger = logging.getLogger(__name__)
_STATUS_CACHE_LOCK = threading.Lock()


def _parse_day(v: str | date | None) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


def _trading_dates(df: pl.DataFrame) -> list[date]:
    if df.is_empty() or "date" not in df.columns:
        return []
    return sorted({d if isinstance(d, date) else date.fromisoformat(str(d)[:10]) for d in df["date"].unique().to_list()})


def load_market_panel(
    data_dir: Path,
    rules: list[dict] | None = None,
    *,
    end: date | None = None,
    years: int | None = None,
    horizons: list[int] | None = None,
) -> tuple[pl.DataFrame, date | None, date | None, list[date]]:
    """加载本地日线并构造评估面板；返回 (features, eval_start, max_date, trading_dates)。"""
    rules = rules or []
    cfg_years = years or 5
    cfg_horizons = horizons or [1, 5, 10, 20]
    raw = load_raw_daily(data_dir, end=end)
    if raw.is_empty():
        return pl.DataFrame(), None, None, []
    dates = _trading_dates(raw)
    max_date = dates[-1]
    eval_start = max(dates[0], max_date - timedelta(days=int(cfg_years * 365.25)))
    needed: set[str] = set()
    for r in rules:
        if r.get("type") != "risk_sell":
            needed |= rule_fields(r)
    # 选池/未入池与交易需要的基础列
    needed |= {"avg_amount_5d", "is_tradable", "annual_vol_20d"}
    # 复用同一份原始日线，避免再把 5 年全市场读入第二遍导致 4GB 环境 OOM
    adj = load_adj_factors(data_dir)
    feats = build_features(raw, needed, adj, compact=True)
    del raw
    feats = add_forward_returns(feats, cfg_horizons)
    # 前向收益已算完，丢弃后续不再使用的 next_* 临时列以降低内存
    drop_cols = [c for c in ("next_open", "next_raw_open", "next_one_word_limit_up", "next_limit_up_price")
                 if c in feats.columns]
    if drop_cols:
        feats = feats.drop(drop_cols)
    feats = feats.filter(pl.col("date") >= eval_start)
    return feats, eval_start, max_date, dates


def load_daily_panel(
    data_dir: Path,
    rules: list[dict],
    *,
    as_of: date | None = None,
) -> tuple[pl.DataFrame, str | None, date | None, list[date]]:
    """每日清单专用轻量加载：只取目标日附近约 260 个自然日构造特征再截取当日。

    全市场 5 年面板在 4GB 内存环境下会 OOM；每日清单只依赖当日截面与最近
    60 日均线等滚动特征，因此读近一年窗口即可（含 as_of 历史日后的 35 天用于
    未入池后续收益成熟）。
    """
    root = Path(data_dir) / "kline_daily"
    if not root.exists():
        return pl.DataFrame(), None, None, []
    all_dates: list[date] = []
    for p in root.glob("date=*"):
        name = p.name[len("date="):]
        try:
            all_dates.append(date.fromisoformat(name))
        except ValueError:
            continue
    if not all_dates:
        return pl.DataFrame(), None, None, []
    all_dates.sort()
    max_date = all_dates[-1]
    target = min(as_of, max_date) if as_of is not None else max_date
    start = target - timedelta(days=260)
    end = None if as_of is None else target + timedelta(days=40)
    raw = load_raw_daily(data_dir, start=start, end=end)
    if raw.is_empty():
        return pl.DataFrame(), None, max_date, []
    dates = _trading_dates(raw)
    needed: set[str] = set()
    for r in rules:
        if r.get("type") != "risk_sell":
            needed |= rule_fields(r)
    needed |= {"avg_amount_5d", "is_tradable", "annual_vol_20d"}
    feats = build_features(raw, needed, load_adj_factors(data_dir))
    feats = add_forward_returns(feats, [1, 5, 10, 20])
    avail = [d for d in dates if d <= target]
    if not avail:
        return pl.DataFrame(), None, max_date, dates
    target_day = avail[-1]
    today = feats.filter(pl.col("date") == target_day)
    return today, target_day.isoformat(), max_date, dates


def _shift_mature_end(dates: list[date], offset: int) -> date | None:
    if not dates:
        return None
    idx = len(dates) - 1 - max(0, offset)
    return dates[idx] if idx >= 0 else dates[0]


def _holdout_split(dates: list[date], eval_end: date, months: int) -> tuple[date, date]:
    """开发窗结束日与留出窗开始日（自然月近似 30.44 天）。"""
    hold_start = eval_end - timedelta(days=int(months * 30.44))
    return hold_start - timedelta(days=1), hold_start



def _condition_fields(rules: list[dict]) -> set[str]:
    fields: set[str] = set()
    for r in rules:
        for c in r.get("conditions") or []:
            left = str(c.get("left") or "")
            if left:
                fields.add(left)
            right = c.get("right")
            if isinstance(right, str) and right.startswith("field:"):
                fields.add(right[len("field:"):])
    return fields


def slim_eval_panel(panel: pl.DataFrame, rules: list[dict], horizons: list[int]) -> pl.DataFrame:
    """裁剪评估/组合复核所需的最少列，控制全市场 5 年面板的峰值内存。"""
    if panel.is_empty():
        return panel
    cols = {"symbol", "date", "open", "high", "low", "close",
            "raw_open", "raw_high", "raw_low", "raw_close",
            "one_word_limit_up", "avg_amount_5d"}
    cols |= _condition_fields(rules)
    cols |= {f"fwd_{h}" for h in horizons}
    keep = [c for c in panel.columns if c in cols]
    return panel.select(keep)

def _correlation_hit(panel: pl.DataFrame, candidate: dict, active: list[dict], start: date, end: date, cfg: dict) -> tuple[float | None, str | None]:
    """候选与同类生效规则的命中序列相关系数。"""
    p = panel.filter((pl.col("date") >= start) & (pl.col("date") <= end))
    if p.is_empty():
        return None, None
    if "avg_amount_5d" in p.columns and float(cfg.get("liquidity_min_amount", 0) or 0) > 0:
        p = p.filter(pl.col("avg_amount_5d").fill_null(0) >= float(cfg["liquidity_min_amount"]))
    if p.is_empty():
        return None, None
    cand_hit_expr = rule_hit_expr(candidate)
    p = p.with_columns(cand_hit_expr.cast(pl.Int8).fill_null(0).alias("_cand_hit"))
    best: tuple[float | None, str | None] = (None, None)
    same_kind = "rule" if candidate.get("type") in ("hard_rule", "soft_rule") else "signal"
    for r in active:
        if r.get("id") == candidate.get("id") or r.get("status") != "active":
            continue
        rk = "rule" if r.get("type") in ("hard_rule", "soft_rule") else "signal"
        if rk != same_kind or r.get("type") == "risk_sell":
            continue
        try:
            p2 = p.with_columns(rule_hit_expr(r).cast(pl.Int8).fill_null(0).alias("_other_hit"))
            corr = p2.select(pl.corr("_cand_hit", "_other_hit")).item()
            if corr is not None and math.isfinite(float(corr)):
                corr = float(corr)
                if best[0] is None or corr > best[0]:
                    best = (corr, r.get("id"))
        except Exception:  # noqa: BLE001
            continue
    return best


class RulebookService:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.store = RulebookStore(self.data_dir)
        self.store.ensure_initialized()

    # ══ 规则库读取与生命周期 ══
    def get_settings(self) -> dict:
        return self.store.load_settings()

    def update_settings(self, updates: dict) -> dict:
        allowed = set(self.store.load_settings().keys())
        clean = {k: v for k, v in updates.items() if k in allowed and v is not None}
        return self.store.save_settings(clean)

    def list_rules(self, *, status: str | None = None, type: str | None = None) -> list[dict]:
        rules = self.store.list_rules()
        if status:
            rules = [r for r in rules if r.get("status") == status]
        if type:
            rules = [r for r in rules if r.get("type") == type]
        return rules

    def get_rule(self, rule_id: str) -> dict | None:
        return self.store.get_rule(rule_id)

    def set_rule_status(self, rule_id: str, status: str) -> dict:
        if status not in ("active", "disabled", "candidate"):
            raise ValueError("状态只能是 active / disabled / candidate")
        with self.store.lock:
            state = self.store.load_rules_state()
            target = next((r for r in state["rules"] if r["id"] == rule_id), None)
            if target is None:
                raise KeyError(rule_id)
            target["status"] = status
            target["updated_at"] = now_iso()
            if status == "active":
                target["activated_at"] = now_iso()
            self.store.save_rules_state(state)
            self._append_snapshot(f"manual_status:{rule_id}:{status}", None)
            return target

    def set_rule_locked(self, rule_id: str, locked: bool) -> dict:
        with self.store.lock:
            state = self.store.load_rules_state()
            target = next((r for r in state["rules"] if r["id"] == rule_id), None)
            if target is None:
                raise KeyError(rule_id)
            target["locked"] = bool(locked)
            target["updated_at"] = now_iso()
            self.store.save_rules_state(state)
            return target

    def set_rule_weight(self, rule_id: str, weight: float) -> dict:
        if not (WEIGHT_MIN <= weight <= WEIGHT_MAX):
            raise ValueError(f"权重必须在 {WEIGHT_MIN}~{WEIGHT_MAX} 之间")
        with self.store.lock:
            state = self.store.load_rules_state()
            target = next((r for r in state["rules"] if r["id"] == rule_id), None)
            if target is None:
                raise KeyError(rule_id)
            if target.get("type") == "hard_rule":
                raise ValueError("硬规则不参与权重")
            target["weight"] = round(float(weight), 2)
            target["updated_at"] = now_iso()
            self.store.save_rules_state(state)
            self._append_snapshot(f"manual_weight:{rule_id}:{weight}", None)
            return target

    # ══ 候选准入 ══
    def list_candidates(self, *, status: str | None = None, source: str | None = None) -> list[dict]:
        items = self.store.load_candidates()
        if status:
            items = [c for c in items if c.get("status") == status]
        if source:
            items = [c for c in items if (c.get("rule") or {}).get("source") == source]
        return list(reversed(items))

    def submit_candidate(self, payload: dict, source: str | None = None, *, background: bool = False) -> dict:
        rule_raw = deepcopy(payload.get("rule") if isinstance(payload.get("rule"), dict) else payload)
        if source:
            rule_raw["source"] = source
        if not rule_raw.get("id"):
            rule_raw["id"] = "r_" + uuid.uuid4().hex[:8]
        if not rule_raw.get("name"):
            rule_raw["name"] = rule_raw["id"]
        rule_raw.setdefault("source", "面板录入")
        rule_raw.setdefault("status", "candidate")
        rule_raw.setdefault("weight", WEIGHT_INIT)
        rule_raw.setdefault("locked", False)
        normalized = validate_candidate_definition(rule_raw)
        leaks = future_leak_check(normalized)
        if leaks:
            raise ValueError("未来函数/数据范围检查未通过: " + "；".join(leaks))
        # 不允许覆盖已有生效规则 id
        if self.store.get_rule(normalized["id"]) is not None:
            raise ValueError(f"规则 id 已存在: {normalized['id']}")
        ts = now_iso()
        normalized.update({"status": "candidate", "weight": WEIGHT_INIT, "version": 1,
                           "created_at": ts, "updated_at": ts, "source": rule_raw["source"]})
        candidate = {
            "candidate_id": "cand_" + uuid.uuid4().hex[:10],
            "rule": normalized,
            "status": "pending_eval",
            "created_at": ts,
            "evaluated_at": None,
            "decided_at": None,
            "metrics": None,
            "holdout_metrics": None,
            "portfolio_review": None,
            "data_version": None,
            "thresholds": None,
            "passed": None,
            "reasons": [],
            "correlation": None,
            "variant_hash": variant_hash(normalized),
            "source": normalized["source"],
        }
        with self.store.lock:
            items = self.store.load_candidates()
            items.append(candidate)
            self.store.save_candidates(items)
        if background:
            # MCP 等短超时调用方：立即返回 pending_eval，后台完成单规则统计与组合复核
            self.store.append_audit({
                "ts": now_iso(), "action": "submit_candidate", "rule_id": normalized["id"],
                "candidate_id": candidate["candidate_id"], "source": normalized["source"],
                "status": candidate["status"], "passed": None, "reasons": [],
            })
            t = threading.Thread(
                target=self._evaluate_candidate_safely,
                args=(candidate["candidate_id"],),
                name=f"rulebook-eval-{candidate['candidate_id']}",
                daemon=True,
            )
            t.start()
            return candidate
        result = self.evaluate_candidate(candidate["candidate_id"])
        self.store.append_audit({
            "ts": now_iso(), "action": "submit_candidate", "rule_id": normalized["id"],
            "candidate_id": result.get("candidate_id"), "source": normalized["source"],
            "status": result.get("status"), "passed": result.get("passed"),
            "reasons": result.get("reasons") or [],
        })
        return result

    def _evaluate_candidate_safely(self, candidate_id: str) -> None:
        try:
            self.evaluate_candidate(candidate_id)
        except Exception as e:
            logger.exception("rulebook background candidate evaluation failed: %s", candidate_id)
            self._finish_candidate_eval(candidate_id, {
                "status": "rejected", "passed": False, "evaluated_at": now_iso(),
                "reasons": [f"后台评估异常: {e}"], "evaluation_error": f"后台评估异常: {e}",
            })

    def _finish_candidate_eval(self, candidate_id: str, updates: dict) -> dict:
        with self.store.lock:
            items = self.store.load_candidates()
            cand = next((c for c in items if c["candidate_id"] == candidate_id), None)
            if cand is None:
                raise KeyError(candidate_id)
            cand.update(updates)
            self.store.save_candidates(items)
            result = deepcopy(cand)
            self.store.append_audit({
                "ts": now_iso(), "action": "evaluate_candidate",
                "rule_id": (result.get("rule") or {}).get("id"),
                "candidate_id": candidate_id, "source": result.get("source"),
                "status": result.get("status"), "passed": result.get("passed"),
                "reasons": result.get("reasons") or [],
            })
            return result

    def evaluate_candidate(self, candidate_id: str) -> dict:
        # 只在读取/写入候选与规则快照时短暂持锁；分块统计与组合复核在锁外执行，
        # 避免数分钟的全市场评估阻塞所有 /api/rulebook 读写接口。
        with self.store.lock:
            items = self.store.load_candidates()
            cand = next((c for c in items if c["candidate_id"] == candidate_id), None)
            if cand is None:
                raise KeyError(candidate_id)
            rule = deepcopy(cand["rule"])
            cfg = self.store.load_settings()
            attempts = self.store.record_attempt(cand.get("variant_hash") or variant_hash(rule))
            total_attempts = int(attempts.get("total", 1))
            active_rules = self.store.list_rules(include_all=False)
            cand["status"] = "evaluating"
            self.store.save_candidates(items)
        horizons = list(cfg.get("horizons", [1, 5, 10, 20]))
        all_dates = list_trading_dates(self.data_dir)
        thresholds_base = {"required_t": required_t_threshold(cfg, total_attempts), "total_attempts": total_attempts}
        if not all_dates:
            return self._finish_candidate_eval(candidate_id, {
                "status": "rejected", "passed": False, "evaluated_at": now_iso(),
                "reasons": ["本地日线数据不足或为空，请先回补 QAtdx 历史行情"],
                "metrics": None, "holdout_metrics": None, "thresholds": thresholds_base,
            })
        max_date = all_dates[-1]
        eval_start = max(all_dates[0], max_date - timedelta(days=int(int(cfg.get("eval_years", 5)) * 365.25)))
        offset = int(cfg.get("mature_offset", 5))
        eval_end = _shift_mature_end(all_dates, offset) or max_date
        if eval_end <= eval_start:
            eval_end = max_date
        dev_end, hold_start = _holdout_split(all_dates, eval_end, int(cfg.get("holdout_months", 6)))
        hold_start = max(hold_start, eval_start)
        dev_end = max(dev_end, eval_start)
        horizon = int(cfg.get("default_hold_days", 5))
        dv = data_version_for_range(self.data_dir, eval_start, eval_end)
        window_dates = [d for d in all_dates if eval_start <= d <= eval_end]
        acc_dev = RuleStatsAccumulator(rule, cfg, start=eval_start, end=dev_end, horizon=horizon)
        acc_hold = RuleStatsAccumulator(rule, cfg, start=hold_start, end=eval_end, horizon=horizon)
        corr_acc = HitCorrelationAccumulator(rule, active_rules, eval_start, eval_end, cfg)
        eval_rules = [rule, *active_rules]
        try:
            for _cs, _ce, chunk in iter_feature_chunks(self.data_dir, eval_rules, window_dates, horizons=horizons):
                acc_dev.add(chunk)
                acc_hold.add(chunk)
                corr_acc.add(chunk)
                del chunk
        except Exception as e:
            logger.exception("rulebook chunked evaluate failed")
            return self._finish_candidate_eval(candidate_id, {
                "status": "rejected", "passed": False, "evaluated_at": now_iso(),
                "reasons": [f"分块评估失败: {e}"],
                "metrics": None, "holdout_metrics": None, "thresholds": thresholds_base,
                "evaluation_error": f"分块评估失败: {e}",
            })
        metrics = acc_dev.finalize()
        holdout = acc_hold.finalize()
        try:
            portfolio_review = run_portfolio_review_streaming(
                self.data_dir, rule, active_rules, cfg,
                start=eval_start, end=dev_end,
            )
        except Exception as e:
            logger.exception("rulebook portfolio review failed")
            portfolio_review = {"status": "skipped", "reason": f"组合回测复核异常: {e}", "metrics": {}}
        passed, reasons, thresholds = judge_candidate(
            rule, metrics, holdout, cfg, total_attempts, portfolio=portfolio_review,
        )
        corr_val, corr_with = corr_acc.result()
        if corr_val is not None and corr_val >= float(cfg.get("correlation_threshold", 0.85)):
            passed = False
            reasons = [*list(reasons), f"与已生效规则 {corr_with} 命中序列高度相关({corr_val:.2f})，需合并或只保留更优者"]
        active_hashes = {variant_hash(r): r["id"] for r in active_rules}
        current_vhash = cand.get("variant_hash") or variant_hash(rule)
        if current_vhash in active_hashes:
            passed = False
            reasons = [*reasons, f"与已生效规则 {active_hashes[current_vhash]} 定义相同（变体重复）"]
        return self._finish_candidate_eval(candidate_id, {
            "metrics": metrics,
            "holdout_metrics": holdout,
            "portfolio_review": portfolio_review,
            "data_version": dv,
            "thresholds": thresholds,
            "passed": passed,
            "reasons": reasons if not passed else [],
            "correlation": {"max_corr": corr_val, "with_rule": corr_with},
            "status": "pending_confirm" if passed else "rejected",
            "evaluated_at": now_iso(),
            "eval_window": {"start": str(eval_start), "dev_end": str(dev_end), "holdout_start": str(hold_start),
                            "end": str(eval_end), "data_end": str(max_date), "mature_offset": offset,
                            "data_version": dv},
        })

    def confirm_candidate(self, candidate_id: str) -> dict:
        with self.store.lock:
            items = self.store.load_candidates()
            cand = next((c for c in items if c["candidate_id"] == candidate_id), None)
            if cand is None:
                raise KeyError(candidate_id)
            if cand.get("status") != "pending_confirm":
                raise ValueError(f"候选当前状态为 {cand.get('status')}，只有评估达标待确认的候选才能确认生效")
            rule = deepcopy(cand["rule"])
            state = self.store.load_rules_state()
            if any(r["id"] == rule["id"] for r in state["rules"]):
                raise ValueError(f"规则 id 已存在: {rule['id']}")
            ts = now_iso()
            rule.update({
                "status": "active", "weight": WEIGHT_INIT, "version": 1,
                "created_at": ts, "updated_at": ts, "activated_at": ts,
                "evolution": {},
            })
            state["rules"].append(rule)
            self.store.save_rules_state(state)
            cand["status"] = "active"
            cand["decided_at"] = ts
            self.store.save_candidates(items)
            self._append_snapshot(f"candidate_approved:{candidate_id}", None)
            self.store.append_audit({"ts": ts, "action": "confirm_candidate", "candidate_id": candidate_id,
                                     "rule_id": rule["id"], "source": cand.get("source")})
            return cand

    def reject_candidate(self, candidate_id: str) -> dict:
        with self.store.lock:
            items = self.store.load_candidates()
            cand = next((c for c in items if c["candidate_id"] == candidate_id), None)
            if cand is None:
                raise KeyError(candidate_id)
            cand["status"] = "rejected_by_user"
            cand["decided_at"] = now_iso()
            self.store.save_candidates(items)
            self.store.append_audit({"ts": cand["decided_at"], "action": "reject_candidate",
                                     "candidate_id": candidate_id, "rule_id": cand["rule"].get("id")})
            return cand

    # ══ 月度权重进化 ══
    def _append_snapshot(self, reason: str, rows: list[dict] | None, window: dict | None = None) -> dict:
        state = self.store.load_rules_state()
        version = {
            "id": "v_" + uuid.uuid4().hex[:10],
            "created_at": now_iso(),
            "reason": reason,
            "window": window,
            "rows": rows or [],
            "snapshot": {r["id"]: {"weight": r.get("weight", 1.0), "status": r.get("status", "active")}
                         for r in state["rules"]},
        }
        self.store.append_version(version)
        return version

    def list_versions(self) -> list[dict]:
        return list(reversed(self.store.load_versions()))

    def rollback_version(self, version_id: str) -> dict:
        versions = self.store.load_versions()
        target = next((v for v in versions if v.get("id") == version_id), None)
        if target is None:
            raise KeyError(version_id)
        with self.store.lock:
            state = self.store.load_rules_state()
            snap = target.get("snapshot") or {}
            for r in state["rules"]:
                if r["id"] in snap and r.get("type") != "hard_rule":
                    r["weight"] = snap[r["id"]].get("weight", r.get("weight", 1.0))
                if r["id"] in snap:
                    r["status"] = snap[r["id"]].get("status", r.get("status"))
                r["updated_at"] = now_iso()
            self.store.save_rules_state(state)
            return self._append_snapshot(f"rollback:{version_id}", None, None)

    def run_evolution(self, *, trigger: str = "manual", as_of: str | date | None = None) -> dict:
        cfg = self.store.load_settings()
        as_of_day = _parse_day(as_of)
        with self.store.lock:
            state = self.store.load_rules_state()
        rules = state["rules"]
        active = [r for r in rules if r.get("status") == "active"]
        if not active:
            raise ValueError("没有生效规则可评估")
        horizons = list(cfg.get("horizons", [1, 5, 10, 20]))
        all_dates = list_trading_dates(self.data_dir)
        if as_of_day is not None:
            all_dates = [d for d in all_dates if d <= as_of_day]
        if not all_dates:
            raise ValueError("本地日线数据不足，无法执行月度评估")
        max_date = all_dates[-1]
        eval_end = _shift_mature_end(all_dates, int(cfg.get("mature_offset", 5))) or max_date
        usable_dates = [d for d in all_dates if d <= eval_end]
        main_w = int(cfg.get("main_window", 60))
        aux_w = int(cfg.get("aux_window", 20))
        if not usable_dates:
            raise ValueError("没有满足持有期成熟条件的交易日")
        main_start = usable_dates[-main_w] if len(usable_dates) >= main_w else usable_dates[0]
        aux_start = usable_dates[-aux_w] if len(usable_dates) >= aux_w else usable_dates[0]
        horizon = int(cfg.get("default_hold_days", 5))
        min_monthly = int(cfg.get("min_monthly_samples", 10))
        rows: list[dict] = []
        evals: dict[str, tuple[dict, dict]] = {}
        # 分块加载并增量累计（仅需最近约 60 个交易日的评估窗口与预热）
        active_rules = [r for r in active if r.get("type") != "risk_sell"]
        main_acc = {r["id"]: RuleStatsAccumulator(r, cfg, start=main_start, end=eval_end, horizon=horizon) for r in active_rules}
        aux_acc = {r["id"]: RuleStatsAccumulator(r, cfg, start=aux_start, end=eval_end, horizon=horizon) for r in active_rules}
        window_dates = [d for d in all_dates if main_start <= d <= eval_end]
        for _cs, _ce, chunk in iter_feature_chunks(self.data_dir, active_rules, window_dates, horizons=horizons):
            for r in active_rules:
                main_acc[r["id"]].add(chunk)
                aux_acc[r["id"]].add(chunk)
            del chunk
        # 1) 单条独立评估
        for r in active:
            if r.get("type") == "risk_sell":
                continue
            m_main = main_acc[r["id"]].finalize()
            m_aux = aux_acc[r["id"]].finalize()
            evals[r["id"]] = (m_main, m_aux)
            if r.get("type") == "hard_rule" or r.get("type") == "soft_rule":
                primary = m_main.get("discrimination")
            else:
                primary = m_main.get("primary_return")
            r["_primary"] = primary
            r["_samples"] = int(m_main.get("sample_count") or 0)
            r["_aux_primary"] = (m_aux.get("discrimination") if r.get("type") in ("hard_rule", "soft_rule") else m_aux.get("primary_return"))
            r["_metrics"] = m_main
        # 2) 分组排名
        for group_types in (("soft_rule",), ("buy_signal", "sell_signal")):
            members = [r for r in active if r.get("type") in group_types]
            eligible = [r for r in members if r["_samples"] >= min_monthly and r["_primary"] is not None]
            eligible.sort(key=lambda r: (r["_primary"] if r["_primary"] is not None else -1e9), reverse=True)
            n = len(eligible)
            n_top = max(1, math.ceil(n * float(cfg.get("top_pct", 0.3)))) if n else 0
            n_bot = max(1, math.ceil(n * float(cfg.get("bottom_pct", 0.3)))) if n else 0
            for idx, r in enumerate(eligible):
                rank = idx + 1
                primary = r["_primary"]
                in_top = idx < n_top
                in_bot = idx >= max(0, n - n_bot)
                direction = "hold"
                if in_top and primary is not None and primary > 0:
                    direction = "up"
                elif in_bot and primary is not None and primary < 0:
                    direction = "down"
                evo = dict(r.get("evolution") or {})
                before = float(r.get("weight", WEIGHT_INIT))
                action = "hold"
                reason = ""
                # 连续同向确认
                if direction in ("up", "down"):
                    if evo.get("streak_dir") == direction:
                        evo["streak_count"] = int(evo.get("streak_count", 0)) + 1
                    else:
                        evo["streak_dir"] = direction
                        evo["streak_count"] = 1
                    if evo["streak_count"] >= int(cfg.get("confirm_months", 2)):
                        delta = WEIGHT_STEP if direction == "up" else -WEIGHT_STEP
                        after = round(min(WEIGHT_MAX, max(WEIGHT_MIN, before + delta)), 2)
                        action = direction if after != before else "hold"
                        if action == "hold":
                            reason = "权重已到边界"
                        r["weight"] = after
                        evo["streak_count"] = 0
                else:
                    evo["streak_dir"] = None
                    evo["streak_count"] = 0
                # 尾部连续 & 极端亏损停用
                tail_cnt = int(evo.get("tail_streak", 0)) + 1 if in_bot else 0
                evo["tail_streak"] = tail_cnt
                extreme = (
                    r.get("type") in ("buy_signal", "sell_signal")
                    and primary is not None and primary <= -float(cfg.get("extreme_drop_pct", 0.05))
                    and r["_samples"] >= int(cfg.get("min_signal_samples", 10))
                )
                if tail_cnt >= int(cfg.get("disable_tail_months", 2)) or extreme:
                    r["status"] = "disabled"
                    r["disabled_reason"] = "连续排名后 30% 自动停用" if tail_cnt >= int(cfg.get("disable_tail_months", 2)) else "单月触发后平均跌幅达到极端阈值"
                    r["disabled_at"] = now_iso()
                    action = "disabled"
                    after = before
                    r["weight"] = before
                    reason = r["disabled_reason"]
                r["evolution"] = evo
                r["updated_at"] = now_iso()
                rows.append({
                    "rule_id": r["id"], "name": r.get("name"), "type": r.get("type"),
                    "weight_before": before, "weight_after": float(r.get("weight", before)),
                    "primary": primary, "aux_primary": r["_aux_primary"],
                    "rank": rank, "rank_total": n, "samples": r["_samples"],
                    "in_top": in_top, "in_bottom": in_bot, "direction": direction,
                    "action": action, "reason": reason,
                    "streak_dir": evo.get("streak_dir"), "streak_count": evo.get("streak_count"),
                    "tail_streak": tail_cnt,
                })
            # 样本不足成员
            for r in members:
                if r in eligible:
                    continue
                rows.append({
                    "rule_id": r["id"], "name": r.get("name"), "type": r.get("type"),
                    "weight_before": float(r.get("weight", WEIGHT_INIT)),
                    "weight_after": float(r.get("weight", WEIGHT_INIT)),
                    "primary": r.get("_primary"), "aux_primary": r.get("_aux_primary"),
                    "rank": None, "rank_total": n, "samples": r.get("_samples", 0),
                    "in_top": False, "in_bottom": False, "direction": "hold",
                    "action": "low_sample", "reason": f"样本量不足({r.get('_samples', 0)}<{min_monthly})",
                })
        # 3) 硬规则只做区分度为负的连续停用（锁定保护）
        for r in active:
            if r.get("type") != "hard_rule":
                continue
            primary = r.get("_primary")
            evo = dict(r.get("evolution") or {})
            neg = int(evo.get("hard_neg_streak", 0)) + 1 if (primary is not None and primary < 0) else 0
            evo["hard_neg_streak"] = neg
            action = "hold"
            reason = ""
            after = float(r.get("weight", WEIGHT_INIT))
            if neg >= int(cfg.get("disable_tail_months", 2)):
                if r.get("locked"):
                    action = "hold"
                    reason = "硬规则已锁定，记录负区分度但不停用"
                else:
                    r["status"] = "disabled"
                    r["disabled_reason"] = "连续区分度为负自动停用"
                    r["disabled_at"] = now_iso()
                    action = "disabled"
                    reason = r["disabled_reason"]
            r["evolution"] = evo
            r["updated_at"] = now_iso()
            rows.append({
                "rule_id": r["id"], "name": r.get("name"), "type": r.get("type"),
                "weight_before": after, "weight_after": after,
                "primary": primary, "aux_primary": r.get("_aux_primary"),
                "rank": None, "rank_total": None, "samples": r.get("_samples", 0),
                "in_top": False, "in_bottom": False, "direction": "hold",
                "action": action, "reason": reason or ("锁定" if r.get("locked") else ""),
                "neg_streak": neg,
            })
        # 清理临时字段
        for r in rules:
            for k in ("_primary", "_samples", "_aux_primary", "_metrics"):
                r.pop(k, None)
        window = {
            "main_start": str(main_start), "aux_start": str(aux_start), "end": str(eval_end),
            "data_end": str(max_date), "main_window": main_w, "aux_window": aux_w,
            "mature_offset": int(cfg.get("mature_offset", 5)),
        }
        with self.store.lock:
            self.store.save_rules_state(state)
            version = self._append_snapshot(f"evolution:{trigger}", rows, window)
        from app.rulebook.notify import notify_evolution

        notify_evolution(cfg, version, rows)
        return {"version": version, "rows": rows, "window": window}

    # ══ 总览 ══
    def overview(self, day: str | None = None) -> dict:
        rules = self.store.list_rules()
        cfg = self.store.load_settings()
        days = self.store.list_daily_days()
        latest_day = day or (days[-1] if days else None)
        daily = self.store.load_daily(latest_day) if latest_day else None
        versions = self.store.load_versions()
        portfolio = self.portfolio_snapshot()
        return {
            "initialized": True,
            "rule_counts": {
                "total": len(rules),
                "active": sum(1 for r in rules if r.get("status") == "active"),
                "candidate": sum(1 for r in rules if r.get("status") == "candidate"),
                "disabled": sum(1 for r in rules if r.get("status") == "disabled"),
                "by_type": {
                    t: sum(1 for r in rules if r.get("type") == t)
                    for t in ("hard_rule", "soft_rule", "buy_signal", "sell_signal", "risk_sell")
                },
            },
            "candidate_counts": {
                "pending_confirm": sum(1 for c in self.store.load_candidates() if c.get("status") == "pending_confirm"),
                "rejected": sum(1 for c in self.store.load_candidates() if c.get("status") == "rejected"),
            },
            "latest_daily_date": latest_day,
            "daily_summary": None if not daily else {
                "date": daily.get("date"), "pool_count": len(daily.get("pool") or []),
                "not_in_pool_count": len(daily.get("not_in_pool") or []),
                "signal_count": len(daily.get("signals") or []),
                "not_in_pool_stats": daily.get("not_in_pool_stats"),
            },
            "latest_version": versions[-1] if versions else None,
            "portfolio": {
                "nav": portfolio.get("nav_summary", {}),
                "positions": len(portfolio.get("positions") or {}),
            },
            "data_status": self.data_status(),
            "settings": cfg,
        }

    def portfolio_snapshot(self) -> dict:
        from app.rulebook.daily import portfolio_report

        return portfolio_report(self.store)

    def data_status(self) -> dict:
        """返回本地日线数据规模；按分区文件签名缓存，避免总览轮询反复全量扫描。

        只用分区文件名给出交易日列表，用惰性聚合统计行数与股票数（不把 600 万行载入内存），
        结果写入规则库目录；只有当分区块或复权/行业文件变化时才重新扫描。
        """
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
        has_adj = bool(adj_parts)
        has_industry = industry.exists()
        file_sig = []
        last_part = daily_dir / names[-1] / "part.parquet" if names else None
        for p in [*([last_part] if last_part is not None else []), *adj_parts, *([industry] if has_industry else [])]:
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
                    rows = int(lf.select(pl.len()).collect().item())
                    symbols = int(lf.select(pl.col("symbol").n_unique()).collect().item())
                except Exception as e:  # noqa: BLE001
                    logger.warning("rulebook data_status 聚合统计失败: %s", e)
            status = {
                "daily_rows": rows, "symbols": symbols,
                "first_date": days[0] if days else None, "last_date": days[-1] if days else None,
                "trading_days": len(days),
                "has_adj_factor": has_adj,
                "has_industry": has_industry,
                "note": "规则库只使用本地日线；数据不足时请先在「数据准备」中回补 QAtdx 日线/复权因子。",
            }
            try:
                tmp = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps({"sig": sig, "status": status}, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, cache_path)
            except OSError as e:
                logger.warning("rulebook data_status 缓存写入失败: %s", e)
            return status
