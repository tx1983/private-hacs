"""Repository management — shared by services and the OptionsFlow."""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .const import (
    DOMAIN,
    REF_TYPE_BRANCH,
    REF_TYPE_COMMIT,
    REF_TYPE_RELEASE,
    REF_TYPE_TAG,
    VALID_REF_TYPES,
)
from .github import GitHubClient, GitHubError, GitHubNotFoundError
from .installer import (
    InstallerError,
    install_from_tarball,
    remove_integration,
)
from .repository import Repository
from .store import RepositoryStore

_LOGGER = logging.getLogger(__name__)

# Matches "owner/repo", "github.com/owner/repo", "https://github.com/owner/repo[.git]",
# "git@github.com:owner/repo[.git]". Trailing slashes / .git tolerated.
_REPO_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:github\.com[:/])?"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)"
    r"/"
    r"(?P<repo>[A-Za-z0-9._-]+?)"
    r"(?:\.git)?/?$"
)


@dataclass(frozen=True)
class RemoteVersion:
    """What a repository's tracked ref points to on GitHub."""

    label: str
    sha: str
    tree: str | None = None

    def is_installed(self, repo: Repository) -> bool:
        """Whether the installed files are the same as these."""
        if self.sha == repo.installed_sha:
            return True
        return self.tree is not None and self.tree == repo.installed_tree


