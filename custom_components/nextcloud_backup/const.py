"""Constants for the Nextcloud Backup integration."""

from __future__ import annotations

DOMAIN = "nextcloud_backup"

CONF_FOLDER = "folder"
DEFAULT_FOLDER = "HomeAssistant/Backups"

DATA_BACKUP_AGENT_LISTENERS = f"{DOMAIN}_backup_agent_listeners"

# Size of a single chunk for the Nextcloud chunked upload (v2).
# Nextcloud requires chunks of at least 5 MiB (except the last one).
CHUNK_SIZE = 64 * 1024 * 1024
# Read size when streaming a download.
DOWNLOAD_CHUNK_SIZE = 1024 * 1024

METADATA_SUFFIX = ".metadata.json"
