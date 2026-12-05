"""Config flow for Nextcloud Backup."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_URL, CONF_USERNAME, CONF_VERIFY_SSL
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .client import (
    CannotConnect,
    InvalidAuth,
    NextcloudClient,
    NextcloudError,
    NotNextcloud,
    SSLError,
    UntrustedDomain,
)
from .const import CONF_FOLDER, DEFAULT_FOLDER, DOMAIN

_LOGGER = logging.getLogger(__name__)

PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _candidate_urls(host: str) -> list[str]:
    """Turn user input (IP, host:port, URL) into base URLs to try."""
    host = host.strip().rstrip("/")
    for suffix in ("/index.php", "/status.php"):
        if host.endswith(suffix):
            host = host[: -len(suffix)]
    if "/remote.php" in host:
        host = host.split("/remote.php", 1)[0]
    if host.startswith(("http://", "https://")):
        return [host]
    return [f"https://{host}", f"http://{host}"]


async def _validate(hass, user_input: dict[str, Any]) -> NextcloudClient:  # noqa: ANN001
    """Try to log in; returns a connected client."""
    session = async_get_clientsession(hass, verify_ssl=user_input[CONF_VERIFY_SSL])
    last_error: Exception = CannotConnect("no candidate")
    for url in _candidate_urls(user_input[CONF_HOST]):
        client = NextcloudClient(
            session, url, user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
        )
        try:
            await client.async_validate()
        except (CannotConnect, NotNextcloud) as err:
            # try the next candidate (https -> http)
            _LOGGER.debug("Validation of %s failed: %s", url, err)
            if not isinstance(last_error, SSLError):
                last_error = err
            continue
        await client.async_ensure_folder(user_input.get(CONF_FOLDER, DEFAULT_FOLDER))
        return client
    raise last_error


def _error_key(err: Exception) -> str:
    if isinstance(err, InvalidAuth):
        return "invalid_auth"
    if isinstance(err, SSLError):
        return "ssl_error"
    if isinstance(err, UntrustedDomain):
        return "untrusted_domain"
    if isinstance(err, NotNextcloud):
        return "not_nextcloud"
    if isinstance(err, CannotConnect):
        return "cannot_connect"
    return "unknown"


def _normalize_folder(user_input: Mapping[str, Any]) -> str:
    return user_input.get(CONF_FOLDER, DEFAULT_FOLDER).strip("/") or DEFAULT_FOLDER


def _unique_id(client: NextcloudClient, folder: str) -> str:
    return f"{client.base_url}|{client.user_id}|{folder}"


def _title(client: NextcloudClient) -> str:
    host = client.base_url.split("://", 1)[-1]
    return f"Nextcloud {client.user_id}@{host}"


def _entry_data(client: NextcloudClient, user_input: Mapping[str, Any], folder: str) -> dict[str, Any]:
    return {
        CONF_URL: client.base_url,
        CONF_USERNAME: user_input[CONF_USERNAME],
        CONF_PASSWORD: user_input[CONF_PASSWORD],
        CONF_VERIFY_SSL: user_input[CONF_VERIFY_SSL],
        CONF_FOLDER: folder,
    }


class NextcloudBackupConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for host, username and password."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                client = await _validate(self.hass, user_input)
            except NextcloudError as err:
                _LOGGER.warning("Nextcloud setup failed: %s", err)
                errors["base"] = _error_key(err)
            except Exception:
                _LOGGER.exception("Unexpected error")
                errors["base"] = "unknown"
            else:
                folder = _normalize_folder(user_input)
                await self.async_set_unique_id(_unique_id(client, folder))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=_title(client), data=_entry_data(client, user_input, folder)
                )

        user_input = user_input or {}
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=user_input.get(CONF_HOST, "")): str,
                vol.Required(CONF_USERNAME, default=user_input.get(CONF_USERNAME, "")): str,
                vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
                vol.Optional(
                    CONF_FOLDER, default=user_input.get(CONF_FOLDER, DEFAULT_FOLDER)
                ): str,
                vol.Optional(
                    CONF_VERIFY_SSL, default=user_input.get(CONF_VERIFY_SSL, True)
                ): bool,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauth when the password stopped working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new password."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {
                CONF_HOST: entry.data[CONF_URL],
                CONF_USERNAME: entry.data[CONF_USERNAME],
                CONF_PASSWORD: user_input[CONF_PASSWORD],
                CONF_VERIFY_SSL: entry.data.get(CONF_VERIFY_SSL, True),
                CONF_FOLDER: entry.data.get(CONF_FOLDER, DEFAULT_FOLDER),
            }
            try:
                await _validate(self.hass, data)
            except NextcloudError as err:
                errors["base"] = _error_key(err)
            except Exception:
                _LOGGER.exception("Unexpected error")
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR}),
            description_placeholders={"username": entry.data[CONF_USERNAME]},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change address, credentials, folder or SSL check of an existing entry."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            # empty password field = keep the stored password
            if not user_input.get(CONF_PASSWORD):
                user_input[CONF_PASSWORD] = entry.data[CONF_PASSWORD]
            try:
                client = await _validate(self.hass, user_input)
            except NextcloudError as err:
                _LOGGER.warning("Nextcloud reconfiguration failed: %s", err)
                errors["base"] = _error_key(err)
            except Exception:
                _LOGGER.exception("Unexpected error")
                errors["base"] = "unknown"
            else:
                folder = _normalize_folder(user_input)
                unique_id = _unique_id(client, folder)
                for other in self._async_current_entries(include_ignore=False):
                    if other.entry_id != entry.entry_id and other.unique_id == unique_id:
                        return self.async_abort(reason="already_configured")
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=unique_id,
                    title=_title(client),
                    data=_entry_data(client, user_input, folder),
                )

        current = {**entry.data, **(user_input or {})}
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=current.get(CONF_HOST, entry.data[CONF_URL])): str,
                vol.Required(CONF_USERNAME, default=current[CONF_USERNAME]): str,
                vol.Optional(CONF_PASSWORD): PASSWORD_SELECTOR,
                vol.Optional(
                    CONF_FOLDER, default=current.get(CONF_FOLDER, DEFAULT_FOLDER)
                ): str,
                vol.Optional(
                    CONF_VERIFY_SSL, default=current.get(CONF_VERIFY_SSL, True)
                ): bool,
            }
        )
        return self.async_show_form(
            step_id="reconfigure", data_schema=schema, errors=errors
        )
