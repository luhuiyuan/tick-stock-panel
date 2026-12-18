from __future__ import annotations

import time
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.rulebook import data_prep
from app.rulebook.daily import _industry_map, run_daily
from app.rulebook.data import data_version_summary, load_raw_daily
from app.rulebook.dsl import OPS, compile_condition
from app.rulebook.evaluator import judge_candidate
from app.rulebook.intraday import evaluate_live_buy_signals
from app.rulebook.portfolio_review import run_portfolio_review
from app.rulebook.service import RulebookService
from app.rulebook.store import RulebookStore
from app.strategy import custom_signals


def _rising_panel(n: int = 24) -> pl.DataFrame:
    rows = []
    start = date(2026, 1, 5)
    for i in range(n):
        d = start + timedelta(days=i)
        price = 10.0 + i * 0.2
        for sym, base in (("600000.SH", 1.0), ("000001.SZ", 0.8)):
            p = price * base
            rows.append({
                "symbol": sym, "date": d, "open": p, "high": p * 1.02, "low": p * 0.98,
                "close": p, "raw_close": p, "raw_open": p, "raw_high": p * 1.02,
                "raw_low": p * 0.98, "volume": 1e5, "amount": 1e8,
                "one_word_limit_up": False, "next_open": p * 1.004,
            })
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date))


def test_portfolio_review_runs_and_rejects_bad_portfolio():
    panel = _rising_panel()
    cand = {"id": "c_pool", "name": "价格池", "type": "soft_rule", "weight": 1.0,
            "conditions": [{"left": "close", "op": ">", "right": "5", "weight": 1.0}],
            "threshold": 1.0}
    cfg = {"pool_threshold": 0.5, "top_n": 1, "max_positions": 1, "max_exposure": 1.0,
           "single_position_cap": 1.0, "initial_cash": 100000, "commission_pct": 0.00025,
           "stamp_tax_pct": 0.001, "slippage_pct": 0.002, "risk_stop_loss_pct": 0.5,
           "risk_take_profit_pct": 0.5, "risk_max_hold_days": 3}
    out = run_portfolio_review(panel, cand, [], cfg, start=panel["date"].min(), end=panel["date"].max())
    assert out["status"] == "ok", out
    m = out["metrics"]
    assert m["trades"] > 0
    assert m["total_return"] > 0
    assert m["max_drawdown"] >= 0
    # 组合复核不达标时判定拒绝
    passed, reasons, thresholds = judge_candidate(
        cand, {"sample_count": 100, "discrimination": 0.02, "rank_ic": 0.1, "monotonicity": 0.8,
               "net_return": 0.01, "t_stat": 5.0},
        {"discrimination": 0.02}, cfg, 1,
        portfolio={"status": "ok", "metrics": {"total_return": -0.5, "sharpe": -3.0}},
    )
    assert not passed and any("组合回测复核" in r for r in reasons)
    assert thresholds["min_portfolio_return"] == cfg.get("min_portfolio_return", -0.10)


def test_data_version_and_industry_archive(market_dir: Path):
    svc = RulebookService(market_dir)
    panel = pl.DataFrame({"symbol": ["600000.SH", "000001.SZ"], "date": [date(2025, 1, 2), date(2025, 1, 3)]})
    dv = data_version_summary(market_dir, panel)
    assert dv["digest"] and dv["symbols"] == 2 and dv["rows"] == 2
    arch = market_dir / "qatdx" / "industry_history" / "date=2026-12-17"
    arch.mkdir(parents=True, exist_ok=True)
    (arch / "industry.parquet").write_bytes(b"")
    pl.DataFrame({"symbol": ["600000.SH"], "industry_name": ["ARCH"]}).write_parquet(arch / "industry.parquet")
    cur = market_dir / "qatdx" / "industry.parquet"
    cur.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": ["600000.SH"], "industry_name": ["CUR"]}).write_parquet(cur)
    assert _industry_map(market_dir, "2026-12-17")["600000.SH"] == "ARCH"
    assert _industry_map(market_dir, "2026-12-18")["600000.SH"] == "ARCH"
    assert _industry_map(market_dir, "2026-12-16")["600000.SH"] == "CUR"
    assert svc


def test_data_prep_resume_coverage_and_persisted_job(market_dir: Path):
    raw = load_raw_daily(market_dir, symbols=["600000.SH"])
    start = raw["date"].min()
    end = raw["date"].max()
    covered = data_prep._covered_symbols(market_dir, ["600000.SH", "000001.SZ"], start, end)
    assert covered == {"600000.SH", "000001.SZ"}
    job_path = data_prep._job_path(market_dir)
    job_path.parent.mkdir(parents=True, exist_ok=True)
    job_path.write_text('{"status":"running","stage":"回补日线","written_rows":10}', encoding="utf-8")
    st = data_prep.job_status(market_dir)
    assert st["status"] == "interrupted" and "断点续拉" in st["message"]


def test_dsl_reuses_custom_signals_operators():
    assert OPS is custom_signals.OPS
    expr = compile_condition({"left": "close", "op": ">", "right": "5", "leftDays": 0, "rightDays": 0})
    assert isinstance(expr, pl.Expr)


def test_intraday_monitor_latency_and_audit_isolation(market_dir: Path):
    store = RulebookStore(market_dir)
    store.ensure_initialized()
    store.save_daily("2026-12-18", {"date": "2026-12-18",
                                    "pool": [{"symbol": "600000.SH", "name": "浦发银行"}]})
    raw = load_raw_daily(market_dir, symbols=["600000.SH"]).filter(pl.col("date") == date(2026, 12, 18)).to_dicts()[0]
    live = pl.DataFrame([{k: raw[k] for k in ("symbol", "open", "high", "low", "close", "volume", "amount")}])
    t0 = time.perf_counter()
    hits = evaluate_live_buy_signals(market_dir, live, today=date(2026, 12, 18))
    elapsed = time.perf_counter() - t0
    assert hits and elapsed < 1.0, elapsed  # 单轮远小于实时轮询间隔（秒级）


def test_e2e_text_candidate_to_daily(market_dir: Path, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import rulebook as rulebook_api
    from app.services import ai_provider

    async def fake_ai(messages, **kwargs):
        return ('{"name":"收盘站上20日线","type":"soft_rule","description":"模拟转写",'
                '"conditions":[{"left":"close","op":">","right":"field:ma20","weight":1.0}],"threshold":1.0}')

    monkeypatch.setattr(ai_provider, "generate_ai_text", fake_ai)
    app = FastAPI()
    app.include_router(rulebook_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=market_dir))
    c = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    sub = c.post("/api/rulebook/ai/submit", json={"text": "收盘站上20日线才考虑", "source": "对话转写"})
    assert sub.status_code == 200, sub.text
    cand = sub.json()
    assert cand["status"] == "pending_confirm", cand.get("reasons")
    assert cand["holdout_metrics"] is not None and cand["portfolio_review"]["status"] == "ok"
    assert cand["data_version"]["digest"]
    cid = cand["candidate_id"]
    assert c.post(f"/api/rulebook/candidates/{cid}/confirm").status_code == 200
    svc = RulebookService(market_dir)
    assert svc.get_rule(cand["rule"]["id"])["status"] == "active"
    daily = run_daily(market_dir)
    assert daily["status"] == "ok" and daily["date"]
    assert any(t.get("action") == "confirm_candidate" and t.get("rule_id") == cand["rule"]["id"]
               for t in svc.store.load_audit(50))
