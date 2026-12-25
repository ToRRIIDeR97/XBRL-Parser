from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from sec_xbrl_warehouse.config import Settings
from sec_xbrl_warehouse.domain.models import StoredObject
from sec_xbrl_warehouse.exceptions import ArtifactIntegrityError, ConfigurationError
from sec_xbrl_warehouse.infrastructure.storage.hashing import sha256_bytes, sha256_file
from sec_xbrl_warehouse.logging import get_logger

logger = get_logger(__name__)

_TOKEN_URL = "https://oauth2.googleapis.com/token"
_FILES_URL = "https://www.googleapis.com/drive/v3/files"
_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
_DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
_FOLDER_MIME = "application/vnd.google-apps.folder"
_ALLOWED_HOSTS = frozenset({"oauth2.googleapis.com", "www.googleapis.com", "upload.googleapis.com"})
_MULTIPART_THRESHOLD_BYTES = 5 * 1024 * 1024
_RESUMABLE_CHUNK_BYTES = 8 * 1024 * 1024
_STREAM_CHUNK_BYTES = 1024 * 1024
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
_RATE_LIMIT_REASONS = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "sharingRateLimitExceeded", "backendError"}
)
_PACKAGE_KEY_PATTERN = re.compile(
    r"^bronze/[a-z][a-z0-9]{1,15}/filings/[0-9]+/[A-Za-z0-9._-]+/packages/sha256=[0-9a-f]{64}/package\.zip$"
)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_KEY_CACHE_MAX = 4096


@dataclass(frozen=True)
class _DriveEntry:
    file_id: str
    key: str
    sha256: str
    size_bytes: int
    created_time: str = ""
    server_sha256: str | None = None


def _normalize_key(key: str) -> str:
    normalized = key.lstrip("/")
    if not normalized or "\\" in normalized or _CONTROL_CHARS.search(normalized):
        raise ValueError(f"Invalid object key: {key!r}")
    if any(part in {"", ".", ".."} for part in normalized.split("/")):
        raise ValueError(f"Object key contains unsafe path segments: {key!r}")
    return normalized


def _key_hash(normalized_key: str) -> str:
    return sha256_bytes(normalized_key.encode("utf-8"))


def _require_google_https(url: str) -> str:
    parsed = urlsplit(url)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigurationError(f"Refusing non-Google Drive URL: {url}") from exc
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() not in _ALLOWED_HOSTS
        or port not in {None, 443}
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ConfigurationError(
            f"Refusing non-Google Drive URL: {parsed.scheme}://{parsed.netloc}"
        )
    return url


