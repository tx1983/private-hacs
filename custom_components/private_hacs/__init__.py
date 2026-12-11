"""Private HACS — install custom integrations from private GitHub repos."""
from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_FULL_NAME,
    CONF_GITHUB_TOKEN,
    CONF_GITHUB_TOKEN_ENCRYPTED,
    CONF_INTEGRATION_NAME,
    CONF_REF,
    CONF_REF_TYPE,
    DOCUMENTATION_URL,
    DOMAIN,
    ISSUE_TOKEN_UNENCRYPTED,
    REF_TYPE_BRANCH,
    SERVICE_ADD_REPOSITORY,
    SERVICE_INSTALL,
    SERVICE_REMOVE_REPOSITORY,
    SERVICE_UPDATE,
    VALID_REF_TYPES,
)
from .coordinator import PrivateHacsCoordinator
from .crypto import (
    TokenDecryptError,
    async_data_with_token,
    async_get_machine_id,
    decrypt_token,
)
from .github import GitHubAuthError, GitHubClient, GitHubError
from .manager import PrivateHacsManager, get_manager
from .store import RepositoryStore

PLATFORMS = [Platform.UPDATE]

_LOGGER = logging.getLogger(__name__)

ADD_REPO_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_FULL_NAME): cv.string,
        vol.Optional(CONF_REF_TYPE, default=REF_TYPE_BRANCH): vol.In(
            VALID_REF_TYPES
        ),
        vol.Optional(CONF_REF, default="main"): cv.string,
        vol.Optional(CONF_INTEGRATION_NAME): cv.string,
    }
)

REMOVE_REPO_SCHEMA = vol.Schema({vol.Required(CONF_FULL_NAME): cv.string})

INSTALL_SCHEMA = vol.Schema({vol.Required(CONF_FULL_NAME): cv.string})


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Private HACS from a config entry."""
    token = await _async_load_token(hass, entry)
    session = async_get_clientsession(hass)
    client = GitHubClient(session, token)

    try:
        await client.verify_token()
    except GitHubAuthError as err:
        raise ConfigEntryAuthFailed("GitHub token rejected") from err
    except GitHubError as err:
        _LOGGER.warning("GitHub API unavailable at startup: %s", err)

    store = RepositoryStore(hass)
    await store.async_load()

    manager = PrivateHacsManager(hass, client, store)
    coordinator = PrivateHacsCoordinator(hass, entry, manager)

    async def on_change() -> None:
        await coordinator.async_refresh()
        coordinator.async_update_listeners()

    manager.on_change = on_change

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "client": client,
        "store": store,
        "manager": manager,
        "coordinator": coordinator,
    }

    # Not async_config_entry_first_refresh: repositories can be managed even
    # if GitHub cannot be reached right now.
    await coordinator.async_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _register_services(hass)
    return True


async def _async_load_token(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Return the GitHub token, encrypting a plaintext one where possible."""
    encrypted: str | None = entry.data.get(CONF_GITHUB_TOKEN_ENCRYPTED)
    if encrypted is not None:
        machine_id = await async_get_machine_id(hass)
        if machine_id is None:
            raise ConfigEntryAuthFailed(
                "The machine-id needed to decrypt the GitHub token is unavailable"
            )
        try:
            token = decrypt_token(machine_id, encrypted)
        except TokenDecryptError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        ir.async_delete_issue(hass, DOMAIN, ISSUE_TOKEN_UNENCRYPTED)
        return token

    plaintext: str | None = entry.data.get(CONF_GITHUB_TOKEN)
    if not plaintext:
        raise ConfigEntryAuthFailed("No GitHub token is stored")

    data = await async_data_with_token(hass, plaintext, entry.data)
    if CONF_GITHUB_TOKEN_ENCRYPTED in data:
        hass.config_entries.async_update_entry(entry, data=data)
        ir.async_delete_issue(hass, DOMAIN, ISSUE_TOKEN_UNENCRYPTED)
    else:
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_TOKEN_UNENCRYPTED,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_TOKEN_UNENCRYPTED,
            learn_more_url=f"{DOCUMENTATION_URL}#how-the-token-is-stored",
        )
    return plaintext


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up when the config entry is removed."""
    ir.async_delete_issue(hass, DOMAIN, ISSUE_TOKEN_UNENCRYPTED)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if not hass.data.get(DOMAIN):
        for svc in (
            SERVICE_ADD_REPOSITORY,
            SERVICE_REMOVE_REPOSITORY,
            SERVICE_INSTALL,
            SERVICE_UPDATE,
        ):
            if hass.services.has_service(DOMAIN, svc):
                hass.services.async_remove(DOMAIN, svc)
    return True


def _register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_ADD_REPOSITORY):
        return

    async def add_repository(call: ServiceCall) -> None:
        await get_manager(hass).add_repository(
            full_name_or_url=call.data[CONF_FULL_NAME],
            ref_type=call.data.get(CONF_REF_TYPE, REF_TYPE_BRANCH),
            ref=call.data.get(CONF_REF, "main"),
            integration_name=call.data.get(CONF_INTEGRATION_NAME),
        )

    async def remove_repository(call: ServiceCall) -> None:
        await get_manager(hass).remove_repository(call.data[CONF_FULL_NAME])

    async def install_or_update(call: ServiceCall) -> None:
        await get_manager(hass).install_or_update(call.data[CONF_FULL_NAME])

    hass.services.async_register(
        DOMAIN, SERVICE_ADD_REPOSITORY, add_repository, schema=ADD_REPO_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOVE_REPOSITORY,
        remove_repository,
        schema=REMOVE_REPO_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_INSTALL, install_or_update, schema=INSTALL_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_UPDATE, install_or_update, schema=INSTALL_SCHEMA
    )
