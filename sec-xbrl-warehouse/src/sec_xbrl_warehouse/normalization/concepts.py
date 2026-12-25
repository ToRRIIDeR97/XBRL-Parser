from __future__ import annotations

from urllib.parse import urlparse


def namespace_family(namespace: str) -> str:
    lowered = namespace.lower()
    for family in ("us-gaap", "dei", "ifrs-full", "srt", "country"):
        if family in lowered:
            return family
    host = urlparse(namespace).hostname
    return f"extension:{host}" if host else "extension"
