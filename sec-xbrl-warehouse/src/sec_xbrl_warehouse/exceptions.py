from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sec_xbrl_warehouse.domain.models import ValidationIssue


class XbrlWarehouseError(Exception):
    pass


class ConfigurationError(XbrlWarehouseError):
    pass


class SourceAccessError(XbrlWarehouseError):
    pass


class SecAccessError(SourceAccessError):
    pass


class ArtifactIntegrityError(XbrlWarehouseError):
    pass


class SchemaDriftError(XbrlWarehouseError):
    pass


class XbrlExtractionError(XbrlWarehouseError):
    validation_issues: tuple[ValidationIssue, ...] = ()


class DataQualityError(XbrlWarehouseError):
    pass


class JobStateError(XbrlWarehouseError):
    pass


class StateTransitionError(JobStateError):
    pass


class WarehouseWriteError(XbrlWarehouseError):
    pass


class SourceRetryDeferred(SourceAccessError):
    def __init__(self, retry_at: datetime, source: str = "source") -> None:
        self.retry_at = retry_at
        super().__init__(f"{source} retry deferred until {retry_at.isoformat()}")


class SourceRateLimited(SourceRetryDeferred):
    def __init__(
        self,
        message: str = "source usage limit reached",
        *,
        retry_at: datetime | None = None,
        source: str = "source",
    ) -> None:
        from datetime import UTC, timedelta

        self.retry_at = retry_at or datetime.now(UTC) + timedelta(hours=1)
        SourceAccessError.__init__(
            self, f"{source}: {message}; retry after {self.retry_at.isoformat()}"
        )


class SecRetryDeferred(SecAccessError, SourceRetryDeferred):
    def __init__(self, retry_at: datetime) -> None:
        SourceRetryDeferred.__init__(self, retry_at, "SEC")


class DiskReserveError(XbrlWarehouseError):
    pass


class UnsupportedSourceError(XbrlWarehouseError):
    pass
