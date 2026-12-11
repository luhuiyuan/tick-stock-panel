"""Project same-run Matrix evidence onto a frozen daily research window."""
from dataclasses import asdict

from tivelo_backtest.legacy.simulator import AccountActivity


def project_account_activity(
    evidence: AccountActivity | None, *, start: str, end: str, expected_dates: tuple[str, ...],
) -> dict:
    """The caller supplies the frozen evaluation axis, never derives it from fills."""
    expected = tuple(day for day in expected_dates if start <= day <= end)
    observed = tuple(day for day in evidence.dates if start <= day <= end) if evidence else ()
    if not expected or observed != expected:
        return {"coverage": "insufficient", "start": start, "end": end, "successful_executions": None,
                "closed_trades": None, "terminal_settlements": None, "open_positions": None,
                "activity": None, "dates": None, "events": None}

    events = [event for event in evidence.events if start <= event.date <= end]
    executions = sum(event.kind in ("buy", "sell") for event in events)
    # Each successful sell closes exactly one position in the ordinary Matrix path.
    closed = sum(event.kind == "sell" for event in events)
    return {"coverage": "complete", "start": start, "end": end, "successful_executions": executions,
            "closed_trades": closed, "terminal_settlements": sum(e.kind == "terminal_settlement" for e in events),
            "open_positions": sum(e.kind == "open_position" for e in events),
            "activity": max(executions, closed), "dates": list(observed), "events": [asdict(event) for event in events]}
