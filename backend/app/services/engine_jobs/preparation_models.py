"""Explicit upstream inputs, captured before the research task is queued."""

from datetime import date, time, timedelta
from typing import Literal, Self

from pydantic import Field, model_validator
from tivelo_backtest.runner import RunRequest
from tivelo_contracts.base import CalendarDate, Contract, Digest, Key, RelativePath
from tivelo_contracts.data import Coverage, DatasetReference, KnowledgeBasis
from tivelo_contracts.execution import (
    DefinitionReference,
    ExtensionPin,
    PackageReference,
    RuntimeReference,
)
from tivelo_data.adapters.cn_daily import (
    CNRawDailyRequest,
    CNSymbolRequest,
    RepositoryDailyRequest,
    RepositoryFactorRequest,
    RepositoryMinuteRequest,
)
from tivelo_data.adapters.cn_daily import DailySymbol as DailySymbol
from tivelo_data.native_source import NativeDataInput
from tivelo_data.providers import SyncPlan, SyncRequest
from tivelo_data.storage import Candidate

from app.market_time import CN_TZ

try:
    from tivelo_data.adapters.cn_daily import CNFactorRequest
except ImportError:
    # Earlier Data wheels can still read a stored workbench request after rollback.
    # Their archive adapter supplies the same scope validation.
    class CNFactorRequest(CNSymbolRequest):
        representation: Literal["event_ratio", "cumulative_forward"]
        baseline_date: CalendarDate | None = None

        @model_validator(mode="after")
        def factor_scope(self) -> Self:
            values = self.model_dump(exclude={"kind"})
            RepositoryFactorRequest.model_validate({**values, "layout": "event_factors_v1"})
            return self


class LocalDataInput(Contract):
    kind: Literal["local_jsonl"] = "local_jsonl"
    path: RelativePath
    request: SyncRequest
    source_id: Key
    knowledge_basis: KnowledgeBasis
    bar_convention_id: Key | None = None
    coverage: Coverage | None = None


class RoutedDailyInput(CNRawDailyRequest):
    kind: Literal["tsp_daily"]


try:
    from tivelo_data.adapters.cn_daily import CNRawMinuteRequest
except ImportError:
    class CNRawMinuteRequest(CNSymbolRequest):
        calendar_version: Key

        @model_validator(mode="after")
        def minute_scope(self) -> Self:
            values = self.model_dump(exclude={"kind"})
            RepositoryMinuteRequest.model_validate({**values, "layout": "minute_v1", "minute_label": "start"})
            return self


class RoutedMinuteInput(CNRawMinuteRequest):
    kind: Literal["tsp_minute"]


class RoutedFactorInput(CNFactorRequest):
    kind: Literal["tsp_factors"]


class RepositoryDailyInput(RepositoryDailyRequest):
    kind: Literal["tsp_repository_daily"]


class RepositoryFactorInput(RepositoryFactorRequest):
    kind: Literal["tsp_repository_factors"]


class RepositoryMinuteInput(RepositoryMinuteRequest):
    kind: Literal["tsp_repository_minute"]


# Use ordinary union validation so stored inputs without a kind still select local_jsonl.
DataInput = (
    LocalDataInput
    | NativeDataInput
    | RoutedDailyInput
    | RoutedMinuteInput
    | RoutedFactorInput
    | RepositoryDailyInput
    | RepositoryFactorInput
    | RepositoryMinuteInput
)


STRATEGY_WARMUP_BARS = 1000
STRATEGY_EVALUATION_DAYS = 366


