from __future__ import annotations

import random
from datetime import date, timedelta
from types import SimpleNamespace

from app.backtest import trade_sampling
from app.backtest.trade_sampling import sample_candidate_trade_indices, sample_candidate_trades


def _trade(tag: int, symbol: str, pnl: float, reason: str = "signal") -> SimpleNamespace:
    entry = date(2025, 1, 1) + timedelta(days=tag % 400)
    return SimpleNamespace(
        tag=tag,
        symbol=symbol,
        name=symbol,
        entry_date=entry,
        exit_date=entry + timedelta(days=5),
        pnl_pct=pnl,
        exit_reason=reason,
        duration=5,
    )


def _population(count: int = 6000, symbols: int = 300) -> list[SimpleNamespace]:
    reasons = ("signal", "stop_loss", "max_hold", "end")
    rows = []
    for i in range(count):
        pnl = ((i % 500) - 250) / 1000.0
        row = _trade(i, f"S{i % symbols:03d}", pnl, reasons[i % len(reasons)])
        entry = date(2025, 1, 1) + timedelta(days=i // symbols)
        row.entry_date = entry
        row.exit_date = entry + timedelta(days=5)
        rows.append(row)
    return rows


def test_small_report_is_returned_unchanged():
    rows = _population(count=40, symbols=8)

    kept, metadata = sample_candidate_trades(rows)

    assert metadata is None
    assert kept == rows


def test_large_report_is_sampled_and_keeps_original_order():
    rows = _population()

    kept, metadata = sample_candidate_trades(rows)

    assert metadata is not None
    assert metadata["population"] == len(rows)
    assert metadata["kept"] == len(kept)
    assert 0 < len(kept) < len(rows)
    assert len({t.tag for t in kept}) == len(kept)
    assert [t.tag for t in kept] == sorted(t.tag for t in kept)
    ids = {id(row) for row in rows}
    assert all(id(t) in ids for t in kept)


def test_stratum_quota_is_respected_without_extremes_or_symbol_floor():
    rows = []
    for reason in ("signal", "stop_loss"):
        for i in range(30):
            # 同一收益档 ([-0.06, -0.04) -> 档位 7)
            rows.append(_trade(len(rows), "ALL", -0.058 + i * 0.0005, reason))

    indices, metadata = sample_candidate_trade_indices(
        rows, per_stratum=4, extreme_each=0, per_symbol_min=0,
    )

    assert metadata is not None
    assert len(indices) == 8
    by_reason = {}
    for idx in indices:
        by_reason.setdefault(rows[idx].exit_reason, []).append(idx)
    assert set(by_reason) == {"signal", "stop_loss"}
    assert all(len(members) == 4 for members in by_reason.values())


def test_strata_cover_every_populated_bucket():
    rows = _population()

    kept, _ = sample_candidate_trades(rows)

    kept_strata = {
        (t.exit_reason, trade_sampling._return_bin(t.pnl_pct, trade_sampling.RETURN_BINS))
        for t in kept
    }
    expected = {
        (t.exit_reason, trade_sampling._return_bin(t.pnl_pct, trade_sampling.RETURN_BINS))
        for t in rows
    }
    assert kept_strata == expected


def test_global_extremes_are_always_kept():
    rows = _population()
    best = sorted(rows, key=lambda t: t.pnl_pct, reverse=True)[:trade_sampling.EXTREME_EACH]
    worst = sorted(rows, key=lambda t: t.pnl_pct)[:trade_sampling.EXTREME_EACH]

    kept, _ = sample_candidate_trades(rows)
    kept_tags = {t.tag for t in kept}

    assert all(t.tag in kept_tags for t in best)
    assert all(t.tag in kept_tags for t in worst)


def test_every_symbol_has_at_least_one_trade():
    rows = []
    for i in range(240):
        rows.append(_trade(i, f"S{i % 120:03d}", -0.058 + (i % 10) * 0.001))

    kept, metadata = sample_candidate_trades(
        rows, per_stratum=1, extreme_each=0, per_symbol_min=1,
    )

    assert metadata is not None
    assert len(kept) == 120
    assert {t.symbol for t in kept} == {t.symbol for t in rows}


def test_sampling_is_deterministic_across_input_order():
    rows = _population()
    shuffled = list(rows)
    random.Random(20270101).shuffle(shuffled)

    first, first_meta = sample_candidate_trades(rows)
    second, second_meta = sample_candidate_trades(rows)
    third, third_meta = sample_candidate_trades(shuffled)

    assert first_meta == second_meta == third_meta
    assert [t.tag for t in first] == [t.tag for t in second]
    assert {t.tag for t in first} == {t.tag for t in third}


def test_sampling_does_not_mutate_trades():
    rows = _population()
    snapshot = [vars(t).copy() for t in rows]
    stats = {"mode": "full", "full_kind": "candidate_execution", "n_trades": len(rows)}

    sample_candidate_trades(rows)

    assert [vars(t) for t in rows] == snapshot
    assert stats == {"mode": "full", "full_kind": "candidate_execution", "n_trades": len(rows)}
