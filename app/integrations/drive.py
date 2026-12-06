from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlparse

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from app.assets.state import MediaType

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]

ALLOWED_IMAGE_MIMES: frozenset[str] = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/webp",
    }
)
ALLOWED_VIDEO_MIMES: frozenset[str] = frozenset(
    {
        "video/mp4",
        "video/quicktime",
    }
)
ALLOWED_MEDIA_MIMES: frozenset[str] = ALLOWED_IMAGE_MIMES | ALLOWED_VIDEO_MIMES

_DOWNLOAD_CHUNK_BYTES = 4 * 1024 * 1024  # 4 MiB streaming chunks


def classify_media_type(mime_type: str) -> MediaType | None:
    normalized = mime_type.strip().lower()
    if normalized in ALLOWED_IMAGE_MIMES:
        return MediaType.IMAGE
    if normalized in ALLOWED_VIDEO_MIMES:
        return MediaType.VIDEO
    return None


_DRIVE_FOLDER_PATH_RE = re.compile(r"/folders/([A-Za-z0-9_-]+)")


def extract_drive_folder_id(raw: str) -> str:
    """
    Extract a Google Drive folder ID from either a full Drive folder URL
    (e.g. 'https://drive.google.com/drive/folders/1AbCdEf...?usp=sharing')
    or a raw folder ID string.
    """
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if "drive.google.com" in cleaned or cleaned.startswith(("http://", "https://")):
        parsed = urlparse(cleaned)
        match = _DRIVE_FOLDER_PATH_RE.search(parsed.path)
        if match:
            return match.group(1)
        qs_id = parse_qs(parsed.query).get("id")
        if qs_id and qs_id[0].strip():
            return qs_id[0].strip()
    return cleaned


def is_placeholder_folder_id(folder_id: str) -> bool:
    """Return True if folder_id is empty or an unconfigured seed placeholder."""
    cleaned = folder_id.strip().lower()
    return not cleaned or cleaned.startswith("replace-with-")


@dataclass(frozen=True, slots=True)
class DriveCredentialsStatus:
    found: bool
    credentials_path: str
    service_account_email: str | None = None
    project_id: str | None = None
    error: str | None = None


