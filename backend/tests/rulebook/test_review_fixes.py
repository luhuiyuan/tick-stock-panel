from __future__ import annotations

import json
import threading
import time
from datetime import date
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import rulebook as rulebook_api
from app.rulebook import data_prep
from app.rulebook.daily import _effective_risk, _signal_risk_overrides
from app.rulebook.evaluator import evaluate_rule
from app.rulebook.service import RulebookService
from app.rulebook.streaming import RuleStatsAccumulator
from app.services import api_tokens, preferences
from app.services.backtest_job_store import BacktestJobStore
from app.services.research_access import ResearchTasks
from tests.rulebook.test_rulebook_flow import _metric_frame


def _cfg() -> dict:
    return {
        "liquidity_min_amount": 2e7, "horizons": [1, 5, 10, 20],
        "commission_pct": 0.00025, "stamp_tax_pct": 0.001, "slippage_pct": 0.002,
        "data_note": "",
    }


def test_streaming_matches_evaluate_rule_on_layers_and_signal_horizon_samples():
    df = _metric_frame()
    # 制造 fwd_1 缺失但主窗口 fwd_5 仍有效，覆盖持有期 samples 计数口径
    df = df.with_columns(
        pl.when(pl.int_range(0, pl.len()) % 7 == 0).then(None).otherwise(pl.col("fwd_1")).alias("fwd_1")
    )
    cfg = _cfg()
    soft = {"id": "s", "name": "s", "type": "soft_rule", "threshold": 1.0,
            "conditions": [{"left": "vol_ratio_5d", "op": ">=", "right": "1.5", "weight": 1.0}]}
    full = evaluate_rule(df, soft, cfg, horizon=5)
    acc = RuleStatsAccumulator(soft, cfg, start=df["date"].min(), end=df["date"].max(), horizon=5)
    acc.add(df)
    stream = acc.finalize()
    assert stream["layer_returns"] == full["layer_returns"]
    assert stream["discrimination"] == pytest.approx(full["discrimination"], abs=1e-12)

    buy = {"id": "b", "name": "b", "type": "buy_signal",
           "conditions": [{"left": "vol_ratio_5d", "op": ">=", "right": "1.5"}]}
    full_b = evaluate_rule(df, buy, cfg, horizon=5)
    acc_b = RuleStatsAccumulator(buy, cfg, start=df["date"].min(), end=df["date"].max(), horizon=5)
    acc_b.add(df)
    stream_b = acc_b.finalize()
    for h in (1, 5, 10, 20):
        assert stream_b["horizons"][str(h)]["samples"] == full_b["horizons"][str(h)]["samples"]
        assert stream_b["horizons"][str(h)]["mean_return"] == pytest.approx(
            full_b["horizons"][str(h)]["mean_return"] or 0.0, abs=1e-12
        )


def test_overview_data_status_uses_lightweight_scan_and_cache(market_dir, monkeypatch):
    svc = RulebookService(market_dir)
    # overview 不允许走全量 load_raw_daily
    def _boom(*args, **kwargs):
        raise AssertionError("overview 不应全量读取日线")

    monkeypatch.setattr("app.rulebook.service.load_raw_daily", _boom)
    ov = svc.overview()
    st = ov["data_status"]
    assert st["daily_rows"] > 0 and st["symbols"] == 3 and st["last_date"] == "2026-12-18"
    first_mtime = (svc.store.root / "_data_status_cache.json").stat().st_mtime_ns
    time.sleep(0.01)
    ov2 = svc.overview()
    assert ov2["data_status"]["daily_rows"] == st["daily_rows"]
    assert (svc.store.root / "_data_status_cache.json").stat().st_mtime_ns == first_mtime


def test_mcp_submit_returns_immediately_and_evaluates_in_background(market_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("OPEN_API_RATE_LIMIT_PER_MIN", "1000")
    started = threading.Event()
    finished = threading.Event()

    def _slow_eval(self, candidate_id):
        if candidate_id.startswith("cand_"):
            started.set()
            time.sleep(0.5)
            finished.set()
            return {"candidate_id": candidate_id, "status": "rejected"}

    monkeypatch.setattr(RulebookService, "evaluate_candidate", _slow_eval)
    api = ResearchTasks(BacktestJobStore(tmp_path / "jobs"), market_dir)
    _, token = api_tokens.issue_research_token(market_dir, "miner", ["read:research", "submit:research"])
    t0 = time.perf_counter()
    cand = api.rulebook_submit_candidate(token, {
        "id": "bg_candidate", "name": "后台候选", "type": "soft_rule",
        "conditions": [{"left": "close", "op": ">", "right": "field:ma20", "weight": 1.0}],
        "threshold": 1.0,
    }, client_ip="127.0.0.1")
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.4, elapsed
    assert cand["status"] == "pending_eval"
    assert started.wait(2.0)
    assert finished.wait(2.0)


def test_rulebook_write_api_requires_management(market_dir, monkeypatch):
    from app.services import auth

    monkeypatch.setattr(auth, "is_configured", lambda: True)
    app = FastAPI()
    app.include_router(rulebook_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=market_dir))
    c = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    assert c.get("/api/rulebook/overview").status_code == 200
    assert c.put("/api/rulebook/settings", json={"updates": {"top_n": 5}}).status_code == 401
    assert c.post("/api/rulebook/daily-pool/rebuild", json={}).status_code == 401


def test_rebuild_rejects_historical_date(market_dir):
    app = FastAPI()
    app.include_router(rulebook_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=market_dir))
    c = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    r = c.post("/api/rulebook/daily-pool/rebuild", json={"date": "2020-01-02"})
    assert r.status_code == 409
    assert "最新交易日" in r.json()["detail"]


