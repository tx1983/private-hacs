"""Private HACS — install custom integrations from private GitHub repos."""
from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_FULL_NAME,
    CONF_GITHUB_TOKEN,
    CONF_INTEGRATION_NAME,
    CONF_OWNER_TOKENS,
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
from .crypto import TokenDecryptError, async_encrypt_data, async_read_token
from .github import GitHubAuthError, GitHubClient, GitHubError
from .manager import PrivateHacsManager, get_manager_tracking, get_managers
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
    _clear_restart_issues_once(hass)
    token = await _async_load_token(hass, entry)
    client = GitHubClient(async_get_clientsession(hass), token)

    try:
        await client.verify_token()
    except GitHubAuthError as err:
        raise ConfigEntryAuthFailed("GitHub token rejected") from err
    except GitHubError as err:
        _LOGGER.warning("GitHub API unavailable at startup: %s", err)

    store = RepositoryStore(hass, entry)
    await store.async_load()

    manager = PrivateHacsManager(hass, client, store, entry.entry_id)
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


def _clear_restart_issues_once(hass: HomeAssistant) -> None:
    # Older versions stored these as persistent, so they outlived the restart they asked for.
    flag = f"{DOMAIN}_restart_issues_cleared"
    if hass.data.get(flag):
        return
    hass.data[flag] = True
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith("pending_restart_"):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


async def _async_load_token(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Return the token; encrypt it where possible if it is in plain text."""
    try:
        token = await async_read_token(hass, entry.data)
    except TokenDecryptError as err:
        raise ConfigEntryAuthFailed(str(err)) from err

    data = await async_encrypt_data(hass, entry.data)
    if data.pop(CONF_OWNER_TOKENS, None):
        _LOGGER.warning(
            "Tokens of other owners are no longer used and were removed: "
            "add a Private HACS service for each of them instead"
        )
    if data != dict(entry.data):
        hass.config_entries.async_update_entry(entry, data=data)

    if CONF_GITHUB_TOKEN in data:
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_TOKEN_UNENCRYPTED,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_TOKEN_UNENCRYPTED,
            learn_more_url=f"{DOCUMENTATION_URL}#how-the-token-is-stored",
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_TOKEN_UNENCRYPTED)
    return token


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up when the config entry is removed."""
    if entry.unique_id != DOMAIN:
        await RepositoryStore(hass, entry).async_delete()
    if not any(
        CONF_GITHUB_TOKEN in other.data
        for other in hass.config_entries.async_entries(DOMAIN)
        if other.entry_id != entry.entry_id
    ):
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
        """Add to the first service whose token has access."""
        first_error: HomeAssistantError | None = None
        for manager in get_managers(hass):
            try:
                await manager.add_repository(
                    full_name_or_url=call.data[CONF_FULL_NAME],
                    ref_type=call.data.get(CONF_REF_TYPE, REF_TYPE_BRANCH),
                    ref=call.data.get(CONF_REF, "main"),
                    integration_name=call.data.get(CONF_INTEGRATION_NAME),
                )
            except HomeAssistantError as err:
                first_error = first_error or err
            else:
                return
        if first_error:
            raise first_error

    async def remove_repository(call: ServiceCall) -> None:
        full_name = call.data[CONF_FULL_NAME]
        await get_manager_tracking(hass, full_name).remove_repository(full_name)

    async def install_or_update(call: ServiceCall) -> None:
        full_name = call.data[CONF_FULL_NAME]
        await get_manager_tracking(hass, full_name).install_or_update(full_name)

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
