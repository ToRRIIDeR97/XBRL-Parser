from __future__ import annotations

from urllib.parse import urlparse


def namespace_family(namespace: str) -> str:
    """Return a stable hint such as `us-gaap`, `dei`, `ifrs-full`, or extension.

    This helper is for candidate rules and display only. Namespace URI remains the
    identity and callers must not map concepts solely from this hint.
    """
    lowered = namespace.lower()
    for family in ("us-gaap", "dei", "ifrs-full", "srt", "country"):
        if family in lowered:
            return family
    host = urlparse(namespace).hostname
    return f"extension:{host}" if host else "extension"
