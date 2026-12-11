"""Update entities: one per tracked repository."""
from __future__ import annotations

from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PrivateHacsCoordinator
from .repository import Repository


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add an entity for every repository, now and as they are added later."""
    coordinator: PrivateHacsCoordinator = hass.data[DOMAIN][entry.entry_id][
        "coordinator"
    ]
    known: set[str] = set()

    @callback
    def sync_entities() -> None:
        repos = {repo.key: repo for repo in coordinator.manager.store.all()}

        registry = dr.async_get(hass)
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
            keys = {ident[1] for ident in device.identifiers if ident[0] == DOMAIN}
            if not keys & repos.keys():
                registry.async_remove_device(device.id)

        new = [repo for key, repo in repos.items() if key not in known]
        known.clear()
        known.update(repos)
        if new:
            async_add_entities(PrivateHacsUpdate(coordinator, r.key, r) for r in new)

    entry.async_on_unload(coordinator.async_add_listener(sync_entities))
    sync_entities()


class PrivateHacsUpdate(CoordinatorEntity[PrivateHacsCoordinator], UpdateEntity):
    """Whether a tracked repository has newer code than what is installed."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = UpdateEntityFeature.INSTALL

    def __init__(
        self, coordinator: PrivateHacsCoordinator, key: str, repo: Repository
    ) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = key
        name = repo.integration_name or repo.full_name.split("/")[-1]
        self._attr_title = name
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, key)},
            name=name,
            manufacturer=repo.full_name.split("/")[0],
            # Automations can tell integrations, which need a restart, by this.
            model="integration",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url=f"https://github.com/{repo.full_name}",
        )

    @property
    def _repo(self) -> Repository | None:
        return self.coordinator.manager.store.get(self._key)

    @property
    def installed_version(self) -> str | None:
        repo = self._repo
        return repo.installed_version if repo else None

    @property
    def latest_version(self) -> str | None:
        repo = self._repo
        remote = (self.coordinator.data or {}).get(self._key)
        if repo is None or remote is None:
            return None
        if remote.is_installed(repo):
            return repo.installed_version
        if remote.label == repo.installed_version:
            # A tag that was moved to another commit.
            return f"{remote.label} ({remote.sha[:7]})"
        return remote.label

    @property
    def release_url(self) -> str | None:
        repo = self._repo
        remote = (self.coordinator.data or {}).get(self._key)
        if repo is None or remote is None:
            return None
        return f"https://github.com/{repo.full_name}/commits/{remote.sha}"

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        """Commit hashes have no order: anything different is an update."""
        return latest_version != installed_version

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        self._attr_in_progress = True
        self.async_write_ha_state()
        try:
            await self.coordinator.manager.install_or_update(self._key)
        finally:
            self._attr_in_progress = False
            self.async_write_ha_state()
