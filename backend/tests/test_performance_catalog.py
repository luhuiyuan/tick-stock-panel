from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import performance_research
from app.services.backtest_job_store import BacktestJobStore
from app.services.performance_catalog import PerformanceCatalog, collect_objects
from app.services.performance_queue import PerformanceQueue
from app.strategy import custom_signals


def _signal(name="Signal", right="25"):
    return {"id": "signal_a", "name": name, "kind": "entry", "conditions": [
        {"left": "rsi_14", "op": "<", "right": right},
    ]}


def test_catalog_records_semantic_changes_but_not_display_names(tmp_path):
    catalog = PerformanceCatalog(BacktestJobStore(tmp_path))
    engine = SimpleNamespace(strategy_definitions=tuple)
    for signal in (_signal(), _signal("Renamed"), _signal("Renamed", "30"), _signal("Renamed")):
        custom_signals.save_one(tmp_path, signal)
        catalog.reconcile(collect_objects(tmp_path, engine))
        if signal["name"] == "Renamed" and signal["conditions"][0]["right"] == "30":
            assert len(catalog.versions("signal", "signal_a")) == 2
    assert catalog.list_current()[0]["name"] == "Renamed"
    versions = catalog.versions("signal", "signal_a")
    assert len(versions) == 3
    assert [row["current"] for row in versions] == [True, False, False]
    assert versions[0]["fingerprint"] == versions[-1]["fingerprint"]
    assert all(row["metrics"] is None for row in versions)


def test_api_exposes_real_objects_but_does_not_dispatch_without_baseline(tmp_path, monkeypatch):
    store = BacktestJobStore(tmp_path)
    custom_signals.save_one(tmp_path, _signal())
    custom_signals.save_one(tmp_path, {**_signal(), "id": "minute_a", "timeframe": "intraday"})
    app = FastAPI()
    app.state.strategy_engine = SimpleNamespace(strategy_definitions=tuple)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(performance_research, "get_store", lambda: store)
    app.include_router(performance_research.router)
    client = TestClient(app)
    data = client.get("/api/performance-research").json()
    assert {row["id"]: row["assessment_status"] for row in data["objects"]} == {
        "signal_a": "insufficient_data", "minute_a": "manual_only",
    }
    assert data["candidates"] == []
    assert store.list() == []
    assert client.get("/api/performance-research/versions/signal/signal_a").json()["versions"][0]["current"]
    assert client.get("/api/performance-research/versions/signal/unknown").status_code == 404


def test_legacy_research_tables_are_rebuilt(tmp_path):
    store = BacktestJobStore(tmp_path)
    with store.connection() as db:
        db.execute("DROP TABLE IF EXISTS performance_versions")
        db.execute(
            "CREATE TABLE performance_versions (sequence INTEGER PRIMARY KEY, kind TEXT NOT NULL, "
            "object_id TEXT NOT NULL, fingerprint TEXT NOT NULL, created_at TEXT NOT NULL, daily INTEGER NOT NULL)"
        )
        db.execute(
            "INSERT INTO performance_versions (kind, object_id, fingerprint, created_at, daily) "
            "VALUES ('signal', 'old', 'f', '2026-01-01', 1)"
        )
        db.execute(
            "CREATE TABLE performance_plans (id TEXT PRIMARY KEY, payload TEXT NOT NULL, "
            "job_id TEXT UNIQUE, created_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)"
        )
        db.execute(
            "INSERT INTO performance_plans (id, payload, created_at, attempts) "
            "VALUES ('plan_old', '{}', '2026-01-01', 0)"
        )
    store = BacktestJobStore(tmp_path)
    catalog = PerformanceCatalog(store)
    assert catalog.list_current() == []
    assert PerformanceQueue(store).candidates() == []
    catalog.reconcile([("signal", "s", "Signal", True, {"threshold": 1})])
    assert [row["id"] for row in catalog.list_current()] == ["s"]


def test_background_strategy_registration_preserves_signal_versions(tmp_path):
    catalog = PerformanceCatalog(BacktestJobStore(tmp_path))
    signal = ("signal", "s", "Signal", True, {"threshold": 1})
    strategy = ("strategy", "a", "Strategy", True, {"overrides": {"max_hold_days": 5}})
    catalog.reconcile([signal, strategy])
    initial = catalog.versions("strategy", "a")[0]["version"]
    catalog.reconcile([("strategy", "a", "Renamed", *strategy[3:])], kind="strategy")
    assert catalog.versions("strategy", "a")[0]["version"] == initial
    catalog.reconcile([(*strategy[:4], {"overrides": {"max_hold_days": 10}})], kind="strategy")
    assert catalog.versions("strategy", "a")[0]["version"] != initial
    assert len(catalog.versions("signal", "s")) == 1
    catalog.reconcile([], kind="strategy")
    assert [row["id"] for row in catalog.list_current()] == ["s"]


def test_catalog_restores_evidenced_version_when_fingerprint_returns(tmp_path, monkeypatch):
    from app.services import preferences

    active = {'version': 'baseline-a'}
    monkeypatch.setattr(preferences, 'get_performance_signal_baseline', lambda: active['version'])
    monkeypatch.setattr(preferences, 'set_performance_signal_baseline', lambda v: active.__setitem__('version', v))
    store = BacktestJobStore(tmp_path)
    catalog = PerformanceCatalog(store)
    entry = ('signal', 's', 'Signal', True, {'threshold': 1})
    catalog.reconcile([entry])
    first = catalog.list_current()[0]
    assert first['assessment_job_id'] is None
    with store.connection() as db:
        db.execute('UPDATE performance_versions SET check_job_id=? WHERE sequence=?', ('job1', int(first['version'])))

    active['version'] = 'baseline-b'
    catalog.reconcile([entry])
    second = catalog.list_current()[0]
    assert second['version'] != first['version']

    active['version'] = 'baseline-a'
    catalog.reconcile([entry])
    restored = catalog.list_current()[0]
    assert restored['version'] == first['version']
    assert restored['assessment_job_id'] == 'job1'
    assert len(catalog.versions('signal', 's')) == 2
