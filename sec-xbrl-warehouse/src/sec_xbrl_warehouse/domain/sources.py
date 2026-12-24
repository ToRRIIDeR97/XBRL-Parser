from __future__ import annotations

import re

SEC_SOURCE = "sec"
SEC_CIK_SCHEME = "http://www.sec.gov/CIK"
ENTITY_KEY_BASE = 10_000_000_000
FILING_KEY_MAX_LENGTH = 128

_SEC_ACCESSION = r"[0-9]{10}-[0-9]{2}-[0-9]{6}"
_SOURCE = (
    r"(?:[a-rt-z][a-z0-9]{1,15}|s[a-df-z0-9][a-z0-9]{0,14}|se|se[abd-z0-9][a-z0-9]{0,13}"
    r"|sec[a-z0-9]{1,13})"
)
_NATIVE_ID = r"[A-Za-z0-9][A-Za-z0-9._-]*"
SOURCE_CODE_PATTERN = r"^[a-z][a-z0-9]{1,15}$"
_SOURCE_CODE = re.compile(SOURCE_CODE_PATTERN)
FILING_KEY_PATTERN = rf"^(?:{_SEC_ACCESSION}|{_SOURCE}-{_NATIVE_ID})$"
_FILING_KEY = re.compile(FILING_KEY_PATTERN)


def filing_source(key: str) -> str:
    if (
        not isinstance(key, str)
        or len(key) > FILING_KEY_MAX_LENGTH
        or _FILING_KEY.fullmatch(key) is None
    ):
        raise ValueError(f"Invalid filing key: {key!r}")
    return SEC_SOURCE if key[0].isdigit() else key.split("-", 1)[0]


def is_filing_key(key: str) -> bool:
    try:
        filing_source(key)
    except ValueError:
        return False
    return True


def is_source_code(code: object) -> bool:
    return isinstance(code, str) and _SOURCE_CODE.fullmatch(code) is not None
