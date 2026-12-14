"""Select the per-instrument prefix for an opt-in repository capture."""
from datetime import date, timedelta
from itertools import groupby

import polars as pl
import pyarrow as pa
from tivelo_contracts.errors import ErrorCode, TiveloError
from tivelo_data.legacy.daily_validation import DAILY_REQUIRED, invalid_daily_rows
from tivelo_data.legacy.frame import halted_day
from tivelo_data.legacy.repository_files import DAILY_TABLES, changed, date_partition_files

from app.market_time import CN_TZ

from .preparation_models import STRATEGY_WARMUP_BARS


def _history_files(data_dir, daily, start):
    if start == date.min:
        return {}
    return date_partition_files(data_dir / DAILY_TABLES[daily.layout], date.min, start - timedelta(days=1))


def select_warmup(data_dir, daily):
    start = daily.request.start.astimezone(CN_TZ).date()
    files = _history_files(data_dir, daily, start)
    remaining = dict.fromkeys((item.symbol for item in daily.symbols), STRATEGY_WARMUP_BARS)
    starts = dict.fromkeys(remaining, start)
    observed = {}
    for name, paths in groupby(sorted(files, reverse=True), key=lambda path: path.parent.name):
        day = date.fromisoformat(name[5:])
        seen = set()
        try:
            for path in paths:
                columns = pl.read_parquet_schema(path)
                fields = [*DAILY_REQUIRED, *(['amount'] if 'amount' in columns else [])]
                frame = pl.read_parquet(path, columns=fields).filter(pl.col('symbol').is_in(list(remaining)))
                invalid = invalid_daily_rows(frame, day)
                valid = frame.filter(~halted_day(frame)).join(invalid.select('symbol'), on='symbol', how='anti')
                observed[path] = files[path]
                seen.update(valid['symbol'])
        except FileNotFoundError:
            raise changed() from None
        except (pa.ArrowException, pl.exceptions.PolarsError, ValueError) as exc:
            raise TiveloError(ErrorCode.CONTRACT_INVALID, 'Invalid daily warmup partition') from exc
        for symbol in seen:
            starts[symbol] = day
            remaining[symbol] -= 1
            if remaining[symbol] == 0:
                del remaining[symbol]
        if not remaining:
            break
    return {item.instrument_id: starts[item.symbol] for item in daily.symbols}, observed


def verify_warmup_scan(data_dir, daily, observed, evaluation_start):
    # Reject changes between selection and content pinning, including new files
    # in dates already scanned, without blocking writes to older unrelated days.
    current = _history_files(data_dir, daily, evaluation_start)
    lower = min((path.parent.name for path in observed), default='')
    if {path: identity for path, identity in current.items() if path.parent.name >= lower} != observed:
        raise changed()
