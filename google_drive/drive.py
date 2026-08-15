from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from config import Settings
from google_drive.auth import GoogleAuthService


logger = logging.getLogger(__name__)
ProgressCallback = Callable[[int], Awaitable[None]]
SessionCallback = Callable[[str], Awaitable[None]]


class DriveApiError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None, reason: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason


class DriveUploadCompleted(DriveApiError):
    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__("Resumable upload already completed", 200)
        self.result = result


class DriveService:
    def __init__(self, settings: Settings, auth: GoogleAuthService) -> None:
        self.settings = settings
        self.auth = auth
        self.base_url = "https://www.googleapis.com/drive/v3"
        self.upload_base_url = "https://www.googleapis.com/upload/drive/v3"

    async def _request(
        self,
        method: str,
        url: str,
        telegram_user_id: int,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        content: bytes | None = None,
        timeout: float = 60,
    ) -> httpx.Response:
        credentials = await self.auth.get_credentials(telegram_user_id)
        merged_headers = {"Authorization": f"Bearer {credentials.token}"}
        if headers:
            merged_headers.update(headers)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.request(
                method,
                url,
                params=params,
                headers=merged_headers,
                json=json_body,
                content=content,
            )
        if response.status_code >= 400:
            message, reason = _parse_drive_error(response)
            raise DriveApiError(message, response.status_code, reason)
        return response

    async def get_folder(self, telegram_user_id: int, folder_id: str) -> dict[str, Any]:
        response = await self._request(
            "GET",
            f"{self.base_url}/files/{folder_id}",
            telegram_user_id,
            params={
                "fields": "id,name,mimeType,trashed,webViewLink,driveId",
                "supportsAllDrives": "true",
            },
        )
        folder = response.json()
        if folder.get("mimeType") != "application/vnd.google-apps.folder" or folder.get("trashed"):
            raise DriveApiError("The selected Drive item is not an active folder")
        return folder

    async def list_folders(self, telegram_user_id: int, parent_id: str = "root", page_token: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
        params: dict[str, Any] = {
            "q": f"'{parent_id}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
            "pageSize": "25",
            "orderBy": "name_natural",
            "fields": "nextPageToken,files(id,name,parents,webViewLink)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token:
            params["pageToken"] = page_token
        response = await self._request("GET", f"{self.base_url}/files", telegram_user_id, params=params)
        data = response.json()
        return data.get("files", []), data.get("nextPageToken")

    async def create_folder(self, telegram_user_id: int, name: str, parent_id: str = "root") -> dict[str, Any]:
        response = await self._request(
            "POST",
            f"{self.base_url}/files",
            telegram_user_id,
            params={"fields": "id,name,mimeType,webViewLink,parents", "supportsAllDrives": "true"},
            headers={"Content-Type": "application/json"},
            json_body={
                "name": name.strip(),
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_id],
            },
        )
        return response.json()

    async def ensure_folder(self, telegram_user_id: int, name: str, parent_id: str) -> dict[str, Any]:
        escaped = name.replace("\\", "\\\\").replace("'", "\\'")
        response = await self._request(
            "GET",
            f"{self.base_url}/files",
            telegram_user_id,
            params={
                "q": f"'{parent_id}' in parents and name = '{escaped}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
                "pageSize": "1",
                "fields": "files(id,name,mimeType,parents,webViewLink)",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
        )
        matches = response.json().get("files", [])
        return matches[0] if matches else await self.create_folder(telegram_user_id, name, parent_id)

    async def organization_folder(
        self,
        telegram_user_id: int,
        root_folder_id: str,
        root_folder_name: str | None,
        mime_type: str,
        mode: str,
    ) -> tuple[str, str]:
        if mode == "none":
            return root_folder_id, root_folder_name or root_folder_id
        if mode == "type":
            category = _mime_category(mime_type)
            folder = await self.ensure_folder(telegram_user_id, category, root_folder_id)
            return folder["id"], f"{root_folder_name or root_folder_id} / {category}"
        if mode == "date":
            from datetime import datetime, timezone
            current = datetime.now(timezone.utc)
            path = [str(current.year), current.strftime("%B"), str(current.day)]
            parent_id = root_folder_id
            labels = [root_folder_name or root_folder_id]
            for label in path:
                folder = await self.ensure_folder(telegram_user_id, label, parent_id)
                parent_id = folder["id"]
                labels.append(label)
            return parent_id, " / ".join(labels)
        raise DriveApiError(f"Unsupported organization mode: {mode}")

    async def list_duplicates(self, telegram_user_id: int, folder_id: str, filename: str) -> list[dict[str, Any]]:
        escaped = filename.replace("\\", "\\\\").replace("'", "\\'")
        response = await self._request(
            "GET",
            f"{self.base_url}/files",
            telegram_user_id,
            params={
                "q": f"'{folder_id}' in parents and name = '{escaped}' and trashed = false",
                "pageSize": "100",
                "fields": "files(id,name,size,mimeType,parents,webViewLink)",
                "spaces": "drive",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
        )
        return response.json().get("files", [])

    async def resolve_duplicate(
        self,
        telegram_user_id: int,
        folder_id: str,
        filename: str,
        mode: str,
    ) -> tuple[str, str | None]:
        if mode == "allow":
            return filename, None
        duplicates = await self.list_duplicates(telegram_user_id, folder_id, filename)
        if not duplicates:
            return filename, None
        if mode == "replace":
            return filename, duplicates[0]["id"]
        stem, suffix = os.path.splitext(filename)
        used = {item.get("name") for item in duplicates}
        index = 1
        candidate = f"{stem} ({index}){suffix}"
        while candidate in used or await self.list_duplicates(telegram_user_id, folder_id, candidate):
            index += 1
            candidate = f"{stem} ({index}){suffix}"
        return candidate, None

    async def upload_file(
        self,
        telegram_user_id: int,
        path: Path,
        filename: str,
        mime_type: str | None,
        folder_id: str,
        duplicate_mode: str,
        *,
        on_progress: ProgressCallback | None = None,
        on_session: SessionCallback | None = None,
        existing_session_uri: str | None = None,
    ) -> dict[str, Any]:
        size = path.stat().st_size
        content_type = mime_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        final_name, existing_file_id = await self.resolve_duplicate(
            telegram_user_id, folder_id, filename, duplicate_mode
        )
        metadata: dict[str, Any] = {"name": final_name, "mimeType": content_type}
        if existing_file_id is None:
            metadata["parents"] = [folder_id]
        session_uri = existing_session_uri
        restarted = False
        while True:
            if not session_uri:
                session_uri = await self._start_resumable_session(
                    telegram_user_id,
                    metadata,
                    content_type,
                    size,
                    existing_file_id,
                )
                if on_session:
                    await on_session(session_uri)
            try:
                return await self._transfer_resumable(
                    telegram_user_id,
                    path,
                    session_uri,
                    size,
                    content_type,
                    on_progress,
                )
            except DriveUploadCompleted as exc:
                return exc.result
            except DriveApiError as exc:
                if exc.status_code == 404 and not restarted:
                    logger.warning("Drive resumable session expired; restarting upload for %s", filename)
                    session_uri = None
                    restarted = True
                    continue
                raise

    async def _start_resumable_session(
        self,
        telegram_user_id: int,
        metadata: dict[str, Any],
        content_type: str,
        size: int,
        existing_file_id: str | None,
    ) -> str:
        if existing_file_id:
            url = f"{self.upload_base_url}/files/{existing_file_id}"
            method = "PATCH"
        else:
            url = f"{self.upload_base_url}/files"
            method = "POST"
        credentials = await self.auth.get_credentials(telegram_user_id)
        headers = {
            "Authorization": f"Bearer {credentials.token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": content_type,
            "X-Upload-Content-Length": str(size),
        }
        params = {"uploadType": "resumable", "supportsAllDrives": "true"}
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.request(method, url, params=params, headers=headers, json=metadata)
        if response.status_code >= 400:
            message, reason = _parse_drive_error(response)
            raise DriveApiError(message, response.status_code, reason)
        session_uri = response.headers.get("location")
        if not session_uri:
            raise DriveApiError("Google Drive did not return a resumable upload session URI")
        return session_uri

    async def _transfer_resumable(
        self,
        telegram_user_id: int,
        path: Path,
        session_uri: str,
        total_size: int,
        content_type: str,
        on_progress: ProgressCallback | None,
    ) -> dict[str, Any]:
        offset = await self._query_resume_offset(session_uri, telegram_user_id, total_size)
        chunk_size = self.settings.upload_chunk_size
        with path.open("rb") as file_handle:
            file_handle.seek(offset)
            while offset < total_size:
                chunk = file_handle.read(min(chunk_size, total_size - offset))
                if not chunk:
                    raise DriveApiError("Local staging file ended before the expected size")
                end = offset + len(chunk) - 1
                response = await self._put_chunk_with_recovery(
                    session_uri,
                    telegram_user_id,
                    chunk,
                    offset,
                    end,
                    total_size,
                    content_type,
                )
                if response.status_code in {200, 201}:
                    result = response.json()
                    if on_progress:
                        await on_progress(100)
                    return result
                if response.status_code != 308:
                    message, reason = _parse_drive_error(response)
                    raise DriveApiError(message, response.status_code, reason)
                range_header = response.headers.get("range", "")
                if range_header.startswith("bytes=") and "-" in range_header:
                    offset = int(range_header.split("-", 1)[1]) + 1
                else:
                    offset = end + 1
                file_handle.seek(offset)
                if on_progress:
                    await on_progress(min(99, int(offset * 100 / total_size) if total_size else 100))
        raise DriveApiError("Upload ended without a completion response")

    async def _put_chunk_with_recovery(
        self,
        session_uri: str,
        telegram_user_id: int,
        chunk: bytes,
        start: int,
        end: int,
        total_size: int,
        content_type: str,
    ) -> httpx.Response:
        credentials = await self.auth.get_credentials(telegram_user_id)
        headers = {
            "Authorization": f"Bearer {credentials.token}",
            "Content-Length": str(len(chunk)),
            "Content-Type": content_type,
            "Content-Range": f"bytes {start}-{end}/{total_size}",
        }
        last_error: Exception | None = None
        for attempt in range(5):
            try:
                async with httpx.AsyncClient(timeout=180) as client:
                    response = await client.put(session_uri, headers=headers, content=chunk)
                if response.status_code in {200, 201, 308}:
                    return response
                if response.status_code in {500, 502, 503, 504}:
                    last_error = DriveApiError("Transient Google Drive upload error", response.status_code)
                else:
                    return response
            except httpx.HTTPError as exc:
                last_error = exc
            await asyncio.sleep(min(2**attempt, 20))
            # Refreshing the access token is intentionally done on the next attempt by rebuilding headers.
            credentials = await self.auth.get_credentials(telegram_user_id)
            headers["Authorization"] = f"Bearer {credentials.token}"
        if last_error:
            raise DriveApiError(f"Drive upload failed after retries: {last_error}") from last_error
        raise DriveApiError("Drive upload failed after retries")

    async def _query_resume_offset(self, session_uri: str, telegram_user_id: int, total_size: int) -> int:
        credentials = await self.auth.get_credentials(telegram_user_id)
        headers = {
            "Authorization": f"Bearer {credentials.token}",
            "Content-Length": "0",
            "Content-Range": f"bytes */{total_size}",
        }
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.put(session_uri, headers=headers, content=b"")
        if response.status_code in {200, 201}:
            return_result = response.json()
            raise DriveUploadCompleted(return_result)
        if response.status_code == 404:
            raise DriveApiError("Resumable upload session expired", 404)
        if response.status_code != 308:
            message, reason = _parse_drive_error(response)
            raise DriveApiError(message, response.status_code, reason)
        range_header = response.headers.get("range", "")
        if range_header.startswith("bytes=") and "-" in range_header:
            return int(range_header.split("-", 1)[1]) + 1
        return 0


def _mime_category(mime_type: str) -> str:
    mime = (mime_type or "").lower()
    if mime.startswith("video/"):
        return "Videos"
    if mime.startswith("image/"):
        return "Images"
    if mime.startswith("audio/"):
        return "Audio"
    if mime in {"application/zip", "application/x-rar-compressed", "application/vnd.rar", "application/x-7z-compressed", "application/gzip", "application/x-tar"}:
        return "Archives"
    return "Documents"


def _parse_drive_error(response: httpx.Response) -> tuple[str, str | None]:
    try:
        data = response.json()
        error = data.get("error", data)
        message = error.get("message", response.text[:500])
        errors = error.get("errors") or []
        reason = errors[0].get("reason") if errors else None
        return message, reason
    except (ValueError, json.JSONDecodeError):
        return response.text[:500] or "Google Drive request failed", None