class PrivateHacsManager:
    """Operations on the repository registry + custom_components/ directory."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: GitHubClient,
        store: RepositoryStore,
        entry_id: str,
    ) -> None:
        self.hass = hass
        self.client = client
        self.entry_id = entry_id
        self.store = store
        # Called after repositories are added, installed or removed.
        self.on_change: Callable[[], Awaitable[None]] | None = None
        self._install_lock = asyncio.Lock()

    async def _changed(self) -> None:
        if self.on_change is not None:
            await self.on_change()

    @property
    def _custom_components_dir(self) -> Path:
        return Path(self.hass.config.path("custom_components"))

    @staticmethod
    def parse_repo_input(value: str) -> str:
        """Normalize user-supplied repo references to 'owner/repo'."""
        cleaned = value.strip()
        match = _REPO_URL_RE.match(cleaned)
        if not match:
            raise HomeAssistantError(
                f"Could not parse repository reference: {value!r}"
            )
        return f"{match.group('owner')}/{match.group('repo')}"

    async def add_repository(
        self,
        full_name_or_url: str,
        ref_type: str = REF_TYPE_BRANCH,
        ref: str | None = "main",
        integration_name: str | None = None,
    ) -> Repository:
        full_name = self.parse_repo_input(full_name_or_url)

        if ref_type in (REF_TYPE_TAG, REF_TYPE_BRANCH, REF_TYPE_COMMIT) and not ref:
            raise HomeAssistantError(
                f"A ref is required when ref_type is '{ref_type}'"
            )

        if self.store.get(full_name):
            raise HomeAssistantError(f"{full_name} is already tracked")
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id("update", DOMAIN, full_name.lower())
        if (
            entity_id
            and registry.entities[entity_id].config_entry_id != self.entry_id
        ):
            raise HomeAssistantError(
                f"{full_name} is already tracked by another Private HACS service"
            )

        try:
            await self.client.get_repo(full_name)
        except GitHubNotFoundError as err:
            raise HomeAssistantError(
                f"Cannot access {full_name} on GitHub: repository not found "
                "or your token has no access to it. If you're using a "
                "fine-grained PAT, make sure this repository is in its "
                "'Repository access' list. If it belongs to an organization, "
                "add another Private HACS service with a token for it."
            ) from err
        except GitHubError as err:
            raise HomeAssistantError(
                f"Cannot access {full_name} on GitHub: {err}"
            ) from err

        repo = Repository(
            full_name=full_name,
            ref_type=ref_type,
            ref=ref,
            integration_name=integration_name,
        )
        self.store.upsert(repo)
        await self.store.async_save()
        await self._changed()
        return repo

    async def set_ref(
        self, full_name_or_url: str, ref_type: str, ref: str | None
    ) -> Repository:
        """Track another branch, tag, commit or the latest release."""
        full_name = self.parse_repo_input(full_name_or_url)
        repo = self.store.get(full_name)
        if not repo:
            raise HomeAssistantError(f"{full_name} is not tracked")
        if ref_type not in VALID_REF_TYPES:
            raise HomeAssistantError(f"Unknown ref type: {ref_type!r}")
        ref = (ref or "").strip() or None
        if ref_type != REF_TYPE_RELEASE and not ref:
            raise HomeAssistantError(
                f"A ref is required when ref_type is '{ref_type}'"
            )
        changed = replace(repo, ref_type=ref_type, ref=ref)
        try:
            # Fail here, not at the next update check, if it does not exist.
            await self.get_remote_version(changed)
        except GitHubNotFoundError as err:
            raise HomeAssistantError(
                f"{ref or 'A release'} not found in {full_name}"
            ) from err
        except GitHubError as err:
            raise HomeAssistantError(
                f"Cannot check {full_name} on GitHub: {err}"
            ) from err
        self.store.upsert(changed)
        await self.store.async_save()
        await self._changed()
        return changed

    async def remove_repository(
        self, full_name_or_url: str, *, delete_files: bool = True
    ) -> None:
        full_name = self.parse_repo_input(full_name_or_url)
        repo = self.store.get(full_name)
        if not repo:
            raise HomeAssistantError(f"{full_name} is not tracked")

        if delete_files and repo.integration_name:
            try:
                await self.hass.async_add_executor_job(
                    remove_integration,
                    self._custom_components_dir,
                    repo.integration_name,
                )
            except InstallerError as err:
                _LOGGER.warning("Could not delete integration files: %s", err)

        self.store.remove(full_name)
        await self.store.async_save()
        await self._changed()

    async def get_remote_version(self, repo: Repository) -> RemoteVersion:
        """Look up what the tracked ref points to now."""
        ref = repo.ref
        if repo.ref_type == REF_TYPE_RELEASE:
            release = await self.client.get_latest_release(repo.full_name)
            ref = release.get("tag_name") if release else None
        if not ref:
            raise GitHubNotFoundError(
                f"No {repo.ref_type} to install in {repo.full_name}"
            )

        sha = await self.client.get_commit_sha(repo.full_name, ref)
        label = (
            ref if repo.ref_type in (REF_TYPE_RELEASE, REF_TYPE_TAG) else sha[:7]
        )
        tree = None
        if repo.integration_name and sha != repo.installed_sha:
            # The commit may not touch the integration itself.
            tree = await self.client.get_integration_tree(
                repo.full_name, repo.integration_name, sha
            )
        return RemoteVersion(label, sha, tree)

    async def install_or_update(self, full_name_or_url: str) -> bool:
        """Install the tracked ref; return False if it is already installed."""
        async with self._install_lock:
            return await self._install_or_update(full_name_or_url)

    async def _install_or_update(self, full_name_or_url: str) -> bool:
        full_name = self.parse_repo_input(full_name_or_url)
        repo = self.store.get(full_name)
        if not repo:
            raise HomeAssistantError(f"{full_name} is not tracked")

        try:
            remote = await self.get_remote_version(repo)
        except GitHubError as err:
            raise HomeAssistantError(
                f"Could not check {full_name} on GitHub: {err}"
            ) from err

        dest_root = self._custom_components_dir
        if (
            repo.integration_name
            and remote.is_installed(repo)
            and await self.hass.async_add_executor_job(
                (dest_root / repo.integration_name / "manifest.json").is_file
            )
        ):
            _LOGGER.debug("%s is already up to date", full_name)
            return False

        try:
            tarball = await self.client.download_tarball(
                repo.full_name, remote.sha
            )
        except GitHubError as err:
            raise HomeAssistantError(f"Download failed: {err}") from err

        await self.hass.async_add_executor_job(_ensure_dir, dest_root)

        try:
            integration_name, _ = await self.hass.async_add_executor_job(
                install_from_tarball,
                tarball,
                dest_root,
                repo.integration_name,
            )
        except InstallerError as err:
            raise HomeAssistantError(f"Install failed: {err}") from err

        tree = remote.tree
        if tree is None:
            try:
                tree = await self.client.get_integration_tree(
                    repo.full_name, integration_name, remote.sha
                )
            except GitHubError as err:
                _LOGGER.debug("No tree hash for %s: %s", full_name, err)

        repo.integration_name = integration_name
        repo.installed_sha = remote.sha
        repo.installed_tree = tree
        repo.installed_version = remote.label
        self.store.upsert(repo)
        await self.store.async_save()
        await self._changed()

        _LOGGER.info(
            "Installed %s into custom_components/%s — restart HA to load",
            full_name,
            integration_name,
        )

        version_label = repo.installed_version or (
            repo.installed_sha[:7] if repo.installed_sha else "?"
        )
        persistent_notification.async_create(
            self.hass,
            (
                f"**{repo.full_name}** has been installed as "
                f"`custom_components/{integration_name}/` "
                f"(version: `{version_label}`).\n\n"
                "**Restart Home Assistant** to load the new integration. "
                "Until you restart, the files are on disk but not yet active."
            ),
            title=f"Private HACS: {integration_name} ready",
            notification_id=f"{DOMAIN}_pending_restart_{integration_name}",
        )

        return True


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def get_managers(hass: HomeAssistant) -> list[PrivateHacsManager]:
    """Return the managers of all loaded entries."""
    managers = [data["manager"] for data in hass.data.get(DOMAIN, {}).values()]
    if not managers:
        raise HomeAssistantError("Private HACS is not configured")
    return managers


def get_manager(hass: HomeAssistant, entry_id: str) -> PrivateHacsManager:
    """Return the manager of one entry."""
    try:
        return hass.data[DOMAIN][entry_id]["manager"]
    except KeyError as err:
        raise HomeAssistantError("This Private HACS service is not loaded") from err


def get_manager_tracking(
    hass: HomeAssistant, full_name_or_url: str
) -> PrivateHacsManager:
    """Return the manager that tracks a repository."""
    full_name = PrivateHacsManager.parse_repo_input(full_name_or_url)
    for manager in get_managers(hass):
        if manager.store.get(full_name):
            return manager
    raise HomeAssistantError(f"{full_name} is not tracked")
