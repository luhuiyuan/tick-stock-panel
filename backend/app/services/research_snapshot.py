"""Resolve an explicit, published TSP daily snapshot for research preflight."""
from datetime import date
from pathlib import Path
from typing import Any

from app.backtest.snapshot import SnapshotDailySource
from app.services.engine_jobs.daily_snapshot import DailySnapshotRef


def open_research_daily_snapshot(
    data_dir: Path, *, snapshot_ref: dict[str, Any], start: date, end: date, symbols: list[str],
) -> SnapshotDailySource:
    """Resolve pinned price/factor input only; does not establish historical membership."""
    ref = DailySnapshotRef.model_validate(snapshot_ref)
    source = SnapshotDailySource.open(data_dir, ref)
    if not source.scope.first_evaluation_day <= start <= end <= source.scope.end:
        raise ValueError("研究日期必须在已发布日线快照范围内")
    # An empty symbol list means "the snapshot's whole universe": the snapshot is
    # already an immutable, pinned scope, so the caller no longer has to name names.
    if symbols and set(symbols) - set(source.scope.symbols.values()):
        raise ValueError("研究标的必须显式指定且全部位于日线快照中")
    return source
