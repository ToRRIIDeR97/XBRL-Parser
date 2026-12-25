from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

os.environ.setdefault("XBRL_ENV", "test")
os.environ.setdefault("XBRL_SEC_USER_AGENT", "Test Suite test@example.com")
# Cleanup tests opt out explicitly; other tests must not inherit local deletion policy.
os.environ.setdefault("XBRL_RETAIN_FILING_SOURCE_FILES", "true")


@pytest.fixture(scope="session")
def symlink_supported(tmp_path_factory: pytest.TempPathFactory) -> bool:
    directory = tmp_path_factory.mktemp("symlinks")
    target = directory / "target"
    target.write_bytes(b"")
    link = directory / "link"
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            return False
        raise
    return True
