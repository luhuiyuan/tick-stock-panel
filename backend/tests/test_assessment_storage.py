"""初检结果存储治理测试：只删明细、绝不删统计结果。"""
from __future__ import annotations

import gzip
import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import performance_research
from app.services.assessment_storage import (
    assessment_storage_stats,
    prune_assessment_details,
    prune_legacy_unsampled_strategy_results,
)
from app.services.backtest_job_store import BacktestJobStore


def _insert_job(
    store: BacktestJobStore,
    job_id: str,
    *,
    kind: str,
    request_key: str,
    config: dict,
    metrics: dict,
    finished_at: str,
    result_path: str | None,
) -> None:
    with store.connection() as db:
        db.execute(
            """INSERT INTO jobs (id, request_key, kind, state, config, progress, result_path,
               metrics, created_at, finished_at)
               VALUES (?,?,?,'succeeded',?,'[]',?,?,?,?)""",
            (job_id, request_key, kind, json.dumps(config), result_path,
             json.dumps(metrics), finished_at, finished_at),
        )
        db.commit()


def _signal_job(store: BacktestJobStore, job_id: str, *, signal_id: str, seq: int, day: int) -> None:
    path = store.write_result(job_id, {"status": "ok"})
    store.signal_detail_path(job_id).write_bytes(b"events-" + job_id.encode())
    _insert_job(
        store, job_id, kind="signal_assessment",
        request_key=f"confirmed-research:signal:signal_assessment:{seq}:manual:{job_id}",
        config={"signal_id": signal_id, "sequence": seq},
        metrics={"outcome": "ok", "trigger_detail_rows": 10},
        finished_at=f"2026-01-{day:02d}T00:00:00+00:00",
        result_path=path,
    )


def _strategy_job(store: BacktestJobStore, job_id: str, *, strategy_id: str, day: int,
                  trades: int = 5, sampled: bool = True) -> None:
    payload = {
        "stats": {"n_trades": 20, "win_rate": 0.5, "mode": "full"},
        "trades": [{"symbol": "A", "pnl_pct": 0.01}] * trades,
        "per_symbol_stats": [{"symbol": "A", "n_trades": 20}],
        "equity_curve": [1.0, 1.1],
        "trades_sampling": {"kept": trades, "population": 20} if sampled else None,
    }
    path = store.write_result(job_id, payload)
    _insert_job(
        store, job_id, kind="strategy",
        request_key=f"performance-strategy-assessment:{day}:hash:manual:{job_id}",
        config={"strategy_id": strategy_id},
        metrics={"n_trades": 20, "win_rate": 0.5},
        finished_at=f"2026-01-{day:02d}T00:00:00+00:00",
        result_path=path,
    )


def test_signal_prune_deletes_only_detail_and_keeps_statistics(tmp_path: Path):
    store = BacktestJobStore(tmp_path)
    for i in range(4):
        _signal_job(store, f"s{i}", signal_id="sigA", seq=1, day=i + 1)
    result = prune_assessment_details(store, keep=3)
    assert result["signal_pruned"] == 1

    assert store.get("s0") is not None, "初检任务本身与统计摘要必须保留"
    assert store.result_path("s0").exists()
    assert not store.signal_detail_path("s0").exists(), "最旧一份明细应被清理"
    metrics = (store.get("s0") or {}).get("metrics") or {}
    assert metrics["detail_pruned"] is True
    assert metrics["trigger_detail_rows"] == 10 and metrics["outcome"] == "ok"
    for job_id in ("s1", "s2", "s3"):
        assert store.signal_detail_path(job_id).exists()
        assert store.result_path(job_id).exists()


def test_strategy_prune_strips_only_trades_and_keeps_stats(tmp_path: Path):
    store = BacktestJobStore(tmp_path)
    for i in range(4):
        _strategy_job(store, f"t{i}", strategy_id="stgA", day=i + 1)
    result = prune_assessment_details(store, keep=3)
    assert result["strategy_pruned"] == 1

    assert store.result_path("t0").exists(), "策略初检结果文件只能改写，不能删"
    payload = json.loads(gzip.open(store.result_path("t0"), "rb").read())
    assert payload["stats"] == {"n_trades": 20, "win_rate": 0.5, "mode": "full"}
    assert payload["per_symbol_stats"] == [{"symbol": "A", "n_trades": 20}]
    assert payload["equity_curve"] == [1.0, 1.1]
    assert payload["trades"] == []
    assert payload["trades_pruned"] is True
    assert payload["trades_sampling"] is None
    metrics = (store.get("t0") or {}).get("metrics") or {}
    assert metrics["detail_pruned"] is True and metrics["n_trades"] == 20
    for job_id in ("t1", "t2", "t3"):
        kept = json.loads(gzip.open(store.result_path(job_id), "rb").read())
        assert len(kept["trades"]) == 5


