"""DingTalk application-robot file transport. Credentials never enter model input."""

from __future__ import annotations

import json
import re
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .workspace_files import WorkspaceFileError, store_attachment

MAX_FILE_BYTES = 20 * 1024 * 1024
FILE_TYPES = frozenset({"xlsx", "pdf", "zip", "rar", "doc", "docx"})


class FileTransferError(ValueError):
    """Messages are safe to expose: no signed URLs, download codes or tokens."""


class FileNotSentError(FileTransferError):
    """Connection establishment failed before submission."""


def validate_upload(filename: str, content: bytes) -> None:
    """Check the same transport limits before saving or sending an artifact."""
    if not content or len(content) > MAX_FILE_BYTES:
        raise FileTransferError("Files must be nonempty and no larger than 20 MiB.")
    if Path(filename).suffix.lower().lstrip(".") not in FILE_TYPES:
        raise FileTransferError(
            "DingTalk file messages support XLSX, PDF, DOC, DOCX, ZIP and RAR. Use XLSX for spreadsheets or ZIP for other formats."
        )
    if re.search(r'[\r\n"\\/\x00]', filename):
        raise FileTransferError("Invalid attachment filename.")


@dataclass(frozen=True)
class FileDestination:
    conversation_type: str
    conversation_id: str
    staff_id: str

    def payload(self) -> tuple[str, dict]:
        if self.conversation_type == "1" and self.staff_id:
            return "/v1.0/robot/oToMessages/batchSend", {"userIds": [self.staff_id]}
        if self.conversation_type == "2" and self.conversation_id:
            return "/v1.0/robot/groupMessages/send", {
                "openConversationId": self.conversation_id
            }
        raise FileTransferError("The current chat has no valid file destination.")


def _download_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        raise FileTransferError(
            "Customer360 blocked an invalid attachment download URL."
        ) from None
    # URLs come only from DingTalk's authenticated download API, never the model.
    # Keep redirects on its media/CDN infrastructure and never forward auth headers.
    domains = ("dingtalk.com", "aliyuncs.com", "alicdn.com", "alimedia.cn")
    # DingTalk may return HTTP OSS links. OSS bucket endpoints support TLS with
    # the same signed path/query. Change only the scheme, never re-encode tokens.
    if (
        parsed.scheme == "http"
        and port is None
        and not parsed.username and not parsed.password
        and re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]\.oss-[a-z0-9-]+\.aliyuncs\.com", host)
    ):
        url = "https" + url[url.index(":"):]
        parsed = urlsplit(url)
    # Identify the local rejection without exposing a signed path/query or
    # misreporting our validation as a rejection by DingTalk's API.
    safe_host = host if re.fullmatch(r"[a-z0-9.-]{1,253}", host) else "invalid hostname"
    reason = (
        "HTTPS is required" if parsed.scheme != "https" else
        "embedded credentials are not allowed" if parsed.username or parsed.password else
        "the port is not supported" if port not in (None, 443) else
        "the media hostname is not recognized" if not any(
            host == d or host.endswith("." + d) for d in domains
        ) else None
    )
    if reason:
        raise FileTransferError(
            f"Customer360 blocked the attachment download: {reason} (host: {safe_host}). "
            "This is a Customer360 download check, not a DingTalk permission rejection."
        )
    return url


class _NoApiRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise FileTransferError("Unexpected redirect from the DingTalk file API.")


class _MediaRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = _download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _DownloadStream:
    """Limit total streaming time even when a peer keeps sending tiny chunks."""

    def __init__(self, response, timeout: int) -> None:
        self.read_chunk = getattr(response, "read1", response.read)
        self.deadline = time.monotonic() + timeout

    def read(self, size: int) -> bytes:
        if time.monotonic() >= self.deadline:
            raise FileTransferError(
                "Attachment download timed out; please attach it again."
            )
        return self.read_chunk(size)


