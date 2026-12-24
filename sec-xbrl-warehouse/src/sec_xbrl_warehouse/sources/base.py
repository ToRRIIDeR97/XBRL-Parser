from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

from sec_xbrl_warehouse.domain.models import (
    Company,
    FilingPackageManifest,
    FilingRef,
    ValidationIssue,
)
from sec_xbrl_warehouse.domain.sources import is_source_code
from sec_xbrl_warehouse.domain.xbrl import XbrlExtractionBundle


@dataclass(frozen=True)
class SourcePolicy:
    code: str
    allowed_hosts: frozenset[str]
    max_requests_per_second: float
    max_concurrency: int
    headers: dict[str, str] = field(default_factory=dict)
    secret_params: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not is_source_code(self.code):
            raise ValueError(f"Invalid source code: {self.code!r}")
        if self.max_requests_per_second <= 0 or self.max_concurrency <= 0:
            raise ValueError(f"Source {self.code} needs a positive rate and concurrency")

    def redact(self, text: str) -> str:
        return redact_params(text, self.secret_params)


REDACTED = "[REDACTED]"


def redact_params(text: str, names: Iterable[str]) -> str:
    for name in names:
        pattern = re.compile(
            rf"(?i)((?:^|[?&;\s'\"(]|%26|%3F){re.escape(name)}(?:=|%3D))[^&;#\s'\"<>)]*"
        )
        text = pattern.sub(rf"\g<1>{REDACTED}", text)
    return text


def check_disjoint_hosts(policies: Iterable[SourcePolicy]) -> None:
    owners: dict[str, str] = {}
    codes: set[str] = set()
    for policy in policies:
        if policy.code in codes:
            raise ValueError(f"Source {policy.code} has more than one policy")
        codes.add(policy.code)
        for host in policy.allowed_hosts:
            owner = owners.setdefault(host.lower(), policy.code)
            if owner != policy.code:
                raise ValueError(f"Sources {owner} and {policy.code} both allow host {host}")


@dataclass(frozen=True)
class DiscoveryRequest:
    filed_from: date | None = None
    filed_to: date | None = None
    entity: str | None = None
    forms: tuple[str, ...] = ()


@dataclass(frozen=True)
class DiscoveryResult:
    filings: tuple[FilingRef, ...]
    companies: tuple[Company, ...] = ()
    stored_companies: int | None = None


class SourceAdapter(Protocol):
    code: str
    taxonomy_prefixes: tuple[str, ...]

    async def discover(self, request: DiscoveryRequest) -> DiscoveryResult: ...

    async def download_package(self, filing: FilingRef) -> FilingPackageManifest: ...

    def fiscal_focus(
        self, bundle: XbrlExtractionBundle
    ) -> tuple[XbrlExtractionBundle, Sequence[ValidationIssue]]: ...
