"""Repository management — shared by services and the OptionsFlow."""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import (
    DOMAIN,
    REF_TYPE_BRANCH,
    REF_TYPE_COMMIT,
    REF_TYPE_RELEASE,
    REF_TYPE_TAG,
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
        owner_clients: dict[str, GitHubClient] | None = None,
    ) -> None:
        self.hass = hass
        self.client = client
        self.owner_clients = owner_clients or {}
        self.store = store
        # Called after repositories are added, installed or removed.
        self.on_change: Callable[[], Awaitable[None]] | None = None
        self._install_lock = asyncio.Lock()

    def token_owner(self, full_name: str) -> str | None:
        """Return the owner whose token is used, None for the main token."""
        owner = full_name.split("/")[0].lower()
        return owner if owner in self.owner_clients else None

    def client_for(self, full_name: str) -> GitHubClient:
        owner = self.token_owner(full_name)
        return self.owner_clients[owner] if owner else self.client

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

        try:
            await self.client_for(full_name).get_repo(full_name)
        except GitHubNotFoundError as err:
            raise HomeAssistantError(
                f"Cannot access {full_name} on GitHub: repository not found "
                "or your token has no access to it. If you're using a "
                "fine-grained PAT, make sure this repository is in its "
                "'Repository access' list. If it belongs to an organization, "
                "add a token for that organization in the Private HACS options."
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
            release = await self.client_for(repo.full_name).get_latest_release(repo.full_name)
            ref = release.get("tag_name") if release else None
        if not ref:
            raise GitHubNotFoundError(
                f"No {repo.ref_type} to install in {repo.full_name}"
            )

        sha = await self.client_for(repo.full_name).get_commit_sha(repo.full_name, ref)
        label = (
            ref if repo.ref_type in (REF_TYPE_RELEASE, REF_TYPE_TAG) else sha[:7]
        )
        tree = None
        if repo.integration_name and sha != repo.installed_sha:
            # The commit may not touch the integration itself.
            tree = await self.client_for(repo.full_name).get_integration_tree(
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
            tarball = await self.client_for(repo.full_name).download_tarball(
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
                tree = await self.client_for(repo.full_name).get_integration_tree(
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


def get_manager(hass: HomeAssistant) -> PrivateHacsManager:
    """Return the manager for the (single) configured Private HACS entry."""
    domain_data = hass.data.get(DOMAIN, {})
    if not domain_data:
        raise HomeAssistantError("Private HACS is not configured")
    return next(iter(domain_data.values()))["manager"]
