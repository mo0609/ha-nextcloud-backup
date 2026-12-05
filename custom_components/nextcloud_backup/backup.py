"""Backup platform: stores Home Assistant backups on Nextcloud."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Coroutine
import functools
import json
import logging
import time
from typing import Any

from homeassistant.components.backup import AgentBackup, BackupAgent, BackupAgentError
from homeassistant.core import HomeAssistant, callback

from . import NextcloudBackupData
from .client import NextcloudError, NotFound
from .const import DATA_BACKUP_AGENT_LISTENERS, DOMAIN, METADATA_SUFFIX

try:  # HA >= 2025.4
    from homeassistant.components.backup import BackupNotFound
except ImportError:  # pragma: no cover
    BackupNotFound = None  # type: ignore[assignment,misc]

try:
    from homeassistant.components.backup import suggested_filename
except ImportError:  # pragma: no cover

    def suggested_filename(backup: AgentBackup) -> str:  # type: ignore[misc]
        """Fallback file name."""
        return f"{backup.backup_id}.tar"


_LOGGER = logging.getLogger(__name__)

CACHE_TTL = 300


async def async_get_backup_agents(hass: HomeAssistant, **kwargs: Any) -> list[BackupAgent]:
    """Return one backup agent per configured Nextcloud account."""
    return [
        NextcloudBackupAgent(hass, data) for data in hass.data.get(DOMAIN, {}).values()
    ]


@callback
def async_register_backup_agents_listener(
    hass: HomeAssistant, *, listener: Callable[[], None], **kwargs: Any
) -> Callable[[], None]:
    """Register a listener called when agents are added or removed."""
    hass.data.setdefault(DATA_BACKUP_AGENT_LISTENERS, []).append(listener)

    @callback
    def remove_listener() -> None:
        listeners = hass.data.get(DATA_BACKUP_AGENT_LISTENERS, [])
        if listener in listeners:
            listeners.remove(listener)

    return remove_listener


def _not_found(backup_id: str) -> Exception:
    if BackupNotFound is not None:
        return BackupNotFound(f"Backup {backup_id} not found")
    return BackupAgentError(f"Backup {backup_id} not found")


def handle_errors(func):  # noqa: ANN001,ANN201
    """Map Nextcloud errors to BackupAgentError."""

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):  # noqa: ANN002,ANN003,ANN202
        try:
            return await func(*args, **kwargs)
        except BackupAgentError:
            raise
        except NextcloudError as err:
            _LOGGER.error("Nextcloud backup error: %s", err)
            raise BackupAgentError(f"Nextcloud error: {err}") from err

    return wrapper


class NextcloudBackupAgent(BackupAgent):
    """Backup agent storing backups in a Nextcloud folder."""

    domain = DOMAIN

    def __init__(self, hass: HomeAssistant, data: NextcloudBackupData) -> None:
        """Initialize."""
        super().__init__()
        self._hass = hass
        self._data = data
        self._client = data.client
        self.name = data.entry.title
        self.unique_id = data.entry.entry_id

    def _path(self, name: str) -> str:
        return f"{self._data.folder}/{name}"

    @staticmethod
    def _meta_name(backup_id: str) -> str:
        return f"{backup_id}{METADATA_SUFFIX}"

    # ------------------------------------------------------------- metadata

    async def _load_metadata(self, name: str) -> dict[str, Any] | None:
        try:
            raw = await self._client.async_get_bytes(self._path(name))
            meta = json.loads(raw)
            AgentBackup.from_dict(meta["backup"])  # validate
        except NotFound:
            return None
        except (ValueError, KeyError, TypeError) as err:
            _LOGGER.warning("Ignoring invalid metadata file %s: %s", name, err)
            return None
        return meta

    async def _all_metadata(self) -> dict[str, dict[str, Any]]:
        if (cached := self._data.cached(CACHE_TTL)) is not None:
            return cached
        result: dict[str, dict[str, Any]] = {}
        for name in await self._client.async_list_folder(self._data.folder):
            if not name.endswith(METADATA_SUFFIX):
                continue
            if (meta := await self._load_metadata(name)) is not None:
                result[meta["backup"]["backup_id"]] = meta
        self._data.cache = (time.monotonic(), result)
        return result

    async def _find(self, backup_id: str) -> dict[str, Any]:
        if (cached := self._data.cached(CACHE_TTL)) is not None and backup_id in cached:
            return cached[backup_id]
        meta = await self._load_metadata(self._meta_name(backup_id))
        if meta is None:
            # metadata may have a different name, do a full scan
            self._data.invalidate_cache()
            meta = (await self._all_metadata()).get(backup_id)
        if meta is None:
            raise _not_found(backup_id)
        return meta

    async def _purge_trash(self, paths: list[str]) -> int:
        """Remove the given paths and leftover backups of our folder from the trash.

        Never fails: the backup operation itself already succeeded.
        """
        try:
            return await self._client.async_purge_trash(
                paths, folder=self._data.folder, suffixes=(".tar", METADATA_SUFFIX)
            )
        except NextcloudError as err:
            _LOGGER.warning("Cleaning up the Nextcloud trash bin failed: %s", err)
            return 0

    # ---------------------------------------------------------- agent API

    @handle_errors
    async def async_download_backup(self, backup_id: str, **kwargs: Any) -> AsyncIterator[bytes]:
        """Download a backup file."""
        meta = await self._find(backup_id)
        try:
            return await self._client.async_download(self._path(meta["file"]))
        except NotFound as err:
            raise _not_found(backup_id) from err

    @handle_errors
    async def async_upload_backup(
        self,
        *,
        open_stream: Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]],
        backup: AgentBackup,
        **kwargs: Any,
    ) -> None:
        """Upload a backup."""
        file_name = suggested_filename(backup)
        await self._client.async_ensure_folder(self._data.folder)
        stream = await open_stream()
        _LOGGER.info("Uploading backup %s (%s bytes) to Nextcloud", file_name, backup.size)
        on_progress = kwargs.get("on_progress")
        progress_cb = None
        if callable(on_progress):

            def progress_cb(sent: int) -> None:
                try:
                    on_progress(bytes_uploaded=sent)
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("Progress callback failed", exc_info=True)

        await self._client.async_upload(
            self._path(file_name), stream, backup.size, progress=progress_cb
        )
        meta = {"file": file_name, "backup": backup.as_dict()}
        await self._client.async_put_bytes(
            self._path(self._meta_name(backup.backup_id)),
            json.dumps(meta).encode(),
        )
        self._data.invalidate_cache()
        _LOGGER.info("Backup %s uploaded to Nextcloud", file_name)
        # Backups deleted directly in Nextcloud end up in the trash bin: clean them up.
        if removed := await self._purge_trash([]):
            _LOGGER.info("Removed %s old backup entries from the Nextcloud trash bin", removed)

    @handle_errors
    async def async_delete_backup(self, backup_id: str, **kwargs: Any) -> None:
        """Delete a backup and remove it from the Nextcloud trash bin."""
        meta = await self._find(backup_id)
        paths = [self._path(meta["file"]), self._path(self._meta_name(backup_id))]
        for path in paths:
            await self._client.async_delete(path)
        self._data.invalidate_cache()
        removed = await self._purge_trash(paths)
        _LOGGER.info(
            "Deleted backup %s and removed %s entries from the Nextcloud trash bin",
            meta["file"], removed,
        )

    @handle_errors
    async def async_list_backups(self, **kwargs: Any) -> list[AgentBackup]:
        """List backups."""
        return [
            AgentBackup.from_dict(meta["backup"])
            for meta in (await self._all_metadata()).values()
        ]

    @handle_errors
    async def async_get_backup(self, backup_id: str, **kwargs: Any) -> AgentBackup | None:
        """Return a single backup."""
        try:
            meta = await self._find(backup_id)
        except BackupAgentError:
            if BackupNotFound is None:
                return None
            raise
        return AgentBackup.from_dict(meta["backup"])
