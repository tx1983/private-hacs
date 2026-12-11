"""Periodic check of tracked repositories for new code."""
from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN
from .github import GitHubAuthError, GitHubError, GitHubForbiddenError
from .manager import PrivateHacsManager, RemoteVersion

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(hours=6)


class PrivateHacsCoordinator(DataUpdateCoordinator[dict[str, RemoteVersion]]):
    """Latest version of every installed repository, by repository key."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, manager: PrivateHacsManager
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.manager = manager

    async def _async_update_data(self) -> dict[str, RemoteVersion]:
        result: dict[str, RemoteVersion] = {}
        errors: list[str] = []
        for repo in self.manager.store.all():
            if not repo.installed_sha:
                continue
            try:
                result[repo.key] = await self.manager.get_remote_version(repo)
            except GitHubForbiddenError as err:
                # Rate limit or no access to this one repository.
                errors.append(f"{repo.full_name}: {err}")
            except GitHubAuthError as err:
                raise ConfigEntryAuthFailed("GitHub token rejected") from err
            except GitHubError as err:
                errors.append(f"{repo.full_name}: {err}")

        if errors and not result:
            raise UpdateFailed("; ".join(errors))
        for error in errors:
            _LOGGER.warning("Could not check for updates: %s", error)
        return result
