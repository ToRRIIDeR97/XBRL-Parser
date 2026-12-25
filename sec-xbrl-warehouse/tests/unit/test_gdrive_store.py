from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from sec_xbrl_warehouse.config import Settings
from sec_xbrl_warehouse.exceptions import ArtifactIntegrityError, ConfigurationError
from sec_xbrl_warehouse.infrastructure.storage.gdrive_store import (
    GoogleDriveObjectStore,
    _require_google_https,
)
from sec_xbrl_warehouse.infrastructure.storage.hashing import sha256_bytes
from sec_xbrl_warehouse.infrastructure.storage.object_store import create_object_store


class _FakeDriveServer:
    """In-memory Google Drive API v3 server for httpx.MockTransport."""

    def __init__(self, root_id: str = "root_folder_123") -> None:
        self.root_id = root_id
        self.files: dict[str, dict[str, Any]] = {}
        self.contents: dict[str, bytes] = {}
        self.resumable_sessions: dict[str, tuple[dict[str, Any], bytearray]] = {}
        self.counter = 0
        self.token_calls = 0
        self.rate_limit_remaining = 0
        self.corrupt_next_upload = False
        self.force_unauthorized_once = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            self.token_calls += 1
            return httpx.Response(
                200, json={"access_token": f"tok-{self.token_calls}", "expires_in": 3600}
            )

        if self.force_unauthorized_once:
            self.force_unauthorized_once = False
            return httpx.Response(401, json={"error": {"message": "expired"}})

        if self.rate_limit_remaining > 0:
            self.rate_limit_remaining -= 1
            return httpx.Response(
                403,
                headers={"Retry-After": "0.1"},
                json={"error": {"errors": [{"reason": "userRateLimitExceeded"}]}},
            )

        if request.method == "GET" and request.url.path == f"/drive/v3/files/{self.root_id}":
            return httpx.Response(
                200,
                json={
                    "id": self.root_id,
                    "mimeType": "application/vnd.google-apps.folder",
                    "trashed": False,
                },
            )

        if request.method == "GET" and request.url.path == "/drive/v3/files":
            query = request.url.params.get("q", "")
            hash_match = re.search(r"value='([0-9a-f]{64})'", query)
            matched = []
            for meta in self.files.values():
                if meta.get("trashed"):
                    continue
                if hash_match and meta["appProperties"].get(
                    "object_key_sha256"
                ) != hash_match.group(1):
                    continue
                matched.append(meta)
            return httpx.Response(200, json={"files": matched})

        if (
            request.method == "POST"
            and request.url.path == "/upload/drive/v3/files"
            and request.url.params.get("uploadType") == "multipart"
        ):
            ctype = request.headers["Content-Type"]
            boundary = ctype.split("boundary=", 1)[1].encode("ascii")
            parts = request.content.split(b"--" + boundary)
            meta_raw = parts[1].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
            data = parts[2].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
            meta = json.loads(meta_raw.decode("utf-8"))
            return httpx.Response(200, json=self._store(meta, data))

        if (
            request.method == "POST"
            and request.url.path == "/upload/drive/v3/files"
            and request.url.params.get("uploadType") == "resumable"
        ):
            self.counter += 1
            session_id = f"sess-{self.counter}"
            meta = json.loads(request.content.decode("utf-8"))
            self.resumable_sessions[session_id] = (meta, bytearray())
            return httpx.Response(
                200,
                headers={
                    "Location": f"https://upload.googleapis.com/upload/drive/v3/files?upload_id={session_id}"
                },
            )

        if request.method == "PUT" and "upload_id=" in url:
            session_id = request.url.params["upload_id"]
            meta, buf = self.resumable_sessions[session_id]
            buf.extend(request.content)
            content_range = request.headers["Content-Range"]
            total = int(content_range.split("/", 1)[1])
            if len(buf) < total:
                return httpx.Response(308)
            del self.resumable_sessions[session_id]
            return httpx.Response(200, json=self._store(meta, bytes(buf)))

        if request.method == "GET" and request.url.params.get("alt") == "media":
            file_id = request.url.path.rsplit("/", 1)[-1]
            if file_id not in self.contents or self.files[file_id].get("trashed"):
                return httpx.Response(404)
            return httpx.Response(200, content=self.contents[file_id])

        if request.method == "PATCH" and request.url.path.startswith("/drive/v3/files/"):
            file_id = request.url.path.rsplit("/", 1)[-1]
            if file_id in self.files:
                self.files[file_id]["trashed"] = True
            return httpx.Response(200, json={"id": file_id, "trashed": True})

        return httpx.Response(404, json={"error": {"message": f"Unhandled {request.method} {url}"}})

    def _store(self, meta: dict[str, Any], data: bytes) -> dict[str, Any]:
        self.counter += 1
        file_id = f"file-{self.counter:04d}"
        digest = "0" * 64 if self.corrupt_next_upload else sha256_bytes(data)
        self.corrupt_next_upload = False
        record = {
            "id": file_id,
            "name": meta["name"],
            "description": meta["description"],
            "appProperties": meta["appProperties"],
            "size": str(len(data)),
            "sha256Checksum": digest,
            "createdTime": f"2026-10-22T00:00:{self.counter:02d}Z",
            "trashed": False,
        }
        self.files[file_id] = record
        self.contents[file_id] = data
        return record


