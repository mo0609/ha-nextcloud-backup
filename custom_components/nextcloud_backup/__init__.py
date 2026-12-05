"""Nextcloud Backup integration: use a Nextcloud instance as Home Assistant backup location."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_URL, CONF_USERNAME, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client import CannotConnect, InvalidAuth, NextcloudClient, NextcloudError
from .const import CONF_FOLDER, DATA_BACKUP_AGENT_LISTENERS, DEFAULT_FOLDER, DOMAIN

_LOGGER = logging.getLogger(__name__)


@dataclass
class NextcloudBackupData:
    """Runtime data for one config entry."""

    entry: ConfigEntry
    client: NextcloudClient
    folder: str
    # small cache for the backup list: (timestamp, {backup_id: metadata})
    cache: tuple[float, dict[str, Any]] | None = field(default=None)

    def invalidate_cache(self) -> None:
        """Drop the cached backup list."""
        self.cache = None

    def cached(self, max_age: float) -> dict[str, Any] | None:
        """Return the cached backup list if fresh."""
        if self.cache and time.monotonic() - self.cache[0] < max_age:
            return self.cache[1]
        return None


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Nextcloud Backup from a config entry."""
    session = async_get_clientsession(hass, verify_ssl=entry.data.get(CONF_VERIFY_SSL, True))
    client = NextcloudClient(
        session, entry.data[CONF_URL], entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD]
    )
    folder = entry.data.get(CONF_FOLDER, DEFAULT_FOLDER).strip("/")
    try:
        await client.async_validate()
        await client.async_ensure_folder(folder)
    except InvalidAuth as err:
        raise ConfigEntryAuthFailed("Invalid Nextcloud credentials") from err
    except (CannotConnect, NextcloudError) as err:
        raise ConfigEntryNotReady(f"Cannot connect to Nextcloud: {err}") from err

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = NextcloudBackupData(
        entry=entry, client=client, folder=folder
    )
    _async_notify_backup_listeners(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    _async_notify_backup_listeners(hass)
    return True


@callback
def _async_notify_backup_listeners(hass: HomeAssistant) -> None:
    """Tell the backup integration that the set of agents changed."""
    for listener in list(hass.data.get(DATA_BACKUP_AGENT_LISTENERS, [])):
        listener()