class CaptureRequest(Contract):
    strategy_research: Literal[True] | None = Field(default=None, exclude_if=lambda v: v is None)
    datasets: tuple[DataInput, ...] = Field(default=(), max_length=16)
    versions: tuple[DatasetReference, ...] = Field(
        default=(), max_length=16, exclude_if=lambda v: not v
    )

    @model_validator(mode="after")
    def unique_datasets(self) -> Self:
        identities = [source.request.dataset_id for source in self.datasets]
        pinned = [version.dataset_id for version in self.versions]
        if not 1 <= len(identities) + len(pinned) <= 16:
            raise ValueError("a snapshot requires between one and sixteen datasets")
        if (
            identities != sorted(set(identities))
            or pinned != sorted(set(pinned))
            or set(identities) & set(pinned)
        ):
            raise ValueError("prepared dataset identities must be sorted and unique")
        if any(isinstance(s, RepositoryDailyInput) and s.warmup_starts for s in self.datasets):
            raise ValueError("warmup starts are assigned by the snapshot publisher")
        if self.strategy_research:
            if isinstance(self, PreparationRequest) or self.versions or len(self.datasets) != 2:
                raise ValueError("strategy research requires a standalone repository daily/factor capture")
            daily = next((s for s in self.datasets if isinstance(s, RepositoryDailyInput)), None)
            factors = next((s for s in self.datasets if isinstance(s, RepositoryFactorInput)), None)
            if (daily is None or factors is None or daily.layout != "daily_raw_v1"
                    or daily.calendar_version is not None
                    or daily.request.price_basis != "raw"
                    or factors.representation != "cumulative_forward"
                    or daily.symbols != factors.symbols or daily.expected_provider != factors.expected_provider
                    or daily.request.start != factors.request.start or daily.request.end != factors.request.end
                    or any(t.astimezone(CN_TZ).time() != time.min for t in (daily.request.start, daily.request.end))
                    or daily.request.end - daily.request.start > timedelta(days=STRATEGY_EVALUATION_DAYS)):
                raise ValueError("strategy research requires matching raw archive daily (without a calendar preset) and cumulative factor scopes of at most 366 Beijing calendar days")
        return self


def expanded_strategy_sources(specification: CaptureRequest, starts: dict[str, date]):
    """Reconstruct the only allowed lock changes from the original request."""
    daily = next(s for s in specification.datasets if isinstance(s, RepositoryDailyInput))
    evaluation_start = daily.request.start.astimezone(CN_TZ).date()
    if set(starts) != {s.instrument_id for s in daily.symbols} or any(d > evaluation_start for d in starts.values()):
        raise ValueError("invalid locked warmup starts")
    start = min(starts.values())
    stamp = daily.request.start - timedelta(days=(evaluation_start - start).days)
    return tuple(s.model_copy(update={"request": s.request.model_copy(update={"start": stamp}), **(
        {"warmup_starts": starts} if isinstance(s, RepositoryDailyInput) else {"baseline_date": start}
    )}) for s in specification.datasets)


class PreparationRequest(CaptureRequest):
    definition: RelativePath
    dependency_root: RelativePath | None = None
    run: RunRequest


class LockedSource(Contract):
    source: DataInput
    plan: SyncPlan

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if self.source.request != self.plan.request:
            raise ValueError("locked source selection differs from its requested scope")
        if isinstance(self.source, NativeDataInput):
            if (
                self.plan.extension is None
                or self.source.provider_id != self.plan.extension.capability_id
            ):
                raise ValueError("locked native source differs from its signed capability")
        elif self.plan.extension is not None:
            raise ValueError("unexpected data extension on a non-native source")
        return self


class LockedCapture(Contract):
    evaluation_start: CalendarDate | None = Field(default=None, exclude_if=lambda v: v is None)
    sources: tuple[LockedSource, ...]
    requirements: tuple[str, ...]
    packages: tuple[PackageReference, ...]
    runtime: RuntimeReference


class LockedPreparation(LockedCapture):
    definition: DefinitionReference
    dependencies: tuple[DefinitionReference, ...]
    price_extension: ExtensionPin | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    extension_requirements: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)


class PreparationReceipt(Contract):
    format: Literal["tsp-engine-preparation"] = "tsp-engine-preparation"
    version: Literal["1.0"] = "1.0"
    plan_id: Digest
    node_id: str
    payload: Candidate
