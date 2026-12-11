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
    CONF_INTEGRATION_NAME,
    CONF_OWNER,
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
    token, owner_tokens, unusable = await _async_load_tokens(hass, entry)
    session = async_get_clientsession(hass)
    client = GitHubClient(session, token)
    owner_clients = {
        owner: GitHubClient(session, owner_token)
        for owner, owner_token in owner_tokens.items()
    }

    try:
        await client.verify_token()
    except GitHubAuthError as err:
        if not owner_clients:
            raise ConfigEntryAuthFailed("GitHub token rejected") from err
        # Repositories with a token of their own still work.
        entry.async_start_reauth(hass)
    except GitHubError as err:
        _LOGGER.warning("GitHub API unavailable at startup: %s", err)

    if unusable:
        # Only one request can be open; the next one follows after a reload.
        entry.async_start_reauth(hass, data={CONF_OWNER: unusable[0]})

    store = RepositoryStore(hass)
    await store.async_load()

    manager = PrivateHacsManager(hass, client, store, owner_clients)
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


async def _async_load_tokens(
    hass: HomeAssistant, entry: ConfigEntry
) -> tuple[str, dict[str, str], list[str]]:
    """Return the main token, owners' tokens and owners whose token is unusable.

    Tokens stored in plain text are encrypted where possible.
    """
    try:
        token = await async_read_token(hass, entry.data)
    except TokenDecryptError as err:
        raise ConfigEntryAuthFailed(str(err)) from err

    data = await async_encrypt_data(hass, entry.data)
    stored: dict[str, dict[str, str]] = {}
    owner_tokens: dict[str, str] = {}
    unusable: list[str] = []
    for owner, owner_data in entry.data.get(CONF_OWNER_TOKENS, {}).items():
        stored[owner] = owner_data
        try:
            owner_tokens[owner] = await async_read_token(hass, owner_data)
        except TokenDecryptError as err:
            _LOGGER.warning("Token for %s: %s", owner, err)
            unusable.append(owner)
        else:
            stored[owner] = await async_encrypt_data(hass, owner_data)
    if stored:
        data[CONF_OWNER_TOKENS] = stored

    if data != dict(entry.data):
        hass.config_entries.async_update_entry(entry, data=data)

    if any(CONF_GITHUB_TOKEN in item for item in (data, *stored.values())):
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
    return token, owner_tokens, unusable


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