def _write_bounded_stream(
    chunks: Iterable[bytes],
    destination: Path,
    *,
    key: str,
    max_bytes: int | None = None,
    expected_length: int | None = None,
    expected_sha256: str | None = None,
    secondary_sha256: str | None = None,
) -> tuple[int, str]:
    """Stream bytes into a temp file with hard byte limits and atomic replace."""
    if max_bytes is not None and max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")
    if expected_length is not None:
        if expected_length < 0:
            raise ArtifactIntegrityError(f"Stored object has invalid content length: {key}")
        if max_bytes is not None and expected_length > max_bytes:
            raise ArtifactIntegrityError(f"Object exceeds configured byte limit: {key}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
            temporary = Path(handle.name)
        digest = hashlib.sha256()
        total = 0
        with temporary.open("wb") as target:
            for chunk in chunks:
                if not chunk:
                    continue
                if max_bytes is not None and total + len(chunk) > max_bytes:
                    raise ArtifactIntegrityError(f"Object exceeds configured byte limit: {key}")
                target.write(chunk)
                digest.update(chunk)
                total += len(chunk)
        if expected_length is not None and total != expected_length:
            raise ArtifactIntegrityError(f"Stored object size mismatch: {key}")
        actual = digest.hexdigest()
        if expected_sha256 and expected_sha256 != actual:
            raise ArtifactIntegrityError(f"Stored object checksum mismatch: {key}")
        if secondary_sha256 and secondary_sha256 != actual:
            raise ArtifactIntegrityError(f"Stored object server checksum mismatch: {key}")
        temporary.replace(destination)
        temporary = None
        return total, actual
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _sign_rs256(private_key_pem: str, payload: bytes) -> bytes:
    """Sign JWT bytes with RS256 using cryptography (lazy import for optional SA mode)."""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
    except ImportError as exc:  # pragma: no cover - optional dependency guard
        raise ConfigurationError(
            "Google Drive service-account auth requires the `cryptography` package"
        ) from exc

    key = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ConfigurationError("Google Drive service-account private_key must be RSA")
    return bytes(key.sign(payload, padding.PKCS1v15(), hashes.SHA256()))


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class _GoogleDriveAuth:
    """Bearer token provider for OAuth2 refresh tokens or service-account JSON."""

    def __init__(self, settings: Settings, client: httpx.Client) -> None:
        self._client = client
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at = 0.0
        self._mode: str
        self._client_id = settings.gdrive_client_id or ""
        self._client_secret = (
            settings.gdrive_client_secret.get_secret_value()
            if settings.gdrive_client_secret is not None
            else ""
        )
        self._refresh_token = (
            settings.gdrive_refresh_token.get_secret_value()
            if settings.gdrive_refresh_token is not None
            else ""
        )
        self._sa_email = ""
        self._sa_private_key = ""
        self._sa_token_uri = _TOKEN_URL

        if settings.gdrive_service_account_file is not None:
            self._load_service_account(settings.gdrive_service_account_file)
            self._mode = "service_account"
        elif self._client_id and self._client_secret and self._refresh_token:
            self._mode = "oauth2"
        else:
            raise ConfigurationError(
                "Google Drive object store requires either XBRL_GDRIVE_SERVICE_ACCOUNT_FILE "
                "or XBRL_GDRIVE_CLIENT_ID + XBRL_GDRIVE_CLIENT_SECRET + XBRL_GDRIVE_REFRESH_TOKEN"
            )

    def _load_service_account(self, path: Path) -> None:
        if not path.is_file():
            raise ConfigurationError(f"Google Drive service-account file not found: {path}")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigurationError("Google Drive service-account file is unreadable") from exc
        email = str(raw.get("client_email", "")).strip()
        private_key = str(raw.get("private_key", "")).strip()
        token_uri = str(raw.get("token_uri", _TOKEN_URL)).strip() or _TOKEN_URL
        if not email or not private_key:
            raise ConfigurationError(
                "Google Drive service-account JSON must contain client_email and private_key"
            )
        _require_google_https(token_uri)
        self._sa_email = email
        self._sa_private_key = private_key
        self._sa_token_uri = token_uri

    def get_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            now = time.monotonic()
            if not force_refresh and self._token and now < self._expires_at:
                return self._token
            if self._mode == "oauth2":
                form = {
                    "grant_type": "refresh_token",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "refresh_token": self._refresh_token,
                }
                token_url = _TOKEN_URL
            else:
                issued = int(time.time())
                header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode("utf-8"))
                claims = _b64url(
                    json.dumps(
                        {
                            "iss": self._sa_email,
                            "scope": _DRIVE_SCOPE,
                            "aud": self._sa_token_uri,
                            "iat": issued,
                            "exp": issued + 3600,
                        }
                    ).encode("utf-8")
                )
                signing_input = f"{header}.{claims}".encode("ascii")
                signature = _b64url(_sign_rs256(self._sa_private_key, signing_input))
                form = {
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": f"{header}.{claims}.{signature}",
                }
                token_url = self._sa_token_uri
            response = self._client.post(token_url, data=form)
            if response.status_code >= 400:
                raise ConfigurationError(
                    f"Google Drive token exchange failed (HTTP {response.status_code})"
                )
            body = response.json()
            access_token = str(body.get("access_token", "")).strip()
            if not access_token:
                raise ConfigurationError("Google Drive token response omitted access_token")
            expires_in = max(60, int(body.get("expires_in", 3600)))
            self._token = access_token
            self._expires_at = now + expires_in - 60.0
            return access_token