def inspect_drive_credentials_file(credentials_file: str) -> DriveCredentialsStatus:
    """Read client_email and project_id from the service account JSON without network calls."""
    cred_path = Path(credentials_file)
    if not cred_path.is_file():
        return DriveCredentialsStatus(
            found=False,
            credentials_path=credentials_file,
            error=f"Credentials file not found at '{credentials_file}'",
        )
    try:
        raw_data = json.loads(cred_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return DriveCredentialsStatus(
            found=True,
            credentials_path=credentials_file,
            error=f"Invalid JSON in credentials file: {exc}",
        )
    if not isinstance(raw_data, dict):
        return DriveCredentialsStatus(
            found=True,
            credentials_path=credentials_file,
            error="Credentials JSON root must be an object",
        )
    email = raw_data.get("client_email")
    project_id = raw_data.get("project_id")
    if not isinstance(email, str) or not email.strip():
        return DriveCredentialsStatus(
            found=True,
            credentials_path=credentials_file,
            error="Credentials JSON missing 'client_email' (must be a Google Service Account key)",
        )
    return DriveCredentialsStatus(
        found=True,
        credentials_path=credentials_file,
        service_account_email=email.strip(),
        project_id=str(project_id).strip() if project_id else None,
    )


class DriveError(Exception):
    """Base error for Google Drive operations."""


class DriveTransientError(DriveError):
    """Retryable Google Drive error (429 / 5xx / transport)."""


class DrivePermanentError(DriveError):
    """Non-retryable Drive error (permissions, missing file, oversize media)."""


@dataclass(frozen=True, slots=True)
class DriveRemoteFile:
    id: str
    name: str
    mime_type: str
    size_bytes: int | None = None


class DriveGateway(Protocol):
    async def list_folder_media(
        self,
        folder_id: str,
        *,
        max_bytes: int | None = None,
    ) -> list[DriveRemoteFile]: ...

    async def download_to_path(
        self,
        file_id: str,
        destination: Path,
        *,
        max_bytes: int | None = None,
    ) -> int: ...

    async def move_file(
        self,
        file_id: str,
        *,
        from_folder_id: str,
        to_folder_id: str,
    ) -> None: ...


def _is_transient_drive_error(exc: BaseException) -> bool:
    return isinstance(exc, DriveTransientError)


def _map_http_error(exc: HttpError, action: str) -> DriveError:
    status = getattr(exc.resp, "status", 500)
    if status in (429, 500, 502, 503, 504):
        return DriveTransientError(
            f"Transient Google Drive error ({status}) during {action}: {exc}"
        )
    return DrivePermanentError(f"Permanent Google Drive error ({status}) during {action}: {exc}")


def _map_transport_error(exc: BaseException, action: str) -> DriveTransientError:
    """Map TCP/DNS/timeout failures (e.g. ConnectionRefusedError) to retryable Drive errors."""
    return DriveTransientError(
        f"Transient Google Drive transport error during {action}: {exc}"
    )


class GoogleDriveClient:
    """
    Service-account Google Drive v3 integration.
    All sync SDK calls are dispatched via asyncio.to_thread with a fresh per-thread
    service object because httplib2 inside google-api-python-client is not thread-safe.
    """

    def __init__(
        self,
        *,
        credentials_file: str,
        max_media_bytes: int = 150 * 1024 * 1024,
    ) -> None:
        self._credentials_file = credentials_file
        self._max_media_bytes = max_media_bytes

    def _build_service(self) -> Any:
        cred_path = Path(self._credentials_file)
        if not cred_path.is_file():
            raise DrivePermanentError(
                f"Google credentials file not found at '{self._credentials_file}'"
            )
        creds = service_account.Credentials.from_service_account_file(  # type: ignore[no-untyped-call]
            str(cred_path),
            scopes=DRIVE_SCOPES,
        )
        return build("drive", "v3", credentials=creds, cache_discovery=False)

    def _list_folder_sync(
        self,
        folder_id: str,
        *,
        max_bytes: int | None = None,
    ) -> list[DriveRemoteFile]:
        limit = self._max_media_bytes if max_bytes is None else max_bytes
        service = self._build_service()
        escaped_folder = folder_id.replace("'", "\\'")
        query = (
            f"'{escaped_folder}' in parents and trashed = false and "
            "(mimeType contains 'image/' or mimeType contains 'video/')"
        )
        items: list[DriveRemoteFile] = []
        page_token: str | None = None
        try:
            while True:
                resp = (
                    service.files()
                    .list(
                        q=query,
                        spaces="drive",
                        fields="nextPageToken, files(id, name, mimeType, size)",
                        pageToken=page_token,
                        pageSize=100,
                        supportsAllDrives=True,
                        includeItemsFromAllDrives=True,
                    )
                    .execute()
                )
                for raw in resp.get("files", []):
                    mime = str(raw.get("mimeType", "")).strip().lower()
                    if classify_media_type(mime) is None:
                        continue
                    raw_size = raw.get("size")
                    size_int = int(raw_size) if raw_size is not None else None
                    if size_int is not None and size_int > limit:
                        continue
                    items.append(
                        DriveRemoteFile(
                            id=str(raw["id"]),
                            name=str(raw["name"]),
                            mime_type=mime,
                            size_bytes=size_int,
                        )
                    )
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
        except HttpError as exc:
            raise _map_http_error(exc, "list_folder_media") from exc
        except (OSError, TimeoutError, ConnectionError) as exc:
            raise _map_transport_error(exc, "list_folder_media") from exc
        return items

    def _download_sync(
        self,
        file_id: str,
        destination: Path,
        *,
        max_bytes: int | None = None,
    ) -> int:
        limit = self._max_media_bytes if max_bytes is None else max_bytes
        service = self._build_service()
        request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
        total_written = 0
        try:
            with destination.open("wb") as handle:
                downloader = MediaIoBaseDownload(
                    handle,
                    request,
                    chunksize=_DOWNLOAD_CHUNK_BYTES,
                )
                done = False
                while not done:
                    _status, done = downloader.next_chunk()
                    total_written = destination.stat().st_size
                    if total_written > limit:
                        raise DrivePermanentError(
                            f"Drive file '{file_id}' exceeds max allowed size ({limit} bytes)"
                        )
        except HttpError as exc:
            destination.unlink(missing_ok=True)
            raise _map_http_error(exc, "download_to_path") from exc
        except (OSError, TimeoutError, ConnectionError) as exc:
            destination.unlink(missing_ok=True)
            raise _map_transport_error(exc, "download_to_path") from exc
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return total_written

    def _move_sync(
        self,
        file_id: str,
        from_folder_id: str,
        to_folder_id: str,
    ) -> None:
        service = self._build_service()
        try:
            meta = (
                service.files()
                .get(
                    fileId=file_id,
                    fields="parents",
                    supportsAllDrives=True,
                )
                .execute()
            )
            parents: list[str] = list(meta.get("parents", []))
            if to_folder_id in parents and from_folder_id not in parents:
                # Already moved on a prior attempt -> idempotent no-op
                return
            remove_parents = from_folder_id if from_folder_id in parents else ""
            kwargs: dict[str, Any] = {
                "fileId": file_id,
                "addParents": to_folder_id,
                "fields": "id, parents",
                "supportsAllDrives": True,
            }
            if remove_parents:
                kwargs["removeParents"] = remove_parents
            service.files().update(**kwargs).execute()
        except HttpError as exc:
            raise _map_http_error(exc, "move_file") from exc
        except (OSError, TimeoutError, ConnectionError) as exc:
            raise _map_transport_error(exc, "move_file") from exc

    @retry(
        retry=retry_if_exception(_is_transient_drive_error),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.5, min=0.5, max=4.0),
        reraise=True,
    )
    async def list_folder_media(
        self,
        folder_id: str,
        *,
        max_bytes: int | None = None,
    ) -> list[DriveRemoteFile]:
        return await asyncio.to_thread(
            self._list_folder_sync, folder_id, max_bytes=max_bytes
        )

    @retry(
        retry=retry_if_exception(_is_transient_drive_error),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1.0, min=1.0, max=6.0),
        reraise=True,
    )
    async def download_to_path(
        self,
        file_id: str,
        destination: Path,
        *,
        max_bytes: int | None = None,
    ) -> int:
        return await asyncio.to_thread(
            self._download_sync, file_id, destination, max_bytes=max_bytes
        )

    @retry(
        retry=retry_if_exception(_is_transient_drive_error),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.5, min=0.5, max=4.0),
        reraise=True,
    )
    async def move_file(
        self,
        file_id: str,
        *,
        from_folder_id: str,
        to_folder_id: str,
    ) -> None:
        await asyncio.to_thread(self._move_sync, file_id, from_folder_id, to_folder_id)
