from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import orjson


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json_bytes(value: Mapping[str, Any] | list[Any] | tuple[Any, ...]) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")


def stable_json_hash(value: Mapping[str, Any] | list[Any] | tuple[Any, ...]) -> str:
    return sha256_bytes(canonical_json_bytes(value))


def fast_json_hash(value: Mapping[str, Any] | list[Any] | tuple[Any, ...]) -> str:
    try:
        encoded = orjson.dumps(value, option=orjson.OPT_SORT_KEYS, default=str)
    except TypeError:
        encoded = canonical_json_bytes(value)
    return hashlib.sha256(encoded).hexdigest()
