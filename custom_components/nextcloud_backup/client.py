"""Minimal async Nextcloud WebDAV client used for storing backups.

Uses the Nextcloud chunked upload v2 API (fast, no PHP upload limits,
no single long-running request) and falls back to a plain streaming PUT
if chunked uploads are not available.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import json
import logging
from typing import Any
from urllib.parse import quote, unquote, urlsplit
import uuid
import xml.etree.ElementTree as ET

import aiohttp
from yarl import URL

from .const import CHUNK_SIZE, DOWNLOAD_CHUNK_SIZE

_LOGGER = logging.getLogger(__name__)

NS = {"d": "DAV:", "nc": "http://nextcloud.org/ns", "oc": "http://owncloud.org/ns"}

TIMEOUT_SHORT = aiohttp.ClientTimeout(total=30)
# Large transfers: no total limit, but fail if the socket stalls.
TIMEOUT_TRANSFER = aiohttp.ClientTimeout(total=None, connect=30, sock_read=600)
# Assembling the chunks on the server can take a while for big backups.
TIMEOUT_ASSEMBLE = aiohttp.ClientTimeout(total=None, connect=30, sock_read=3600)

CHUNK_RETRIES = 3

PROPFIND_TRASH = b"""<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:" xmlns:nc="http://nextcloud.org/ns">
  <d:prop>
    <nc:trashbin-filename/>
    <nc:trashbin-original-location/>
    <nc:trashbin-deletion-time/>
  </d:prop>
</d:propfind>"""

PROPFIND_FILES = b"""<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:">
  <d:prop>
    <d:resourcetype/>
    <d:getcontentlength/>
  </d:prop>