class GoogleDriveObjectStore:
    """Native Google Drive API v3 immutable object store adapter.

    Stores objects flat inside `XBRL_GDRIVE_ROOT_FOLDER_ID` (preventing Drive
    folder-tree explosion) and indexes each object by `appProperties.object_key_sha256`
    plus the exact key in `description`. Uses Drive's server-computed `sha256Checksum`
    for integrity checks and moves deleted files to Drive Trash (30-day recovery).
    """

    def __init__(
        self,
        settings: Settings,
        *,
        client: httpx.Client | None = None,
        sleep_fn: Any = time.sleep,
    ) -> None:
        folder_id = (settings.gdrive_root_folder_id or "").strip()
        if not folder_id or not re.fullmatch(r"[A-Za-z0-9_-]{4,128}", folder_id):
            raise ConfigurationError(
                "XBRL_GDRIVE_ROOT_FOLDER_ID must be set to a valid Google Drive folder ID"
            )
        self.root_folder_id = folder_id
        self.bucket = f"gdrive:{folder_id}"
        self._package_only_delete = settings.gdrive_package_only_delete
        self._min_write_interval = 1.0 / settings.gdrive_max_writes_per_second
        self._max_retries = 6
        self._sleep = sleep_fn
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(settings.gdrive_timeout_seconds, connect=20.0),
            follow_redirects=False,
        )
        self._auth = _GoogleDriveAuth(settings, self._client)
        self._bucket_verified = False
        self._write_lock = threading.Lock()
        self._next_write_at = 0.0
        self._cache_lock = threading.Lock()
        self._key_cache: dict[str, _DriveEntry] = {}

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def ensure_bucket(self) -> None:
        if self._bucket_verified:
            return
        response = self._request(
            "GET",
            f"{_FILES_URL}/{self.root_folder_id}",
            params={"fields": "id,mimeType,trashed", "supportsAllDrives": "true"},
        )
        if response.status_code != 200:
            raise ConfigurationError(
                f"Google Drive root folder {self.root_folder_id!r} is inaccessible "
                f"(HTTP {response.status_code})"
            )
        data = response.json()
        if data.get("trashed") or data.get("mimeType") != _FOLDER_MIME:
            raise ConfigurationError(
                f"Google Drive root {self.root_folder_id!r} is not an active folder"
            )
        self._bucket_verified = True

    def exists(self, key: str) -> bool:
        normalized = _normalize_key(key)
        return self._lookup_key(normalized) is not None

    def put_file(
        self,
        source: Path,
        key: str,
        *,
        expected_sha256: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> StoredObject:
        normalized = _normalize_key(key)
        self.ensure_bucket()
        sha256 = sha256_file(source)
        if expected_sha256 and sha256 != expected_sha256:
            raise ArtifactIntegrityError(
                f"Object checksum mismatch for {source}: expected {expected_sha256}, got {sha256}"
            )
        existing = self._lookup_key(normalized)
        if existing is not None:
            if existing.sha256 != sha256:
                raise ArtifactIntegrityError(
                    f"Immutable object key already contains different bytes: {normalized}"
                )
            return self._to_stored(existing)

        size_bytes = source.stat().st_size
        entry = self._upload_file(source, normalized, sha256, size_bytes, metadata or {})
        entry = self._dedupe_after_write(entry)
        self._cache_put(entry)
        return self._to_stored(entry)

    def put_bytes(
        self,
        data: bytes,
        key: str,
        *,
        metadata: dict[str, str] | None = None,
    ) -> StoredObject:
        normalized = _normalize_key(key)
        self.ensure_bucket()
        sha256 = sha256_bytes(data)
        existing = self._lookup_key(normalized)
        if existing is not None:
            if existing.sha256 != sha256:
                raise ArtifactIntegrityError(
                    f"Immutable object key already contains different bytes: {normalized}"
                )
            return self._to_stored(existing)

        entry = self._upload_bytes(data, normalized, sha256, metadata or {})
        entry = self._dedupe_after_write(entry)
        self._cache_put(entry)
        return self._to_stored(entry)

    def get_file(
        self, key: str, destination: Path, *, max_bytes: int | None = None
    ) -> StoredObject:
        normalized = _normalize_key(key)
        entry = self._lookup_key(normalized)
        if entry is None:
            raise FileNotFoundError(normalized)
        if max_bytes is not None and entry.size_bytes > max_bytes:
            raise ArtifactIntegrityError(f"Object exceeds configured byte limit: {normalized}")

        token = self._auth.get_token()
        url = _require_google_https(f"{_FILES_URL}/{entry.file_id}")
        params = {"alt": "media", "supportsAllDrives": "true"}

        for attempt in range(self._max_retries + 1):
            with self._client.stream(
                "GET",
                url,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            ) as response:
                if response.status_code == 401 and attempt == 0:
                    token = self._auth.get_token(force_refresh=True)
                    continue
                if self._is_retryable(response) and attempt < self._max_retries:
                    self._sleep(self._backoff_seconds(attempt, response))
                    continue
                if response.status_code == 404:
                    self._cache_evict(normalized)
                    raise FileNotFoundError(normalized)
                if response.status_code >= 400:
                    raise ArtifactIntegrityError(
                        f"Google Drive download failed for {normalized} (HTTP {response.status_code})"
                    )
                total, actual = _write_bounded_stream(
                    response.iter_bytes(_STREAM_CHUNK_BYTES),
                    destination,
                    key=normalized,
                    max_bytes=max_bytes,
                    expected_length=entry.size_bytes,
                    expected_sha256=entry.sha256,
                    secondary_sha256=entry.server_sha256,
                )
                return StoredObject(
                    bucket=self.bucket,
                    key=normalized,
                    size_bytes=total,
                    checksum_sha256=actual,
                    etag=entry.file_id,
                    local_path=destination,
                )
        raise ArtifactIntegrityError(f"Google Drive download exhausted retries for {normalized}")

    def delete(self, key: str) -> None:
        normalized = _normalize_key(key)
        if self._package_only_delete and _PACKAGE_KEY_PATTERN.fullmatch(normalized) is None:
            raise PermissionError(
                f"Worker Drive delete policy allows only filing packages: {normalized}"
            )
        matches = self._query_key_entries(normalized)
        for entry in matches:
            self._trash_file(entry.file_id)
        self._cache_evict(normalized)

    def list_objects(self, prefix: str = "") -> Iterator[tuple[str, int]]:
        """Yield `(key, size_bytes)` for every active object under `prefix`, in key order."""
        normalized_prefix = prefix.lstrip("/")
        results: dict[str, int] = {}
        page_token: str | None = None
        query = f"'{self.root_folder_id}' in parents and trashed = false"
        while True:
            params: dict[str, str] = {
                "q": query,
                "spaces": "drive",
                "pageSize": "1000",
                "fields": "nextPageToken,files(id,description,size,sha256Checksum,appProperties,createdTime)",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            response = self._request("GET", _FILES_URL, params=params)
            if response.status_code != 200:
                raise ArtifactIntegrityError(
                    f"Google Drive list failed (HTTP {response.status_code})"
                )
            payload = response.json()
            for raw in payload.get("files", []):
                entry = self._parse_entry(raw)
                if entry is None:
                    continue
                if entry.key.startswith(normalized_prefix):
                    results.setdefault(entry.key, entry.size_bytes)
                    self._cache_put(entry)
            page_token = payload.get("nextPageToken")
            if not page_token:
                break
        for key in sorted(results):
            yield key, results[key]

    def _pace_write(self) -> None:
        with self._write_lock:
            now = time.monotonic()
            if now < self._next_write_at:
                self._sleep(self._next_write_at - now)
                now = time.monotonic()
            self._next_write_at = now + self._min_write_interval

    def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        json_body: dict[str, Any] | None = None,
        is_write: bool = False,
    ) -> httpx.Response:
        _require_google_https(url)
        if is_write:
            self._pace_write()
        token = self._auth.get_token()
        for attempt in range(self._max_retries + 1):
            req_headers = {"Authorization": f"Bearer {token}", **(headers or {})}
            response = self._client.request(
                method,
                url,
                params=params,
                headers=req_headers,
                content=content,
                json=json_body,
            )
            if response.status_code == 401 and attempt == 0:
                token = self._auth.get_token(force_refresh=True)
                continue
            if self._is_retryable(response) and attempt < self._max_retries:
                self._sleep(self._backoff_seconds(attempt, response))
                continue
            return response
        return response

    @staticmethod
    def _is_retryable(response: httpx.Response) -> bool:
        if response.status_code in _RETRYABLE_STATUSES:
            return True
        if response.status_code == 403:
            try:
                errors = response.json().get("error", {}).get("errors", [])
            except ValueError:
                return False
            return any(item.get("reason") in _RATE_LIMIT_REASONS for item in errors)
        return False

    @staticmethod
    def _backoff_seconds(attempt: int, response: httpx.Response) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.25, min(60.0, float(retry_after)))
            except ValueError:
                pass
        base = min(30.0, 0.5 * (2**attempt))
        return float(base + random.uniform(0.0, base * 0.25))

    def _build_metadata(
        self, normalized_key: str, sha256: str, metadata: dict[str, str]
    ) -> dict[str, Any]:
        key_digest = _key_hash(normalized_key)
        app_properties: dict[str, str] = {
            "object_key_sha256": key_digest,
            "sha256": sha256,
        }
        # Google Drive limits each appProperties entry to 124 UTF-8 bytes (key + value).
        for prop_key, prop_val in metadata.items():
            safe_key = f"m_{prop_key}"
            if len(safe_key.encode("utf-8")) + len(str(prop_val).encode("utf-8")) <= 120:
                app_properties[safe_key] = str(prop_val)
        leaf = normalized_key.rsplit("/", 1)[-1]
        return {
            "name": f"{key_digest[:12]}-{leaf}",
            "parents": [self.root_folder_id],
            "description": normalized_key,
            "appProperties": app_properties,
        }

    def _upload_bytes(
        self, data: bytes, normalized_key: str, sha256: str, metadata: dict[str, str]
    ) -> _DriveEntry:
        meta = self._build_metadata(normalized_key, sha256, metadata)
        if len(data) > _MULTIPART_THRESHOLD_BYTES:
            return self._resumable_upload(iter((data,)), len(data), meta, normalized_key, sha256)
        return self._multipart_upload(data, meta, normalized_key, sha256)

    def _upload_file(
        self,
        source: Path,
        normalized_key: str,
        sha256: str,
        size_bytes: int,
        metadata: dict[str, str],
    ) -> _DriveEntry:
        meta = self._build_metadata(normalized_key, sha256, metadata)
        if size_bytes <= _MULTIPART_THRESHOLD_BYTES:
            return self._multipart_upload(source.read_bytes(), meta, normalized_key, sha256)

        def chunk_reader() -> Iterator[bytes]:
            with source.open("rb") as handle:
                while chunk := handle.read(_RESUMABLE_CHUNK_BYTES):
                    yield chunk

        return self._resumable_upload(chunk_reader(), size_bytes, meta, normalized_key, sha256)

    def _multipart_upload(
        self,
        data: bytes,
        meta: dict[str, Any],
        normalized_key: str,
        sha256: str,
    ) -> _DriveEntry:
        boundary = f"xbrl_{sha256[:24]}"
        meta_bytes = json.dumps(meta, separators=(",", ":")).encode("utf-8")
        body = b"".join(
            (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode(
                    "ascii"
                ),
                meta_bytes,
                f"\r\n--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n".encode(
                    "ascii"
                ),
                data,
                f"\r\n--{boundary}--\r\n".encode("ascii"),
            )
        )
        response = self._request(
            "POST",
            _UPLOAD_URL,
            params={
                "uploadType": "multipart",
                "supportsAllDrives": "true",
                "fields": "id,description,size,sha256Checksum,appProperties,createdTime",
            },
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
            content=body,
            is_write=True,
        )
        if response.status_code not in {200, 201}:
            raise ArtifactIntegrityError(
                f"Google Drive upload failed for {normalized_key} (HTTP {response.status_code})"
            )
        return self._verify_uploaded(response.json(), normalized_key, sha256, len(data))

    def _resumable_upload(
        self,
        chunks: Iterable[bytes],
        total_bytes: int,
        meta: dict[str, Any],
        normalized_key: str,
        sha256: str,
    ) -> _DriveEntry:
        init = self._request(
            "POST",
            _UPLOAD_URL,
            params={
                "uploadType": "resumable",
                "supportsAllDrives": "true",
                "fields": "id,description,size,sha256Checksum,appProperties,createdTime",
            },
            headers={
                "X-Upload-Content-Type": "application/octet-stream",
                "X-Upload-Content-Length": str(total_bytes),
            },
            json_body=meta,
            is_write=True,
        )
        if init.status_code not in {200, 201}:
            raise ArtifactIntegrityError(
                f"Google Drive resumable upload init failed for {normalized_key} "
                f"(HTTP {init.status_code})"
            )
        session_url = init.headers.get("Location")
        if not session_url:
            raise ArtifactIntegrityError(
                f"Google Drive resumable upload returned no Location header for {normalized_key}"
            )
        _require_google_https(session_url)
        offset = 0
        last_response: httpx.Response | None = None
        for chunk in chunks:
            if not chunk:
                continue
            end = offset + len(chunk) - 1
            last_response = self._request(
                "PUT",
                session_url,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end}/{total_bytes}",
                },
                content=chunk,
            )
            if last_response.status_code not in {200, 201, 308}:
                raise ArtifactIntegrityError(
                    f"Google Drive resumable chunk failed for {normalized_key} "
                    f"(HTTP {last_response.status_code})"
                )
            offset += len(chunk)
        if last_response is None or last_response.status_code not in {200, 201}:
            raise ArtifactIntegrityError(
                f"Google Drive resumable upload did not complete for {normalized_key}"
            )
        return self._verify_uploaded(last_response.json(), normalized_key, sha256, total_bytes)

    def _verify_uploaded(
        self, raw: dict[str, Any], normalized_key: str, sha256: str, size_bytes: int
    ) -> _DriveEntry:
        entry = self._parse_entry(raw, fallback_key=normalized_key, fallback_sha256=sha256)
        if entry is None:
            raise ArtifactIntegrityError(
                f"Google Drive upload response missing file metadata for {normalized_key}"
            )
        if entry.server_sha256 and entry.server_sha256 != sha256:
            self._trash_file(entry.file_id)
            raise ArtifactIntegrityError(
                f"Google Drive server checksum mismatch for {normalized_key}"
            )
        if entry.size_bytes != size_bytes:
            self._trash_file(entry.file_id)
            raise ArtifactIntegrityError(f"Google Drive server size mismatch for {normalized_key}")
        return entry

    def _dedupe_after_write(self, written: _DriveEntry) -> _DriveEntry:
        """Detect concurrent writes to the same key (Drive allows duplicate names)."""
        matches = self._query_key_entries(written.key)
        if len(matches) <= 1:
            return written
        matches.sort(key=lambda item: (item.created_time, item.file_id))
        winner = matches[0]
        for entry in matches[1:]:
            if entry.sha256 != winner.sha256:
                self._trash_file(written.file_id)
                raise ArtifactIntegrityError(
                    f"Concurrent writer used immutable key with different bytes: {written.key}"
                )
            if entry.file_id != winner.file_id:
                self._trash_file(entry.file_id)
        return winner

    def _trash_file(self, file_id: str) -> None:
        response = self._request(
            "PATCH",
            f"{_FILES_URL}/{file_id}",
            params={"supportsAllDrives": "true"},
            json_body={"trashed": True},
            is_write=True,
        )
        if response.status_code not in {200, 204, 404}:
            logger.warning("gdrive_trash_failed", file_id=file_id, status_code=response.status_code)

    def _lookup_key(self, normalized_key: str) -> _DriveEntry | None:
        with self._cache_lock:
            cached = self._key_cache.get(normalized_key)
        if cached is not None:
            return cached
        matches = self._query_key_entries(normalized_key)
        if not matches:
            return None
        matches.sort(key=lambda item: (item.created_time, item.file_id))
        winner = matches[0]
        self._cache_put(winner)
        return winner

    def _query_key_entries(self, normalized_key: str) -> list[_DriveEntry]:
        digest = _key_hash(normalized_key)
        query = (
            f"'{self.root_folder_id}' in parents and trashed = false "
            f"and appProperties has {{ key='object_key_sha256' and value='{digest}' }}"
        )
        response = self._request(
            "GET",
            _FILES_URL,
            params={
                "q": query,
                "spaces": "drive",
                "pageSize": "10",
                "fields": "files(id,description,size,sha256Checksum,appProperties,createdTime)",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
        )
        if response.status_code != 200:
            raise ArtifactIntegrityError(
                f"Google Drive lookup failed for {normalized_key} (HTTP {response.status_code})"
            )
        entries: list[_DriveEntry] = []
        for raw in response.json().get("files", []):
            entry = self._parse_entry(raw)
            if entry is not None and entry.key == normalized_key:
                entries.append(entry)
        return entries

    @staticmethod
    def _parse_entry(
        raw: dict[str, Any],
        *,
        fallback_key: str | None = None,
        fallback_sha256: str | None = None,
    ) -> _DriveEntry | None:
        file_id = str(raw.get("id", "")).strip()
        key = str(raw.get("description") or fallback_key or "").strip()
        if not file_id or not key:
            return None
        props = raw.get("appProperties") or {}
        server_sha = str(raw.get("sha256Checksum", "")).strip().lower() or None
        sha256 = str(props.get("sha256") or server_sha or fallback_sha256 or "").strip().lower()
        size_raw = raw.get("size")
        size_bytes = int(size_raw) if size_raw is not None else 0
        return _DriveEntry(
            file_id=file_id,
            key=key,
            sha256=sha256,
            size_bytes=size_bytes,
            created_time=str(raw.get("createdTime", "")),
            server_sha256=server_sha,
        )

    def _cache_put(self, entry: _DriveEntry) -> None:
        with self._cache_lock:
            self._key_cache.pop(entry.key, None)
            self._key_cache[entry.key] = entry
            while len(self._key_cache) > _KEY_CACHE_MAX:
                self._key_cache.pop(next(iter(self._key_cache)))

    def _cache_evict(self, normalized_key: str) -> None:
        with self._cache_lock:
            self._key_cache.pop(normalized_key, None)

    def _to_stored(self, entry: _DriveEntry) -> StoredObject:
        return StoredObject(
            bucket=self.bucket,
            key=entry.key,
            size_bytes=entry.size_bytes,
            checksum_sha256=entry.sha256,
            etag=entry.file_id,
        )
