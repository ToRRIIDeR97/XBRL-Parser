from __future__ import annotations

from urllib.parse import urlparse


def concept_key(namespace: str, concept_name: str, taxonomy_version: str | None = None) -> str:
    return f"{namespace}|{concept_name}|{taxonomy_version or ''}"


def namespace_family(namespace: str) -> str:
    lowered = namespace.lower()
    for family in ("us-gaap", "dei", "ifrs-full", "srt", "country"):
        if family in lowered:
            return family
    host = urlparse(namespace).hostname
    return f"extension:{host}" if host else "extension"


def split_qname(qname: str) -> tuple[str | None, str]:
    if ":" not in qname:
        return None, qname
    prefix, local = qname.split(":", 1)
    return prefix or None, local