class DingTalkFileClient:
    def __init__(
        self,
        *,
        access_token: Callable[[], str],
        robot_code: str,
        timeout_seconds: int = 30,
        opener=None,
        download_opener=None,
    ) -> None:
        self.access_token = access_token
        self.robot_code = robot_code
        self.timeout_seconds = timeout_seconds
        self._open = opener or build_opener(_NoApiRedirects()).open
        self._download_open = download_opener or build_opener(_MediaRedirects()).open
        if not robot_code:
            raise ValueError("DingTalk robot code is required for file transfers.")

    def _token(self) -> str:
        try:
            token = str(self.access_token() or "")
        except Exception:
            raise FileTransferError(
                "DingTalk application authentication failed."
            ) from None
        if not token:
            raise FileTransferError(
                "DingTalk did not issue an application access token."
            )
        return token

    def _request(self, request: Request) -> dict:
        for attempt in range(3):
            try:
                return self._request_once(request)
            except FileNotSentError:
                if attempt == 2:
                    raise
                time.sleep(2 ** (attempt + 1))

    def _request_once(self, request: Request) -> dict:
        try:
            with self._open(request, timeout=self.timeout_seconds) as response:
                data = response.read(1_000_001)
                if len(data) > 1_000_000:
                    raise FileTransferError(
                        "DingTalk returned an oversized file API response."
                    )
                result = json.loads(data)
        except HTTPError as error:
            # Bodies/exception strings may contain signed URLs or tokens.
            raise FileTransferError(
                f"DingTalk file API rejected the request (HTTP {error.code})."
            ) from None
        except (URLError, OSError, TimeoutError) as error:
            reason = error.reason if isinstance(error, URLError) else error
            if isinstance(reason, (socket.gaierror, ConnectionRefusedError)):
                raise FileNotSentError("DingTalk connection could not be established; request was not sent.") from None
            raise FileTransferError(
                "DingTalk file API connection failed; delivery may be unconfirmed."
            ) from None
        except (ValueError, UnicodeError):
            raise FileTransferError(
                "DingTalk returned an invalid file API response."
            ) from None
        if not isinstance(result, dict) or result.get("errcode", 0) != 0:
            raise FileTransferError("DingTalk rejected the file API request.")
        return result

    def _json(self, path: str, body: dict) -> dict:
        return self._request(
            Request(
                "https://api.dingtalk.com" + path,
                data=json.dumps(body, ensure_ascii=False).encode(),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "x-acs-dingtalk-access-token": self._token(),
                },
            )
        )

    def download(
        self,
        *,
        download_code: str,
        root: Path,
        folder: tuple[str, ...],
        name: str,
        max_bytes: int = MAX_FILE_BYTES,
    ) -> Path:
        result = self._json(
            "/v1.0/robot/messageFiles/download",
            {"robotCode": self.robot_code, "downloadCode": download_code},
        )
        url = result.get("downloadUrl")
        if not isinstance(url, str):
            raise FileTransferError(
                "DingTalk did not provide an attachment download URL."
            )
        try:
            with self._download_open(
                Request(_download_url(url)), timeout=self.timeout_seconds
            ) as response:
                return store_attachment(
                    root,
                    folder,
                    name,
                    _DownloadStream(response, self.timeout_seconds),
                    max_bytes=max_bytes,
                )
        except WorkspaceFileError:
            raise
        except (URLError, OSError, TimeoutError):
            raise FileTransferError(
                "Attachment download failed; please attach the file again."
            ) from None

    def prepare(self, filename: str, content: bytes):
        """Validate bytes locally before claiming a potentially visible send."""
        from .native_file_delivery import PreparedFile
        validate_upload(filename, content)
        return PreparedFile(filename, content)

    def send(self, destination: FileDestination, *, prepared, filename: str, delivery_key=None, source=None):
        from .native_file_delivery import NativeFileDelivery
        if prepared.filename != filename:
            raise FileTransferError("Prepared file name differs from the delivery.")
        return NativeFileDelivery(self.robot_code).send(destination, prepared, delivery_key=delivery_key, source=source)