</d:propfind>"""


class NextcloudError(Exception):
    """Generic Nextcloud error."""


class CannotConnect(NextcloudError):
    """Server not reachable."""


class SSLError(CannotConnect):
    """TLS certificate problem."""


class NotNextcloud(NextcloudError):
    """The server does not look like a Nextcloud instance."""


class UntrustedDomain(NextcloudError):
    """Nextcloud refuses access through this host/IP (trusted_domains)."""


class InvalidAuth(NextcloudError):
    """Wrong username or password."""


class NotFound(NextcloudError):
    """Remote file does not exist."""


def _q(path: str) -> str:
    """URL-encode a relative path (keeps slashes)."""
    return quote(path.strip("/"), safe="/")


async def _count_progress(
    stream: AsyncIterator[bytes], progress: Callable[[int], None]
) -> AsyncIterator[bytes]:
    """Pass the stream through while reporting the number of bytes read."""
    sent = 0
    async for data in stream:
        sent += len(data)
        progress(sent)
        yield data


class NextcloudClient:
    """Async client for one Nextcloud account."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        username: str,
        password: str,
    ) -> None:
        """Initialize."""
        self._session = session
        self.base_url = base_url.rstrip("/")
        self.username = username
        self._auth = aiohttp.BasicAuth(username, password)
        # Nextcloud user id (may differ from the login name, e.g. e-mail login)
        self.user_id: str | None = None
        self._chunking_supported = True

    # ------------------------------------------------------------------ helpers

    def _url(self, encoded_path: str) -> URL:
        return URL(self.base_url + encoded_path, encoded=True)

    def _origin(self) -> str:
        parts = urlsplit(self.base_url)
        return f"{parts.scheme}://{parts.netloc}"

    def files_url(self, path: str) -> URL:
        """WebDAV URL of a file in the user's files."""
        return self._url(f"/remote.php/dav/files/{quote(self.user_id or '', safe='')}/{_q(path)}")

    def _uploads_url(self, upload_id: str, chunk: str | None = None) -> URL:
        path = f"/remote.php/dav/uploads/{quote(self.user_id or '', safe='')}/{upload_id}"
        if chunk:
            path += f"/{chunk}"
        return self._url(path)

    def _trash_url(self) -> URL:
        return self._url(f"/remote.php/dav/trashbin/{quote(self.user_id or '', safe='')}/trash")

    async def _request(
        self,
        method: str,
        url: URL,
        *,
        timeout: aiohttp.ClientTimeout = TIMEOUT_SHORT,
        **kwargs: Any,
    ) -> aiohttp.ClientResponse:
        """Perform a request, mapping connection errors."""
        headers = kwargs.pop("headers", {})
        headers.setdefault("OCS-APIRequest", "true")
        try:
            return await self._session.request(
                method, url, auth=self._auth, headers=headers, timeout=timeout, **kwargs
            )
        except (aiohttp.ClientSSLError, aiohttp.ClientConnectorCertificateError) as err:
            raise SSLError(str(err)) from err
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise CannotConnect(f"{method} {url}: {err!r}") from err

    @staticmethod
    async def _raise_for_status(resp: aiohttp.ClientResponse, *ok: int) -> None:
        if resp.status in ok:
            return
        text = ""
        try:
            text = (await resp.text())[:300]
        except Exception:  # noqa: BLE001
            pass
        if resp.status == 401:
            raise InvalidAuth("Authentication failed")
        if resp.status == 404:
            raise NotFound(str(resp.url))
        if resp.status == 400 and "untrusted domain" in text.lower():
            raise UntrustedDomain(text)
        raise NextcloudError(f"{resp.method} {resp.url} -> HTTP {resp.status}: {text}")

    # --------------------------------------------------------------- validation

    async def async_validate(self) -> None:
        """Check that the server is Nextcloud and the credentials are valid.

        Also resolves the real base URL (following redirects, e.g. http->https)
        and the Nextcloud user id.
        """
        try:
            async with self._session.get(
                URL(self.base_url + "/status.php"), timeout=TIMEOUT_SHORT
            ) as resp:
                text = await resp.text()
                final_url = str(resp.url)
                status = resp.status
        except (aiohttp.ClientSSLError, aiohttp.ClientConnectorCertificateError) as err:
            raise SSLError(str(err)) from err
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise CannotConnect(str(err)) from err

        if status == 400 and "untrusted domain" in text.lower():
            raise UntrustedDomain(text[:300])
        try:
            data = json.loads(text)
        except ValueError as err:
            raise NotNextcloud(f"status.php returned HTTP {status}") from err
        if not isinstance(data, dict) or not data.get("installed"):
            raise NotNextcloud("Nextcloud is not installed")
        if data.get("maintenance"):
            raise CannotConnect("Nextcloud is in maintenance mode")

        # Adopt redirected base URL (e.g. http -> https)
        if final_url.endswith("/status.php"):
            self.base_url = final_url[: -len("/status.php")].rstrip("/")

        resp = await self._request(
            "GET",
            self._url("/ocs/v1.php/cloud/user?format=json"),
            headers={"Accept": "application/json"},
        )
        async with resp:
            await self._raise_for_status(resp, 200)
            try:
                payload = await resp.json(content_type=None)
                self.user_id = payload["ocs"]["data"]["id"]
            except (ValueError, KeyError, TypeError) as err:
                raise NotNextcloud("Unexpected OCS response") from err
        _LOGGER.debug("Connected to %s as user id %s", self.base_url, self.user_id)

    # ------------------------------------------------------------ file handling

    async def async_ensure_folder(self, folder: str) -> None:
        """Create the folder (and parents) if needed."""
        current = ""
        for part in [p for p in folder.strip("/").split("/") if p]:
            current = f"{current}/{part}" if current else part
            resp = await self._request("MKCOL", self.files_url(current))
            async with resp:
                # 201 created, 405 already exists
                await self._raise_for_status(resp, 201, 405)

    async def async_list_folder(self, folder: str) -> list[str]:
        """Return file names in folder (non-recursive)."""
        resp = await self._request(
            "PROPFIND",
            self.files_url(folder),
            headers={"Depth": "1", "Content-Type": "application/xml"},
            data=PROPFIND_FILES,
        )
        async with resp:
            if resp.status == 404:
                return []
            await self._raise_for_status(resp, 207)
            body = await resp.read()

        names: list[str] = []
        root = ET.fromstring(body)
        for response in root.findall("d:response", NS):
            href = response.findtext("d:href", default="", namespaces=NS)
            if response.find(".//d:resourcetype/d:collection", NS) is not None:
                continue
            name = unquote(href.rstrip("/").rsplit("/", 1)[-1])
            if name:
                names.append(name)
        return names

    async def async_get_bytes(self, path: str) -> bytes:
        """Download a small file into memory."""
        resp = await self._request("GET", self.files_url(path))
        async with resp:
            await self._raise_for_status(resp, 200)
            return await resp.read()

    async def async_put_bytes(self, path: str, data: bytes) -> None:
        """Upload a small file."""
        resp = await self._request("PUT", self.files_url(path), data=data)
        async with resp:
            await self._raise_for_status(resp, 200, 201, 204)

    async def async_delete(self, path: str) -> bool:
        """Delete a file. Returns False if it did not exist."""
        resp = await self._request("DELETE", self.files_url(path))
        async with resp:
            if resp.status == 404:
                return False
            await self._raise_for_status(resp, 200, 204)
        return True

    async def async_download(self, path: str) -> AsyncIterator[bytes]:
        """Open a file for streaming. Errors (404, auth) are raised immediately."""
        resp = await self._request("GET", self.files_url(path), timeout=TIMEOUT_TRANSFER)
        try:
            await self._raise_for_status(resp, 200)
        except BaseException:
            resp.release()
            raise

        async def _iter() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.content.iter_chunked(DOWNLOAD_CHUNK_SIZE):
                    yield chunk
            finally:
                resp.release()

        return _iter()

    # ------------------------------------------------------------------ upload

    async def async_upload(
        self,
        path: str,
        stream: AsyncIterator[bytes],
        total_size: int | None = None,
        progress: Callable[[int], None] | None = None,
    ) -> None:
        """Upload a (large) file from an async byte stream.

        Tries Nextcloud chunked upload v2 first; falls back to a single PUT.
        """
        if self._chunking_supported:
            upload_id = f"ha-backup-{uuid.uuid4().hex}"
            resp = await self._request(
                "MKCOL",
                self._uploads_url(upload_id),
                headers={"Destination": str(self.files_url(path))},
            )
            async with resp:
                status = resp.status
            if status in (200, 201):
                try:
                    await self._upload_chunked(upload_id, path, stream, total_size, progress)
                except BaseException:
                    await self._abort_upload(upload_id)
                    raise
                return
            if status == 401:
                raise InvalidAuth("Authentication failed")
            _LOGGER.info(
                "Chunked upload not available (HTTP %s), falling back to single PUT",
                status,
            )
            self._chunking_supported = False

        headers = {}
        if total_size:
            headers["OC-Total-Length"] = str(total_size)
            headers["Content-Length"] = str(total_size)
        if progress is not None:
            stream = _count_progress(stream, progress)
        resp = await self._request(
            "PUT",
            self.files_url(path),
            data=stream,
            headers=headers,
            timeout=TIMEOUT_ASSEMBLE,
        )
        async with resp:
            await self._raise_for_status(resp, 200, 201, 204)

    async def _upload_chunked(
        self,
        upload_id: str,
        path: str,
        stream: AsyncIterator[bytes],
        total_size: int | None,
        progress: Callable[[int], None] | None = None,
    ) -> None:
        destination = str(self.files_url(path))
        buffer = bytearray()
        chunk_no = 0
        sent = 0

        async def send(data: bytes) -> None:
            nonlocal chunk_no, sent
            chunk_no += 1
            # zero padded: works for natural sorting and integer parsing
            name = f"{chunk_no:05d}"
            for attempt in range(1, CHUNK_RETRIES + 1):
                try:
                    resp = await self._request(
                        "PUT",
                        self._uploads_url(upload_id, name),
                        data=data,
                        headers={
                            "Destination": destination,
                            **({"OC-Total-Length": str(total_size)} if total_size else {}),
                        },
                        timeout=TIMEOUT_TRANSFER,
                    )
                    async with resp:
                        await self._raise_for_status(resp, 200, 201, 204)
                    break
                except NextcloudError as err:
                    if isinstance(err, (InvalidAuth, SSLError)) or attempt == CHUNK_RETRIES:
                        raise
                    _LOGGER.warning(
                        "Chunk %s upload failed (attempt %s/%s): %s",
                        name, attempt, CHUNK_RETRIES, err,
                    )
                    await asyncio.sleep(2 * attempt)
            sent += len(data)
            _LOGGER.debug("Uploaded chunk %s (%s bytes total)", name, sent)
            if progress is not None:
                progress(sent)

        async for data in stream:
            buffer.extend(data)
            while len(buffer) >= CHUNK_SIZE:
                await send(bytes(buffer[:CHUNK_SIZE]))
                del buffer[:CHUNK_SIZE]
        if buffer or chunk_no == 0:
            await send(bytes(buffer))
            buffer.clear()

        headers = {"Destination": destination, "Overwrite": "T"}
        if total_size:
            headers["OC-Total-Length"] = str(sent)
        resp = await self._request(
            "MOVE",
            self._uploads_url(upload_id, ".file"),
            headers=headers,
            timeout=TIMEOUT_ASSEMBLE,
        )
        async with resp:
            await self._raise_for_status(resp, 200, 201, 204)

    async def _abort_upload(self, upload_id: str) -> None:
        try:
            resp = await self._request("DELETE", self._uploads_url(upload_id))
            resp.release()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not clean up upload %s", upload_id)

    # ------------------------------------------------------------------- trash

    async def async_purge_trash(
        self,
        paths: list[str],
        folder: str | None = None,
        suffixes: tuple[str, ...] = (),
    ) -> int:
        """Permanently delete trash bin entries.

        Removes every entry whose original location is in ``paths``. If
        ``folder`` and ``suffixes`` are given, leftover entries that originally
        lived directly in ``folder`` and end with one of ``suffixes`` (older
        backups) are removed as well. Other trash entries are never touched.

        Returns the number of removed entries. Missing trash bin app is ignored.
        """
        wanted = {p.strip("/") for p in paths}
        folder = folder.strip("/") if folder is not None else None

        def matches(original: str) -> bool:
            original = original.strip("/")
            if original in wanted:
                return True
            if folder is None or not suffixes:
                return False
            parent, _, name = original.rpartition("/")
            return parent == folder and name.endswith(suffixes)

        resp = await self._request(
            "PROPFIND",
            self._trash_url(),
            headers={"Depth": "1", "Content-Type": "application/xml"},
            data=PROPFIND_TRASH,
        )
        async with resp:
            if resp.status in (404, 405, 501):
                _LOGGER.debug("Trash bin not available (HTTP %s)", resp.status)
                return 0
            await self._raise_for_status(resp, 207)
            body = await resp.read()

        to_delete: list[str] = []
        root = ET.fromstring(body)
        for response in root.findall("d:response", NS):
            original = response.findtext(
                ".//nc:trashbin-original-location", default="", namespaces=NS
            )
            if original and matches(original):
                href = response.findtext("d:href", default="", namespaces=NS)
                if href:
                    to_delete.append(href)

        removed = 0
        for href in to_delete:
            resp = await self._request("DELETE", URL(self._origin() + href, encoded=True))
            async with resp:
                if resp.status == 404:
                    continue
                await self._raise_for_status(resp, 200, 204)
            removed += 1
        _LOGGER.debug("Purged %s trash bin entries", removed)
        return removed