def test_signal_risk_overrides_merge_with_global_defaults():
    base = {"stop_loss_pct": 0.05, "take_profit_pct": 0.10, "max_hold_days": 10}
    assert _signal_risk_overrides({"params": {"max_hold_days": 5}}) == {"max_hold_days": 5}
    eff = _effective_risk(base, {"max_hold_days": 5})
    assert eff == {"stop_loss_pct": 0.05, "take_profit_pct": 0.10, "max_hold_days": 5}
    assert _signal_risk_overrides({"params": {"max_hold_days": 0, "stop_loss_pct": -1}}) == {}


def test_data_prep_restores_preferences_on_failure(market_dir, tmp_path, monkeypatch):
    from app.data_providers import custom as custom_sources

    pref_file = tmp_path / "preferences.json"
    prefs: dict = {"theme": "dark"}
    monkeypatch.setattr(preferences, "load", lambda: dict(prefs))
    def _save(updates):
        prefs.update(updates)
        pref_file.write_text(json.dumps(prefs), encoding="utf-8")
        return dict(prefs)

    monkeypatch.setattr(preferences, "save", _save)
    monkeypatch.setattr(preferences, "_path", lambda: pref_file)
    monkeypatch.setattr(preferences, "_SAVE_LOCK", threading.RLock(), raising=False)
    monkeypatch.setattr(preferences, "_invalidate_cache", lambda: None)
    monkeypatch.setattr(custom_sources, "provider_has_dataset", lambda *a, **k: False)
    monkeypatch.setattr(data_prep, "_set", lambda *a, **k: None)
    data_prep._run(str(market_dir), market_dir, None, None, 5)
    assert json.loads(pref_file.read_text(encoding="utf-8")) == {"theme": "dark"}


def test_streaming_portfolio_matches_full_review(market_dir):
    from app.rulebook.data import build_features, load_adj_factors, load_raw_daily
    from app.rulebook.portfolio_review import run_portfolio_review, run_portfolio_review_streaming

    svc = RulebookService(market_dir)
    cfg = svc.get_settings()
    cand = {"id": "pc", "name": "pc", "type": "soft_rule", "weight": 1.0, "threshold": 1.0,
            "source": "面板录入",
            "conditions": [{"left": "close", "op": ">", "right": "5", "weight": 1.0}]}
    raw = load_raw_daily(market_dir)
    panel = build_features(raw, needed_fields={"close", "open", "high", "low", "volume", "amount"},
                           adj=load_adj_factors(market_dir))
    dates = sorted(panel["date"].unique().to_list())
    start, end = dates[30], dates[-10]
    full = run_portfolio_review(panel, cand, [], cfg, start=start, end=end)
    stream = run_portfolio_review_streaming(market_dir, cand, [], cfg, start=start, end=end)
    assert full["status"] == "ok" and stream["status"] == "ok"
    assert stream["metrics"] == full["metrics"]
    assert stream["trades_count"] == full["trades_count"]


def test_portfolio_stop_loss_uses_adjusted_close():
    from app.rulebook.portfolio_review import run_portfolio_review

    days = [date(2026, 1, d) for d in (5, 6, 7, 8, 9)]
    panel = pl.DataFrame([
        {"symbol": "600000.SH", "date": d, "open": 10.0, "high": 10.5, "low": 9.9,
         "close": 10.0 + i * 0.5, "raw_close": 5.0, "raw_open": 10.0, "raw_high": 10.5,
         "raw_low": 5.0, "volume": 1e5, "amount": 1e8, "avg_amount_5d": 1e8,
         "one_word_limit_up": False}
        for i, d in enumerate(days)
    ]).with_columns(pl.col("date").cast(pl.Date))
    cand = {"id": "c", "name": "c", "type": "soft_rule", "weight": 1.0, "threshold": 1.0,
            "conditions": [{"left": "close", "op": ">", "right": "0", "weight": 1.0}]}
    cfg = {"risk_stop_loss_pct": 0.05, "risk_take_profit_pct": 0.5, "risk_max_hold_days": 10,
           "max_positions": 1, "max_exposure": 1.0, "single_position_cap": 1.0,
           "initial_cash": 100000, "top_n": 1, "pool_threshold": 0.5}
    out = run_portfolio_review(panel, cand, [], cfg, start=days[0], end=days[-1])
    assert out["status"] == "ok"
    # 第 2 日 raw_close=5 是除权后的旧口径；复权 close 未跌破止损，不应误卖
    assert out["trades_count"] == 1
    assert out["metrics"]["closed_trades"] == 0


def test_candidate_evaluation_does_not_hold_store_lock(market_dir, monkeypatch):
    import app.rulebook.service as service_module

    started = threading.Event()
    release = threading.Event()
    orig = service_module.iter_feature_chunks

    def _slow_iter(*args, **kwargs):
        started.set()
        release.wait(5.0)
        yield from orig(*args, **kwargs)

    monkeypatch.setattr(service_module, "iter_feature_chunks", _slow_iter)
    svc = RulebookService(market_dir)
    cand = svc.submit_candidate({"rule": {
        "id": "lock_free", "name": "锁外评估", "type": "soft_rule",
        "conditions": [{"left": "close", "op": ">", "right": "field:ma20", "weight": 1.0}],
        "threshold": 1.0,
    }}, source="MCP", background=True)
    assert started.wait(5.0)
    t0 = time.perf_counter()
    svc.list_candidates()
    svc.overview()
    elapsed = time.perf_counter() - t0
    release.set()
    assert elapsed < 1.0, elapsed
    for _ in range(100):
        got = next(x for x in svc.store.load_candidates() if x["candidate_id"] == cand["candidate_id"])
        if got["status"] in ("pending_confirm", "rejected"):
            break
        time.sleep(0.05)
    assert got["status"] in ("pending_confirm", "rejected")