def _settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "env": "test",
        "object_store_backend": "gdrive",
        "gdrive_root_folder_id": "root_folder_123",
        "gdrive_client_id": "client-id",
        "gdrive_client_secret": "client-secret",
        "gdrive_refresh_token": "refresh-token",
        "gdrive_max_writes_per_second": 20.0,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def test_gdrive_round_trip_immutability_list_and_delete(tmp_path: Path) -> None:
    server = _FakeDriveServer()
    client = httpx.Client(transport=httpx.MockTransport(server.handler))
    store = GoogleDriveObjectStore(_settings(), client=client, sleep_fn=lambda _: None)

    store.ensure_bucket()
    store.ensure_bucket()
    assert store.bucket == "gdrive:root_folder_123"
    assert not store.exists("silver/xbrl/facts/a.parquet")

    # Deep object key (>124 bytes) works cleanly via hashed appProperties + description.
    long_key = (
        "silver/xbrl/statement_lines/filed_year=2026/accession=0000320193-26-000079/"
        "revision=3/part-000000-sha256=" + "a" * 64 + ".parquet"
    )
    first = store.put_bytes(b"parquet-bytes", long_key, metadata={"kind": "silver"})
    assert store.exists(long_key)
    assert store.put_bytes(b"parquet-bytes", long_key).checksum_sha256 == first.checksum_sha256
    with pytest.raises(ArtifactIntegrityError, match="different bytes"):
        store.put_bytes(b"mutated", long_key)

    dest = tmp_path / "downloaded.parquet"
    restored = store.get_file(long_key, dest)
    assert restored.checksum_sha256 == first.checksum_sha256
    assert dest.read_bytes() == b"parquet-bytes"

    # Bounded download preserves existing destination file on byte-limit violation.
    dest.write_bytes(b"keep-me")
    with pytest.raises(ArtifactIntegrityError, match="byte limit"):
        store.get_file(long_key, dest, max_bytes=4)
    assert dest.read_bytes() == b"keep-me"

    listed = list(store.list_objects("silver/xbrl/"))
    assert listed == [(long_key, len(b"parquet-bytes"))]

    store.delete(long_key)
    assert not store.exists(long_key)
    assert all(item["trashed"] for item in server.files.values())