def test_legacy_unsampled_results_pruned_but_sampled_and_backtests_untouched(tmp_path: Path):
    store = BacktestJobStore(tmp_path)
    _strategy_job(store, "legacy", strategy_id="stgLegacy", day=10, trades=50, sampled=False)
    _strategy_job(store, "sampled", strategy_id="stgNew", day=11, trades=20, sampled=True)
    # 普通回测结果不属于初检，不能被动到。
    path = store.write_result("bt1", {"stats": {}, "trades": [{"symbol": "B"}]})
    _insert_job(store, "bt1", kind="strategy", request_key="bt_abcdef",
                config={"strategy_id": "stgNew"}, metrics={"n_trades": 1},
                finished_at="2026-01-12T00:00:00+00:00", result_path=path)

    result = prune_legacy_unsampled_strategy_results(store)
    assert result["pruned"] == 1 and result["freed_bytes"] > 0

    legacy = json.loads(gzip.open(store.result_path("legacy"), "rb").read())
    assert legacy["stats"]["n_trades"] == 20
    assert legacy["per_symbol_stats"] == [{"symbol": "A", "n_trades": 20}]
    assert legacy["trades"] == [] and legacy["trades_pruned"] is True
    assert ((store.get("legacy") or {}).get("metrics") or {})["detail_pruned"] is True

    sampled = json.loads(gzip.open(store.result_path("sampled"), "rb").read())
    assert len(sampled["trades"]) == 20
    backtest = json.loads(gzip.open(store.result_path("bt1"), "rb").read())
    assert len(backtest["trades"]) == 1


def test_storage_stats_separate_statistics_and_detail(tmp_path: Path):
    store = BacktestJobStore(tmp_path)
    _signal_job(store, "s0", signal_id="sigA", seq=1, day=1)
    _signal_job(store, "s1", signal_id="sigA", seq=1, day=2)
    _strategy_job(store, "t0", strategy_id="stgA", day=1)
    prune_assessment_details(store, keep=1)

    stats = assessment_storage_stats(store)
    assert stats["signal"]["results"] == 2
    assert stats["signal"]["detail_files"] == 1
    assert stats["signal"]["detail_pruned"] == 1
    assert stats["signal"]["detail_bytes"] == store.signal_detail_path("s1").stat().st_size
    assert stats["signal"]["statistics_bytes"] == (
        store.result_path("s0").stat().st_size + store.result_path("s1").stat().st_size
    )
    assert stats["strategy"]["results"] == 1
    assert stats["strategy"]["result_bytes"] == store.result_path("t0").stat().st_size
    assert stats["total_bytes"] == (
        stats["signal"]["statistics_bytes"] + stats["signal"]["detail_bytes"]
        + stats["strategy"]["result_bytes"]
    )


def test_signal_events_api_reports_pruned_detail_without_error(tmp_path: Path, monkeypatch):
    store = BacktestJobStore(tmp_path)
    _signal_job(store, "s0", signal_id="sigA", seq=1, day=1)
    _signal_job(store, "s1", signal_id="sigA", seq=1, day=2)
    prune_assessment_details(store, keep=1)  # 清理较旧明细，保留统计
    monkeypatch.setattr(performance_research, "get_store", lambda: store)

    app = FastAPI()
    app.include_router(performance_research.router)
    client = TestClient(app)
    response = client.get("/api/performance-research/signal-events/s0")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["available"] is False and body["pruned"] is True
    assert body["total"] == 10 and body["events"] == []

    storage = client.get("/api/performance-research/storage")
    assert storage.status_code == 200
    assert storage.json()["signal"]["detail_pruned"] == 1
    assert storage.json()["keep_results"] >= 1
