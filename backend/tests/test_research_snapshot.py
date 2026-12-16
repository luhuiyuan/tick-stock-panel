from datetime import date
from types import SimpleNamespace

import pytest

from app.services.research_snapshot import SnapshotDailySource, open_research_daily_snapshot


@pytest.mark.parametrize("case", ["covered", "date", "symbol", "empty", "missing"])
def test_research_resolves_only_explicit_snapshot_scope(tmp_path, monkeypatch, case):
    jan1, jan31 = date(2025, 1, 1), date(2025, 1, 31)
    source = SimpleNamespace(scope=SimpleNamespace(start=jan1, first_evaluation_day=jan1, end=jan31, symbols={"id": "600000"}))
    ref = {"job_id": "a" * 64, "node_id": "prices", "snapshot_id": "b" * 64}

    def load(data_dir, parsed):
        assert data_dir == tmp_path
        assert parsed.snapshot_id == ref["snapshot_id"]
        if case == "missing":
            raise ValueError("snapshot not available")
        return source

    monkeypatch.setattr(SnapshotDailySource, "open", load)
    end = date(2025, 2, 1) if case == "date" else jan31
    symbols = {"symbol": ["000001"], "empty": []}.get(case, ["600000"])
    params = {"snapshot_ref": ref, "start": jan1, "end": end, "symbols": symbols}
    if case in ("covered", "empty"):
        # An empty symbol list means "the snapshot's whole universe".
        assert open_research_daily_snapshot(tmp_path, **params) is source
    else:
        with pytest.raises(ValueError):
            open_research_daily_snapshot(tmp_path, **params)