def test_gdrive_resumable_upload_rate_limit_and_401_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "sec_xbrl_warehouse.infrastructure.storage.gdrive_store._MULTIPART_THRESHOLD_BYTES", 8
    )
    monkeypatch.setattr(
        "sec_xbrl_warehouse.infrastructure.storage.gdrive_store._RESUMABLE_CHUNK_BYTES", 5
    )
    server = _FakeDriveServer()
    server.rate_limit_remaining = 1
    server.force_unauthorized_once = True
    sleeps: list[float] = []
    client = httpx.Client(transport=httpx.MockTransport(server.handler))
    store = GoogleDriveObjectStore(_settings(), client=client, sleep_fn=sleeps.append)

    source = tmp_path / "big.bin"
    payload = b"0123456789abcdef"
    source.write_bytes(payload)
    stored = store.put_file(source, "bronze/sec/big.bin", expected_sha256=sha256_bytes(payload))
    assert stored.size_bytes == len(payload)
    assert server.token_calls >= 2
    assert any(delay >= 0.1 for delay in sleeps)

    out = tmp_path / "big.out"
    store.get_file("bronze/sec/big.bin", out)
    assert out.read_bytes() == payload


def test_gdrive_server_checksum_mismatch_trashes_and_raises() -> None:
    server = _FakeDriveServer()
    server.corrupt_next_upload = True
    client = httpx.Client(transport=httpx.MockTransport(server.handler))
    store = GoogleDriveObjectStore(_settings(), client=client, sleep_fn=lambda _: None)

    with pytest.raises(ArtifactIntegrityError, match="server checksum mismatch"):
        store.put_bytes(b"clean", "silver/item.bin")
    assert all(item["trashed"] for item in server.files.values())


def test_gdrive_package_only_delete_and_safety_guards() -> None:
    server = _FakeDriveServer()
    client = httpx.Client(transport=httpx.MockTransport(server.handler))
    store = GoogleDriveObjectStore(
        _settings(gdrive_package_only_delete=True), client=client, sleep_fn=lambda _: None
    )

    silver_key = (
        "silver/xbrl/extractions/accession=0000320193-26-000001/revision=1/sha256=a.json.zst"
    )
    pkg_key = (
        "bronze/sec/filings/320193/0000320193-26-000001/packages/sha256="
        + "b" * 64
        + "/package.zip"
    )
    store.put_bytes(b"ext", silver_key)
    store.put_bytes(b"zip", pkg_key)

    with pytest.raises(PermissionError, match="only filing packages"):
        store.delete(silver_key)
    store.delete(pkg_key)
    assert not store.exists(pkg_key)
    assert store.exists(silver_key)

    with pytest.raises(ValueError, match="unsafe path"):
        store.exists("../escape")
    with pytest.raises(ConfigurationError, match="non-Google"):
        _require_google_https("https://evil.example.com/drive/v3/files")
    for url in (
        "https://www.googleapis.com:444/drive/v3/files",
        "https://user:pass@www.googleapis.com/drive/v3/files",
        "https://www.googleapis.com:bad/drive/v3/files",
    ):
        with pytest.raises(ConfigurationError, match="non-Google"):
            _require_google_https(url)


def test_gdrive_factory_and_production_validation() -> None:
    store = create_object_store(_settings())
    assert isinstance(store, GoogleDriveObjectStore)
    store.close()

    with pytest.raises(ConfigurationError, match="XBRL_GDRIVE_ROOT_FOLDER_ID"):
        Settings(
            _env_file=None,
            env="production",
            clickhouse_secure=True,
            object_store_backend="gdrive",
            postgres_dsn="postgresql+asyncpg://u:prod_ok@h/db",
            clickhouse_password="prod_ok",
        ).assert_production_ready()


def test_gdrive_service_account_jwt_auth(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    sa_file = tmp_path / "sa.json"
    sa_file.write_text(
        json.dumps(
            {
                "client_email": "xbrl@project.iam.gserviceaccount.com",
                "private_key": pem,
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        ),
        encoding="utf-8",
    )
    server = _FakeDriveServer()
    client = httpx.Client(transport=httpx.MockTransport(server.handler))
    store = GoogleDriveObjectStore(
        Settings(
            _env_file=None,
            env="test",
            object_store_backend="gdrive",
            gdrive_root_folder_id="root_folder_123",
            gdrive_service_account_file=sa_file,
        ),
        client=client,
        sleep_fn=lambda _: None,
    )
    stored = store.put_bytes(b"sa-data", "bronze/sec/sa.bin")
    assert stored.size_bytes == 7
    assert server.token_calls == 1
